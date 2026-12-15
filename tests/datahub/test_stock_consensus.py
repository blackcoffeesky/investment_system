from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd
import requests

from datahub import pipeline, registration, sync
from datahub.port import DataPort
from datahub.sources.feeds import eastmoney as em

CODES = ("000001.SZ", "000002.SZ", "600000.SH", "920001.BJ")


def raw(code, **updates):
    row = dict(SECUCODE=code, SECURITY_CODE=code[:6], SECURITY_NAME_ABBR="样例公司",
               INDUSTRY_BOARD="样例行业", RATING_ORG_NUM=1, RATING_BUY_NUM=1,
               RATING_ADD_NUM=None, RATING_NEUTRAL_NUM=0, RATING_REDUCE_NUM=None,
               RATING_SALE_NUM=None, RATING_LONG_NUM=None, DEC_AIMPRICEMIN=None, DEC_AIMPRICEMAX=None)
    for i in range(1, 5):
        row.update({f"YEAR{i}": 2024+i, f"YEAR_MARK{i}": "A" if i == 1 else "E",
                    f"EPS{i}": {1: -0.125123456789, 2: 0, 3: None, 4: 1.234567890123}[i]})
    row.update(updates)
    return row


def payloads(rows):
    return [dict(success=True, code=0, result=dict(
        count=len(rows), pages=(len(rows)+1)//2, data=rows[i:i+2],
    )) for i in range(0,len(rows),2)]


def session(pages):
    def get(url, *, params, timeout):
        assert url == em.URL and params["sortColumns"] == "SECURITY_CODE"
        assert params["sortTypes"] == 1 and params["reportName"] == em.REPORT
        p = pages[params["pageNumber"]-1]
        if isinstance(p, Exception):
            raise p
        return Mock(json=Mock(return_value=p))
    box = Mock(headers={})
    box.get.side_effect = get
    return box


def observed(day):
    return datetime.fromisoformat(day+"T19:45:00+08:00")


def registry(db):
    base = registration.load_registry(targets={"business": db})
    assert list(base.plans)[-2:] == ["eastmoney_research", em.TABLE]
    # Only one provider is reachable in these tests.
    return replace(base, plans={em.TABLE: base.plans[em.TABLE]})


def test_consensus_pagination_structural_failures_and_historical_request_no_network():
    rows = [raw(code) for code in CODES]
    cases = []
    missing = payloads(rows); missing[1]["result"]["data"] = []; cases.append(missing)
    wrong = payloads(rows); wrong[1]["result"]["count"] += 1; cases.append(wrong)
    dup = payloads(rows); dup[1]["result"]["data"][0] = rows[0]; cases.append(dup)
    conflict = payloads([rows[0], dict(rows[1], SECUCODE="000001.SZ"), *rows[2:]]); cases.append(conflict)
    bad_code = payloads([rows[0], dict(rows[1], SECURITY_CODE=2), *rows[2:]]); cases.append(bad_code)
    invalid_number = payloads([dict(rows[0], EPS2="nan"), *rows[1:]]); cases.append(invalid_number)
    no_key = dict(rows[0]); del no_key["RATING_ORG_NUM"]; cases.append(payloads([no_key,*rows[1:]]))
    with (patch.object(em, "MIN_ROWS", 2), patch.object(em, "PAGE_SIZE", 2),
          patch.object(em, "_now", return_value=observed("2026-12-14"))):
        for case in cases:
            try:
                em._collect(lambda page: case[page-1])
            except (ValueError, KeyError):
                pass
            else:
                raise AssertionError("incomplete or invalid source accepted")
        with patch.object(em.requests, "Session") as factory:
            try:
                em.fetch(start="2026-11-01",end="2026-11-30",table=em.TABLE)
            except ValueError as exc:
                assert "不支持历史" in str(exc)
            else:
                raise AssertionError("invented historical data")
            factory.assert_not_called()


def test_consensus_actual_cli_and_port_zero_changes_temporal_replay_and_health():
    rows = [raw(code) for code in CODES]
    with TemporaryDirectory() as directory:
        root=Path(directory); db=root/"isolated.sqlite"; reg=registry(db); port=DataPort(db)

        def synced_date():
            with closing(sqlite3.connect(db)) as con:
                return con.execute("SELECT last_at FROM sync_log WHERE name=?", (em.TABLE,)).fetchone()[0]

        def make_run(day, source, *, cli=False):
            box=session(payloads(source))
            with (patch.object(registration, "load_registry", return_value=reg), patch.object(sync, "load_registry", return_value=reg),
                  patch.object(em, "_now", return_value=observed(day)),
                  patch.object(em.requests, "Session") as factory):
                factory.return_value.__enter__.return_value=box
                if cli:
                    result=sync.main(["--only",em.TABLE,"--start","2026-12-10","--end",day])
                    assert result==0
                else:
                    result=port.run_update(start="2026-12-10",end=day,only=[em.TABLE])
                assert box.get.call_count==(len(source)+1)//2
                return result

        with (patch.object(em,"MIN_ROWS",2), patch.object(em,"PAGE_SIZE",2),
              patch.object(sync,"MISSING_DIR",root/"logs")):
            make_run("2026-12-12", rows, cli=True)
            assert len(port.read(em.TABLE)) == 4
            first = port.stock_consensus_asof("2026-12-12",codes=["000001"]).iloc[0]
            assert first["exchange"] == "SZ" and first["eps1"] == -0.125123456789
            assert first["eps2"] == 0 and pd.isna(first["eps3"]) and pd.isna(first["rating_add"])
            assert first["year_mark1"] == "A" and first["year_mark2"] == "E"
            zero = make_run("2026-12-13", rows)
            assert zero.rows == 0 and zero.window_complete and zero.details[0]["committed"] == {em.TABLE: 0}
            assert synced_date()
            business = port.metadata().set_index("name").loc[em.TABLE]
            assert business["end_date"] == "2026-12-12"
            with patch.object(registration,"load_registry",return_value=reg):
                # The observed success timestamp, not the sparse business tail, controls health.
                snap = next(x for x in port.data_health(today=synced_date()) if x["table"] == em.TABLE)
                assert snap["level"] == "ok" and snap["business_actual"] == "2026-12-12"
            changed=deepcopy(rows); changed[0]["EPS2"] = None
            changed[1].update(YEAR1=2026,YEAR_MARK1="A",YEAR2=2027,YEAR3=2028,YEAR4=2029,EPS4=2.0)
            assert make_run("2026-12-14", changed).rows == 2
            latest=port.stock_consensus_asof("2026-12-14").set_index("code")
            assert pd.isna(latest.loc["000001","eps2"]) and latest.loc["000002","year4"]==2029
            assert port.stock_consensus_asof("2026-12-13",codes=["000001"]).iloc[0]["eps2"]==0
            assert port.stock_consensus_asof("2026-12-11").empty
            recovered=deepcopy(changed); recovered[0]["EPS2"] = 0
            assert make_run("2026-12-14",recovered).rows==1
            assert len(port.read(em.TABLE))==6  # Last observed state per security/day, not intraday tape.
            assert make_run("2026-12-14",recovered[:3]).rows==0
            assert len(port.stock_consensus_asof("2026-12-14"))==4
            before = synced_date()
            with (patch.object(registration, "load_registry", return_value=reg),
                  patch.object(em,"_now",return_value=observed("2026-12-15")),
                  patch.object(em.requests,"Session") as factory,
                  patch.object(sync,"_mark_synced") as mark):
                factory.return_value.__enter__.return_value=session([payloads(rows)[0],requests.Timeout("fixture")])
                with patch("datahub.sources.retry.time.sleep",return_value=None):
                    bad=port.run_update(end="2026-12-15",only=[em.TABLE])
                mark.assert_not_called()
            assert bad.failed==1 and not bad.window_complete and synced_date()==before


def test_consensus_commit_failure_rolls_back_all_and_historical_source_is_non_backfillable():
    class Reject(sqlite3.Connection):
        def commit(self):
            if self.in_transaction:
                found=self.execute("SELECT COUNT(*) FROM stock_consensus").fetchone()[0]
                assert found==4
                raise sqlite3.OperationalError("fixture final commit")
            super().commit()
    with TemporaryDirectory() as directory:
        db=Path(directory)/"fixture.sqlite"; reg=registry(db)
        assert reg.plans[em.TABLE].backfill is None
        stamp=observed("2026-12-14").isoformat()
        frame=pd.DataFrame([dict(em._normalize(raw(c)),date="2026-12-14",observed_at=stamp)
                            for c in CODES],dtype=object)
        request=pipeline.Input("standard",frame)
        with closing(sqlite3.connect(db,factory=Reject)) as con:
            try:
                pipeline.execute(em.DATASET,con,request,mode="daily")
            except pipeline.IntakeError as exc:
                assert not con.in_transaction and not exc.committed and "fixture final commit" in str(exc)
            else:
                raise AssertionError("commit error ignored")
        with closing(sqlite3.connect(db)) as observer:
            assert not observer.execute("SELECT * FROM sqlite_master WHERE name='stock_consensus'").fetchall()
        assert pipeline.execute(em.DATASET,db,request,mode="daily").written_rows==4


def test_real_archived_market_fixture_replays_offline_if_available():
    f=Path("history/archive/tasks/2026-12-14-consensus/source-snapshot.json")
    if not f.is_file():
        return
    captured=json.loads(f.read_text(encoding="utf8"))
    messages=captured["pages"]
    rows=em._collect(lambda page: messages[page-1]["response"])
    assert len(rows)==captured["unique_count"]==2756
    stamp=captured["observed_at_utc"]
    date=datetime.fromisoformat(stamp).astimezone(em.SHANGHAI).date().isoformat()
    with TemporaryDirectory() as directory:
        db=Path(directory)/"test.sqlite"
        req=lambda: pipeline.Input("standard",pd.DataFrame(
            [dict(r, date=date, observed_at=stamp) for r in rows], dtype=object))
        assert pipeline.execute(em.DATASET,db,req(),mode="daily").written_rows==2756
        assert pipeline.execute(em.DATASET,db,req(),mode="daily").written_rows==0
        rows[0]["eps2"]=0.012345678901234
        assert pipeline.execute(em.DATASET,db,req(),mode="daily").written_rows==1
