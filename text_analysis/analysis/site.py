"""Publish self-contained reading pages from committed analyses and image BLOBs."""

from html import escape
from pathlib import Path
import re
from urllib.parse import urlsplit

STYLE = """
:root{font-family:system-ui,'Microsoft YaHei',sans-serif;background:#f6f6f2;color:#202a29}
body{margin:0} main{max-width:940px;margin:auto;padding:1.5rem}
nav{border-bottom:1px solid #ddd;padding:1rem;text-align:center;background:white}
a{color:#12665d} h1{line-height:1.3} h2{margin-top:2rem} p{line-height:1.75}
article,.panel{background:white;border:1px solid #dadfdb;padding:1.15rem;margin:1rem 0;border-radius:6px}
small,.muted{color:#536260}.review{color:#804a0a} .summary{font-size:1.1rem}
label{display:inline-grid;gap:.3rem;margin:.3rem .4rem .5rem 0}
input,select{padding:.48rem;max-width:100%;border:1px solid #aaa;background:white}
details{margin:.5rem 0;padding:.55rem .75rem;border-left:2px solid #8baea5;background:#f4f7f5}
summary{cursor:pointer} img{max-width:100%;height:auto} figure{margin:1rem 0}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:.5rem;border:1px solid #cfd6d1}
mark{background:#ffecaa} [hidden]{display:none} @media(max-width:560px){main{padding:.8rem}h1{font-size:1.55rem}}
"""
JS = """
const list=document.querySelector('#reports'), cards=[...list.children], form=document.querySelector('form');
const fields=['category','org','topic'];
for(const f of fields){for(const v of [...new Set(cards.flatMap(x=>x.dataset[f].split('\\u001f')).filter(Boolean))].sort()){
 const option=document.createElement('option');option.value=v;option.textContent=v;form.elements[f].append(option);
}}
function update(){
 const v=form.elements;let total=0;
 const sort=v.sort.value;
 for(const c of [...cards].sort((a,b)=>sort==='score'?(Number(b.dataset.score)-Number(a.dataset.score)||b.dataset.date.localeCompare(a.dataset.date)):b.dataset.date.localeCompare(a.dataset.date))){
 const match=fields.every(f=>!v[f].value||c.dataset[f].split('\\u001f').includes(v[f].value))
 &&(!v.from.value||c.dataset.date>=v.from.value)&&(!v.to.value||c.dataset.date<=v.to.value)
 &&c.dataset.search.toLowerCase().includes(v.search.value.trim().toLowerCase());
 c.hidden=!match;total+=Number(match);list.append(c);
 }document.querySelector('#count').textContent=total+' 篇';
}
form.addEventListener('submit',e=>e.preventDefault());form.addEventListener('input',update);update();
"""


def esc(s):
    return escape(str(s if s is not None else ""), quote=True)


def attr(data):
    return " ".join(f'data-{k}="{esc(v)}"' for k, v in data.items())


def page(title, body, home="./index.html", css="assets/style.css"):
    return f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title><link rel="stylesheet" href="{css}"><nav><a href="{home}">研报阅读</a></nav><main>{body}</main></html>'


def original_url(value):
    u = urlsplit(value or "")
    return (
        value
        if u.scheme == "https" and u.hostname == "data.eastmoney.com" and not u.username
        else ""
    )


def export(rows, docs, root: Path):
    root = Path(root)
    for folder in ("reports", "assets"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "assets/style.css").write_text(STYLE, encoding="utf8")
    (root / "assets/filter.js").write_text(JS, encoding="utf8")
    cards = []
    for record in rows:
        r = record.get("result", {})
        meta = record["metadata"]
        ident = record["identity"]
        title = meta.get("title") or "未命名研报"
        key = record["run_id"]
        if not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError("invalid run id")
        date = meta.get("date") or ""
        org = meta.get("org") or ""
        category = r.get("category", "")
        topics = r.get("industries", []) + r.get("topics", [])
        score = r.get("score")

        def evidence(ref, highlight=None):
            n = ref["page"]
            description = f"{esc(ref.get('ref'))} · 原文 P{n} · 块 {ref['order']}"
            target = docs.block(
                ident["sha256"],
                parser_id=ident["parser_id"],
                parser_version=ident["parser_version"],
                page=n,
                order=ref["order"],
            )
            exact = docs.query(
                ident["sha256"],
                parser_id=ident["parser_id"],
                parser_version=ident["parser_version"],
                page=n,
            )
            if (
                any(ref.get(k) != v for k, v in ident.items())
                or not target
                or not exact
                or exact["payload_sha256"] != ident["payload_sha256"]
            ):
                return f'<p class="review">{description} · 证据不可用</p>'
            b = target["block"]
            if "evidence_id" in ref:
                try:
                    img = docs.image(ref["evidence_id"], content=True)
                    if (
                        not img
                        or img["image_sha256"] != ref["image_sha256"]
                        or any(
                            img[k] != ident[k]
                            for k in ("sha256", "parser_id", "parser_version")
                        )
                        or (img["page_number"], img["block_order"]) != (n, ref["order"])
                    ):
                        raise ValueError("image unavailable")
                    name = img["image_sha256"] + ".png"
                    (root / "assets" / name).write_bytes(img["content"])
                    content = f'<figure><a href="../assets/{name}"><img loading="lazy" src="../assets/{name}" alt="{esc(ref.get("title"))}"></a><figcaption>{esc(ref.get("title"))} · P{n} {esc(ref.get("source"))}</figcaption></figure>'
                except (OSError, ValueError):
                    content = '<p class="review">图片缺失或校验失败</p>'
            elif "row" in ref:
                heads = b["headers"]
                width = max(
                    len(heads), max((c["column"] + 1 for c in b["cells"]), default=0)
                )
                head = "".join(
                    f"<th>{esc(' / '.join(heads[i]) if i < len(heads) else '列 ' + str(i + 1))}</th>"
                    for i in range(width)
                )
                cells = {(c["row"], c["column"]): c["text"] for c in b["cells"]}
                ts = []
                for row in sorted(
                    {c["row"] for c in b["cells"] if c["row"] >= b["header_rows"]}
                ):
                    entries = []
                    for col in range(width):
                        v = esc(cells.get((row, col), ""))
                        if row == ref["row"] and (
                            highlight is None or col == highlight
                        ):
                            v = f"<mark>{v}</mark>"
                        entries.append(f"<td>{v}</td>")
                    ts.append("<tr>" + "".join(entries) + "</tr>")
                content = (
                    '<div class="scroll"><table><thead><tr>'
                    + head
                    + "</tr></thead><tbody>"
                    + "".join(ts)
                    + "</tbody></table></div>"
                )
            else:
                content = f"<p>{esc(b.get('text'))}</p>"
            return f"<details><summary>{description}</summary>{content}</details>"

        def entries(name):
            return "".join(
                f"<article><strong>{esc(item['text'])}</strong>"
                f"<p>{esc(item['explanation'])} {esc(item['qualification'])}</p>"
                + ('<small class="review">待复核</small>' if item["review"] else "")
                + "".join(evidence(x) for x in item["resolved"])
                + "</article>"
                for item in r.get(name, [])
            )

        url = original_url(meta.get("url"))
        source = f'<p><a href="{esc(url)}">查看原件来源</a></p>' if url else ""
        heading = f'<h1>{esc(title)}</h1><p class="muted">{esc(org)} · {esc(date)} · {esc(category)} · {esc(" / ".join(topics))}</p>{source}'
        if record.get("reader_preview"):
            heading += '<p class="review">分析未通过正式校验 · 仅供待复核预览，已排除无效数字和引用</p>'
        if not r:
            body = (
                heading
                + f'<p class="review">分析失败 · {esc(record.get("error", "无完整分析"))}</p>'
            )
        else:
            rating = "".join(
                f"<li>{esc(k)} · {esc(v['score'] if v['score'] is not None else '缺失')} · {esc(v['reason'])}"
                + "".join(evidence(x) for x in v["resolved"])
                + "</li>"
                for k, v in r["quality"].items()
            )
            numbers = "".join(
                f"<article><b>{esc(' / '.join(x['header']))} · {esc(x['value'])}</b> {esc(x['unit'] or '单位未注明')}"
                + (
                    '<small class="review"> · 待复核</small>'
                    if not x["risk"]["numeric_evidence"]
                    else ""
                )
                + evidence(dict(x["location"], ref=x["ref"]), x["column"])
                + "</article>"
                for x in r["numbers"]
            )
            body = (
                heading
                + f'<small>AI 分析</small><p class="summary"><strong>{esc(r["conclusion"])}</strong></p><p>{esc(r["summary"])}</p>'
            )
            if r["summary_risks"]["review"]:
                body += '<small class="review">摘要有待复核的证据或数字</small>'
            body += f"<h2>核心观点</h2>{entries('claims')}<h2>重点数据</h2>{numbers}<h2>值得关注的图表</h2>{entries('figures')}<h2>风险与不确定性</h2>{entries('risks')}<h2>研究质量</h2><p>{esc(score if score is not None else '缺失')} · 评分覆盖 {r['coverage']}%</p><ul>{rating}</ul>"
        (root / "reports" / f"{key}.html").write_text(
            page(title, body, "../index.html", "../assets/style.css"), encoding="utf8"
        )
        desc = r.get("conclusion", "分析失败")
        words = r.get("keywords", [])
        data = attr(
            dict(
                category=category,
                org=org,
                topic="\x1f".join(topics),
                date=date,
                score=score if score is not None else -1,
                search=title + " " + " ".join(words),
            )
        )
        review = not r or bool(record.get("reader_preview")) or r["summary_risks"]["review"]
        cards.append(
            f'<article {data}><small>{esc(date)} · {esc(org)} · {esc(category)}</small><h2><a href="reports/{key}.html">{esc(title)}</a></h2><p>{esc(desc)}</p><small>{esc(" · ".join(words))} · 评分 {esc(score if score is not None else "缺失")}</small>'
            + (' <small class="review">· 待复核</small>' if review else "")
            + "</article>"
        )
    filters = "".join(
        f'<label>{label}<select name="{field}"><option value="">全部</option></select></label>'
        for field, label in (
            ("category", "分类"),
            ("org", "机构"),
            ("topic", "行业或主题"),
        )
    )
    controls = (
        '<form><label>检索<input name="search" placeholder="标题或关键词"></label><label>起始日<input name="from" type="date"></label><label>结束日<input name="to" type="date"></label>'
        + filters
        + '<label>排序<select name="sort"><option value="date">发布日期</option><option value="score">研究质量</option></select></label></form>'
    )
    (root / "index.html").write_text(
        page(
            "研报阅读",
            "<h1>研报阅读</h1>"
            + controls
            + '<p id="count"></p><section id="reports">'
            + "".join(cards)
            + '</section><script src="assets/filter.js"></script>',
        ),
        encoding="utf8",
    )
