from pathlib import Path
from tempfile import TemporaryDirectory

from text_analysis.analysis.site import export


def test_site_escapes_failed_result_and_rejects_unsafe_source():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        record = dict(
            run_id="a" * 32,
            identity={},
            metadata={
                "title": "<script>bad()</script>",
                "url": "javascript:bad()",
                "org": "<img>",
            },
            error="<img src=x onerror=bad()>",
        )
        export([record], None, root)
        html = (root / "index.html").read_text("utf8")
        detail = (root / "reports" / ("a" * 32 + ".html")).read_text("utf8")
        assert "&lt;script&gt;" in html and "<script>bad()" not in html
        assert "javascript:bad()" not in detail
        assert "分析失败" in detail and "&lt;img src=x" in detail


def _legacy_row(run_id, status, report_id=None):
    row = dict(
        run_id=run_id, status=status, report_id=report_id, sha256="a" * 64,
        identity={"sha256": "a" * 64}, config={"mode": "C"},
        metadata=dict(title="报告", org="机构", date="2026-12-01", category=None),
    )
    if status != "failed":
        row["result"] = dict(
            conclusion="结论", summary="摘要", quality={}, numbers=[], coverage=0,
            summary_risks={"review": status == "review"},
        )
        row["reader_preview"] = status == "review"
    return row


def test_export_index_only_historical_preview_and_failure():
    from text_analysis.analysis.site import project
    indexed = dict(report_id="b" * 64, sha256="a" * 64, title="报告", org="机构",
                   published_date="2026-12-01", url=None, parse_version_requested="1")
    historical = _legacy_row("1" * 32, "complete")
    failed = _legacy_row("2" * 32, "failed", indexed["report_id"])
    second = dict(indexed, report_id="c" * 64, sha256="d" * 64, title="仅索引")
    third = dict(indexed, report_id="f" * 64, sha256="9" * 64, title="尚无可读结果")
    preview = _legacy_row("3" * 32, "review", third["report_id"])
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        rows = list(project([indexed, second, third], [historical, failed, preview]))
        assert [x["run_id"] for x in rows] == ["1" * 32, "c" * 32, "3" * 32]
        export(rows, None, root)
        first = (root / "reports" / ("1" * 32 + ".html")).read_text("utf8")
        assert "历史阅读结果" in first and "较新的运行未严格通过" in first
        only = (root / "reports" / ("c" * 32 + ".html")).read_text("utf8")
        assert "暂无指定版本解析" in only
        peek = (root / "reports" / ("3" * 32 + ".html")).read_text("utf8")
        assert "仅供待复核预览" in peek
        assert not (root / "reports" / ("2" * 32 + ".html")).exists()


def test_legacy_origin_ambiguity_not_merged_and_failure_displays():
    from text_analysis.analysis.site import project
    one = dict(report_id="b" * 64, sha256="a" * 64, title="一", org=None,
               published_date=None, url=None)
    two = dict(one, title="二", report_id="c" * 64)
    failed = _legacy_row("2" * 32, "failed")
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        rows = list(project([one, two], [failed]))
        assert len(rows) == 3 and all(r["index_only"] for r in rows[:2])
        export(rows, None, root)
        detail = (root / "reports" / ("2" * 32 + ".html")).read_text("utf8")
        assert "分析失败" in detail
