"""Find source spans for finance numbers without inferring missing units."""

from decimal import Decimal
import re
import unicodedata

_DECIMAL = r"[0-9０-９]"
_GROUPED = rf"{_DECIMAL}{{1,3}}(?:[,，]{_DECIMAL}{{3}})+"
_AMOUNT = rf"[+\-−－＋]?(?:{_GROUPED}|{_DECIMAL}+)(?:[.．]{_DECIMAL}+)?"
_UNITS = {
    "%": "%", "％": "%", "pct": "百分点", "pp": "百分点", "ppts": "百分点",
    "百分点": "百分点", "个百分点": "百分点", "bp": "bp", "bps": "bp", "基点": "bp",
    "x": "倍", "倍": "倍", "万亿元": "万亿元", "亿元": "亿元", "万元": "万元", "千元": "千元",
    "元/股": "元/股", "元": "元", "亿美元": "亿美元", "万美元": "万美元",
    "美元": "美元", "港元": "港元", "亿股": "亿股", "万股": "万股",
    "股": "股", "亿": "亿", "万": "万", "万亿": "万亿", "万吨": "万吨", "吨": "吨",
    "万台": "万台", "台": "台", "万人": "万人", "亿人": "亿人",
    "人": "人", "个月": "个月", "年": "年", "天": "天", "成": "成",
}
_UNIT = "|".join(re.escape(x) for x in sorted(_UNITS, key=len, reverse=True))
_VALUE = re.compile(
    rf"(?<![A-Za-z0-9０-９.．])(?P<a>{_AMOUNT})(?:[ \t]*(?P<u>{_UNIT}))?"
    rf"(?:[ \t]*(?:[-−－‐‑–—~～至到])[ \t]*(?P<b>{_AMOUNT})"
    rf"(?:[ \t]*(?P<v>{_UNIT}))?)?(?![A-Za-z0-9０-９.．])",
    re.I,
)
_CONTEXT = re.compile(
    r"(?P<date>(?<!\d)(?:19|20)\d{2}(?:[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|[ \t]*年[ \t]*\d{1,2}[ \t]*月(?:[ \t]*\d{1,2}[ \t]*[日号])?)(?!\d))"
    r"|(?P<code>(?<!\d)\d{6}\.(?:SH|SZ|BJ|SS|HK)\b|(?:代码|证券代码)\s*[:：]?\s*\d{6}(?!\d))"
    r"|(?P<section>第[0-9一二三四五六七八九十]+[章节条项]|(?<![\w%])/0?\d{1,2}(?!\d))"
    r"|(?P<period>(?<![A-Za-z0-9])(?:19|20)\d{2}(?:[AE]|[QH][1-4]|[ \t]*年(?:度)?)?(?![A-Za-z0-9.]))",
    re.I,
)
_APPROXIMATE = re.compile(r"(?:超(?:过)?|近|约|不足|逾)?[一二三四五六七八九十]成")


def _text(raw):
    return unicodedata.normalize("NFKC", raw).replace("−", "-").strip()


def _value(raw):
    n = Decimal(_text(raw).replace(",", ""))
    return format(n.normalize(), "f") if n else "0"


def _unit(raw):
    return _UNITS.get(_text(raw).lower()) if raw else None


def mentions(text):
    """Return exact original spans, with context tokens and ambiguous values marked."""
    found = []
    spans = []
    for hit in _CONTEXT.finditer(text):
        kind = hit.lastgroup
        if kind == "period":
            tail = text[hit.end():]
            if not hit.group().endswith(("年", "度")) and re.match(
                rf"[ \t]*(?:{_UNIT}|[-–—~～至])", tail, re.I
            ):
                # With an explicit financial unit this is a quantity, not a year.
                # A following range connector alone remains ambiguous but is kept.
                continue
        raw = hit.group()
        normalized = (
            re.sub(r"[ \t]*年(?:度)?$", "", _text(raw).upper()) if kind == "period"
            else re.sub(r"[ \t]+", "", _text(raw).upper()) if kind == "date"
            else _text(raw).upper()
        )
        spans.append(hit.span())
        found.append(dict(raw=raw, start=hit.start(), end=hit.end(), kind=kind,
                          normalized=normalized, unit=None, risk="context"))
    for hit in _VALUE.finditer(text):
        if any(hit.start() < end and hit.end() > start for start, end in spans):
            continue
        a, u, b, v = (hit[name] for name in ("a", "u", "b", "v"))
        unit_a, unit_b = _unit(u), _unit(v)
        unit = unit_a or unit_b
        normalized = _value(a)
        risk = "ok" if unit else "unspecified_unit"
        entry = {}
        if b:
            last = _value(b)
            normalized = [normalized, last]
            if unit_a and unit_b and unit_a != unit_b:
                risk, unit = "mixed_units", None
                entry["endpoint_units"] = [unit_a, unit_b]
            elif Decimal(normalized[0]) > Decimal(normalized[1]):
                risk = "reversed_range"
            entry.update(lower=normalized[0] if risk not in {"mixed_units", "reversed_range"} else None,
                         upper=normalized[1] if risk not in {"mixed_units", "reversed_range"} else None)
        found.append(dict(entry, raw=hit.group(), start=hit.start(), end=hit.end(),
                          kind="range" if b else "value", normalized=normalized, unit=unit, risk=risk))
    for hit in _APPROXIMATE.finditer(text):
        found.append(dict(raw=hit.group(), start=hit.start(), end=hit.end(), kind="expression",
                          normalized=None, unit="成", risk="ambiguous_expression"))
    return sorted(found, key=lambda n: n["start"])


def candidates(refs):
    """Number non-context source spans in report order; do not mutate the text evidence."""
    output = {}
    for key, ref in refs.items():
        if key.startswith("T"):
            for n in mentions(ref["text"]):
                if n["risk"] != "context":
                    output[f"N{len(output) + 1:03}"] = {
                        **{k: v for k, v in ref.items() if k != "text"},
                        **n, "text_ref": key,
                        "review": bool(ref.get("review") or n["risk"] != "ok"),
                    }
    return output


def signature(n):
    value = n["normalized"]
    if n["kind"] == "expression":
        value = n["raw"]
    return (
        n["kind"], tuple(value) if isinstance(value, list) else value, n["unit"],
        tuple(n.get("endpoint_units", ())),
    )
