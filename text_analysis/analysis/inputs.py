"""Construct stable, request-local references from committed pages."""

from collections import Counter, defaultdict
import re
import json

from text_analysis.parsers.tables import evidence_status

IDENTITY = ("sha256", "parser_id", "parser_version", "payload_sha256")


def build(store, digest, *, version, mode="C", image_limit=3):
    if mode not in {"A", "B", "C"} or not 0 <= image_limit <= 3:
        raise ValueError("invalid evidence policy")
    doc = store.query(digest, parser_id="text_analysis.layout", parser_version=version)
    if (
        doc is None
        or doc["state"] != "complete"
        or not re.fullmatch("[a-f0-9]{64}", doc["payload_sha256"])
    ):
        raise ValueError("complete exact-version snapshot required")
    identity = {k: doc[k] for k in IDENTITY}
    refs, assets, candidates = {}, {}, []
    counts = Counter()
    warnings = []
    for page in doc["pages"]:
        blocks = page["blocks"]
        for b in blocks:
            location = dict(identity, page=page["page_number"], order=b["order"])
            if b["type"] in {"heading", "paragraph", "list", "caption", "sidebar"}:
                original = b.get("text", "")
                s = original.strip()
                if (
                    not s
                    or re.fullmatch(r"[/\d\s.]+", s)
                    or re.search(r"电话[:：]|邮箱[:：]|@", s)
                ):
                    continue
                if "\ufffd" in s or b.get("status") == "failed":
                    warnings.append(dict(location, reason="unreadable_text"))
                    continue
                counts["T"] += 1
                refs[f"T{counts['T']:03}"] = dict(
                    location, text=original, review=b.get("status") == "review"
                )
            if mode != "A" and b["type"] == "table":
                grouped = defaultdict(list)
                for cell in b.get("cells", []):
                    if cell["row"] < b["header_rows"] or not cell["text"].strip():
                        continue
                    risk = evidence_status(page, b, cell)
                    if risk["status"] == "failed":
                        continue
                    col = cell["column"]
                    heads = b["headers"]
                    grouped[cell["row"]].append(
                        dict(
                            column=col,
                            header=heads[col] if col < len(heads) else [],
                            value=cell["text"],
                            units=cell.get("unit_candidates", []),
                            risk=risk,
                            kind=cell.get("kind"),
                        )
                    )
                for row, cells in grouped.items():
                    counts["B"] += 1
                    refs[f"B{counts['B']:03}"] = dict(
                        location,
                        row=row,
                        cells=cells,
                        review=any(c["risk"]["status"] != "ok" for c in cells),
                    )
            if (
                mode == "C"
                and b["type"] == "figure"
                and b.get("purpose") == "figure"
                and b.get("evidence_id")
            ):
                links = {**b.get("group_labels", {}), **b.get("labels", {})}
                titles = " ".join(
                    blocks[i - 1]["text"]
                    for k in ("title", "heading")
                    for i in links.get(k, [])
                )
                source = " ".join(
                    blocks[i - 1]["text"] for i in links.get("source", [])
                )
                if not titles or "\ufffd" in titles:
                    continue
                score = (
                    4 * bool(links.get("title"))
                    + 2 * bool(source)
                    + bool(re.search(r"率|走势|预测|对比|估值|变化", titles))
                )
                candidates.append(
                    (
                        score,
                        dict(
                            location,
                            title=titles,
                            source=source,
                            evidence_id=b["evidence_id"],
                            image_sha256=b["image_sha256"],
                            review=True,
                            status=b["status"],
                            selection=dict(
                                score=score,
                                has_title=bool(links.get("title")),
                                has_source=bool(source),
                            ),
                        ),
                    )
                )
    digests, titles = set(), set()
    for _, ref in sorted(candidates, key=lambda c: -c[0]):
        if len(assets) >= image_limit:
            break
        if ref["image_sha256"] in digests or ref["title"] in titles:
            continue
        try:
            record = store.image(ref["evidence_id"], content=True)
        except (OSError, ValueError) as exc:
            warnings.append(dict(ref, reason=type(exc).__name__))
            continue
        if (
            record is None
            or any(record[k] != identity[k] for k in IDENTITY[:3])
            or (record["page_number"], record["block_order"], record["image_sha256"])
            != (ref["page"], ref["order"], ref["image_sha256"])
        ):
            warnings.append(dict(ref, reason="image_reference_mismatch"))
            continue
        key = f"F{len(assets) + 1:03}"
        refs[key] = ref
        assets[key] = record["content"]
        digests.add(ref["image_sha256"])
        titles.add(ref["title"])
    return identity, refs, assets, warnings


def compact(ref):
    return {
        k: v
        for k, v in ref.items()
        if k not in IDENTITY and k not in {"image_sha256", "evidence_id", "selection"}
    }


def chunks(refs, limit):
    """Keep pages together unless one page itself exceeds the soft limit."""
    groups, group, last_page = [], {}, None
    for key, ref in refs.items():
        if group and last_page != ref["page"]:
            groups.append(group)
            group = {}
        last_page = ref["page"]
        group[key] = ref
    if group:
        groups.append(group)
    output, current, size = [], {}, 0
    def emit(group):
        nonlocal current, size
        amount = sum(len(json.dumps(compact(v), ensure_ascii=False)) for v in group.values())
        if current and size + amount > limit:
            output.append(current)
            current, size = {}, 0
        current.update(group)
        size += amount
    for group in groups:
        if sum(len(json.dumps(compact(v), ensure_ascii=False)) for v in group.values()) > limit:
            for k, v in group.items():
                emit({k: v})
        else:
            emit(group)
    if current:
        output.append(current)
    return output
