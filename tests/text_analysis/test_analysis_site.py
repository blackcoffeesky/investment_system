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
