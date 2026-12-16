
"""One-time 9C-2 metadata reconciliation from frozen Eastmoney lists. Default is read-only."""
import argparse
from collections import Counter, defaultdict
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sqlite3

import pandas as pd

from datahub.core.schema import REPORT_COLUMNS
from datahub.core.write import write_reports
from datahub.sources.reports.eastmoney import SOURCE_NAME, map_candidate
from datahub.sources.reports.originals import differences, source_fields

TABLE = "report_original"
FIELDS = ("authors", "report_type", "concept_ids", "ontology_version", "stock_code", "stock_name")
PAGE = re.compile(r"(\d{4}-\d\d-\d\d)-q([012])-p([1-9][0-9]*)\.json")


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_fixture(root):
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
    size = manifest["page_size"]
    if type(size) is not int or not 1 <= size <= 100:
        raise ValueError('invalid page size')
    keyed = defaultdict(list)
    buckets = defaultdict(dict)
    for filename, meta in manifest["pages"].items():
        match = PAGE.fullmatch(filename)
        if not match:
            raise ValueError("invalid frozen page filename")
        day, cat, page = match.group(1), int(match.group(2)), int(match.group(3))
        if (day, cat, page) != (meta["date"], meta["category"], meta["page"]):
            raise ValueError("page manifest identity mismatch")
        raw = (root / filename).read_bytes()
        if sha256(raw).hexdigest() != meta["sha256"]:
            raise ValueError(f"page checksum mismatch: {filename}")
        payload = json.loads(raw)
        hits, declared, actual, n = (payload[k] for k in ("hits", "TotalPage", "pageNo", "size"))
        if (not all(type(v) is int and v >= 0 for v in (hits, declared, actual, n))
                or actual != page or declared != (hits + size - 1)//size
                or n != len(payload["data"]) or n != min(size, max(0,hits - (page-1)*size))
                or n != meta["rows"]):
            raise ValueError(f"page counts mismatch: {filename}")
        buckets[day,cat][page] = (hits, declared, payload["data"])
    days = set(day for day, _ in buckets)
    if not days or set(buckets) != {(day, cat) for day in days for cat in range(3)}:
        raise ValueError("incomplete frozen category set")
    for (day, cat), pages in sorted(buckets.items()):
        hits, declared, _ = pages[1]
        if set(pages) != set(range(1,max(1,declared)+1)) or any((h,p)!=(hits,declared) for h,p,_ in pages.values()):
            raise ValueError(f"missing or moving source pages: {day} q{cat}")
        seen = set()
        for _, _, data in pages.values():
            for raw in data:
                c=map_candidate(raw,cat); src=source_fields(c.origin)
                if raw["publishDate"][:10] != day or src["date"] != day or src["info_code"] in seen:
                    raise ValueError(f"duplicate or mistimed report: {day} q{cat}")
                seen.add(src["info_code"])
                keyed[src["source"],src["info_code"]].append((src,c))
    return keyed, days, digest(manifest)


def table_rows(con):
    return con.execute("SELECT sha256, relative_path, size_bytes, published_date, origins FROM report_original ORDER BY sha256").fetchall()


def derive(rows, keyed, dates):
    multiplicity = Counter((x["source"],x["info_code"]) for *_,origins in rows for x in json.loads(origins))
    outputs=[]; counts=Counter(); fields=Counter(); labels=Counter(); source_projection_drift=Counter(); conflicts=Counter()
    projected=[]
    for sha,path,size,day,payload in rows:
        update=[]
        for old in json.loads(payload):
            item=(old["source"],old["info_code"]); cands=keyed.get(item,[])
            if old["source"]!=SOURCE_NAME:
                counts["non_eastmoney"]+=1; continue
            if old["date"] not in dates:
                counts["outside_frozen_dates"]+=1; continue
            if not cands:
                counts["unmatched"]+=1;continue
            if len(cands)!=1 or multiplicity[item]!=1:
                counts["nonunique"]+=1;continue
            source,c=cands[0]
            if source["date"]!=old["date"]:
                counts["date_conflict"]+=1;continue
            counts["exact"]+=1
            for f in ("title","org","date","url"):
                if source.get(f)!=old.get(f):source_projection_drift[f]+=1
            additions={f:source[f] for f in FIELDS if f not in ("concept_ids","ontology_version") and source.get(f) and not old.get(f)}
            for f in FIELDS:
                if source.get(f) and old.get(f) and source[f]!=old[f]:conflicts[f]+=1
            concept,version = old.get("concept_ids"),old.get("ontology_version")
            new_concept,new_version = source.get("concept_ids"),source.get("ontology_version")
            if not concept or not version:
                if new_concept and new_version and (not concept or concept==new_concept) and (not version or version==new_version):
                    additions.update(concept_ids=new_concept,ontology_version=new_version)
                elif concept or version:
                    counts["legacy_partial_concept_pair_skipped"]+=1
                elif source.get("classification_status")=="conflict" and not old.get("classification_status"):
                    additions["classification_status"]="conflict"
            if getattr(c,"concept_issue",None):
                labels[(c.industry_code or "",c.industry_name or "",c.concept_issue)]+=1
            if additions:
                update.append({k:old[k] for k in ('source','info_code','title','org','date','url')} | additions);fields.update(k for k,v in additions.items() if old.get(k)!=v)
                projected.append([*item,sha,additions])
        if update: outputs.append((sha,path,size,day,json.dumps(update,ensure_ascii=False)))
    return {TABLE:pd.DataFrame(outputs,columns=REPORT_COLUMNS[TABLE])}, projected, dict(
        counts=counts,fields=fields,protected_source_drift=source_projection_drift,existing_field_disagreements=conflicts,
        unmapped=[dict(code=c,name=n,reason=r,count=v) for (c,n,r),v in labels.most_common()]
    )


def verify_pdfs(rows, directory):
    verified=0
    for sha,rel,size,_,_ in rows:
        if not rel:
            raise ValueError(f"original has no file path: {sha}")
        path=(directory/rel).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            raise ValueError(f"missing or out-of-root original: {sha}")
        with path.open("rb") as stream:
            expected=file_digest(stream,"sha256").hexdigest()
        if expected!=sha or path.stat().st_size!=size:
            raise ValueError(f"original path/size/SHA mismatch: {sha}")
        verified+=1
    return verified


def validate_diff(original, changes, projected):
    first={r[0]:r[1:] for r in original}
    proof={((source,code),sha):add for source,code,sha,add in projected}
    for sha,path,size,day,payload in changes[TABLE].itertuples(index=False,name=None):
        old_path,old_size,old_day,old_payload=first[sha]
        if (path,size,day)!=(old_path,old_size,old_day):
            raise ValueError(f"merge changes original identity: {sha}")
        former={(o["source"],o["info_code"]):o for o in json.loads(old_payload)}
        expected=[{**o,**proof.get((key,sha),{})} for key,o in sorted(former.items())]
        if json.loads(payload)!=expected:
            raise ValueError(f"merge would modify non-approved fields: {sha}")


def run(db, fixture, pdf_dir, apply=False, expected=None):
    db=db.resolve(strict=True);pdf_dir=pdf_dir.resolve(strict=True)
    keyed, dates, fixture_sha=load_fixture(fixture)
    if apply != bool(expected):
        raise ValueError("apply requires explicit --expect-plan-sha; preview does not take a token")
    con=sqlite3.connect(db.as_uri()+("?mode=rw" if apply else "?mode=ro"),uri=True,timeout=10)
    try:
        # The same PDF hashes are checked for preview/apply; do the slow byte read before write lock.
        initial=table_rows(con)
        checked=verify_pdfs(initial,pdf_dir)
        con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        before=table_rows(con)
        if before!=initial:
            raise ValueError("report metadata changed during original verification, retry preview")
        frame, projected, metrics=derive(before,keyed,dates)
        updates=differences(con,frame)
        validate_diff(before,updates,projected)
        token=digest([str(db),fixture_sha,before,projected])
        result=dict(db=str(db),fixture_sha=fixture_sha,plan_sha=token,pdf_sha_size_verified=checked,
                    reports=len(before),planned_rows=len(updates[TABLE]),planned_origins=len(projected),**metrics)
        if apply:
            if token!=expected:raise ValueError("preview token mismatch; no write")
            written=write_reports(con,updates,refresh=False)
            if written.get(TABLE,0)!=len(updates[TABLE]):
                raise ValueError("writer changed unexpected number of rows")
            after=table_rows(con)
            expected_rows={row[0]:row for row in before}
            expected_rows.update({row[0]:row for row in updates[TABLE].itertuples(index=False,name=None)})
            if after!=list(expected_rows.values()):
                raise ValueError('actual report rows differ from exact preview; rollback')
            verify,_unused,_m=derive(after,keyed,dates)
            if not verify[TABLE].empty:
                raise ValueError("repeat backfill would not be a no-op; rollback")
            con.commit();result["written"]=written.get(TABLE,0)
        else:
            con.rollback();result["written"]=0
        return result
    finally:
        con.close()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,required=True)
    p.add_argument("--fixture",type=Path,required=True)
    p.add_argument("--pdf-dir",type=Path,required=True)
    p.add_argument("--apply",action="store_true")
    p.add_argument("--expect-plan-sha")
    a=p.parse_args()
    print(json.dumps(run(a.db,a.fixture,a.pdf_dir,a.apply,a.expect_plan_sha),ensure_ascii=False,indent=2))
