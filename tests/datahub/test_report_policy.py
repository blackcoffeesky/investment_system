from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from datahub import registration, sync
from datahub.port import DataPort
from datahub.sources.reports import eastmoney, originals
from datahub.sources.reports.policy import decide, load_policy
from datahub.sources.reports.workflow import plan
from tests.datahub.test_pdf_text import _fixture
from tests.datahub.test_research_fetch import DAY, FIRST, SECOND, _item, _response


def test_mapping_uses_right_namespace_and_has_safe_fallbacks():
    policy = load_policy()

    def get(category=1, **row):
        return eastmoney.map_candidate({**_item(FIRST), **row}, category)

    assert decide(get(industryName=""), policy).action == "download"
    assert decide(get(industryCode="000000", industryName="半导体"), policy).action == "download"
    assert decide(get(industryCode="1036", industryName="化学制药", title="算力基础设施"), policy).action == "review"
    assert decide(get(reportType=None), policy).action == "review"
    assert decide(get(stockCode="000001", title="算力基础设施"), policy).action == "skip"
    assert decide(get(industryCode="", industryName="", emIndustryCode="1036",
                      indvInduCode="1036", title="算力基础设施"), policy).action == "review"
    assert decide(get(industryCode="", industryName="未来新分类", title="电网设备"), policy).action == "review"
    assert decide(get(industryCode="910", industryName="专用设备", title="储能系统产业专题"), policy).action == "download"
    assert decide(get(industryCode="910", industryName="专用设备", title="AI 新能源观察"), policy).action == "skip"
    battery = get(industryCode="1033", industryName="电池", title="手机电池出货回升")
    assert decide(battery, policy).action == "skip"
    assert decide(replace(battery, origin=replace(battery.origin, title="储能出货专题")), policy).action == "download"
    assert decide(get(category=2, reportType=4, title="ETF和杠杆资金同步流入A股"), policy).action == "download"
    assert decide(get(category=2, reportType=4, title="A股资金日报"), policy).action == "skip"
    assert decide(get(category=2, reportType=4, title=""), policy).action == "review"


def test_central_white_list_applies_to_two_sources_and_dedup_respects_exclusion():
    policy = load_policy()
    coal = eastmoney.map_candidate({**_item(FIRST), "industryCode": "1250", "industryName": "煤炭开采"}, 1)
    other = replace(coal, origin=replace(coal.origin, source="第二个来源"))
    assert [d.action for _, d in plan([coal, other], policy)] == ["skip", "skip"]
    policy = replace(policy, industries=policy.industries | {"coal"})
    assert [d.action for _, d in plan([coal, coal, other], policy)] == ["download", "download"]
    stock = eastmoney.map_candidate({**_item(FIRST), "reportType": 2}, 0)
    conflict = replace(coal, industry="securities")
    assert [d.action for _, d in plan([coal, conflict], policy)] == ["review"]
    assert [d.action for _, d in plan([coal, stock, other], policy)] == ["skip", "download"]
    assert [d.action for _, d in plan([stock, coal], policy)] == ["skip"]


def test_research_preview_and_download_use_same_selection():
    unknown = "AP202612021832300001"
    coal = "AP202612021832300002"
    duplicate = "AP202612021832300003"
    stock = "AP202612021832300004"
    routine = "AP202612021832300005"
    downloaded = []
    body = _fixture()

    def request(url, **kwargs):
        if "reportapi" not in url:
            downloaded.append(url)
            return _response(body=body if FIRST in url else body + b"\n")
        q = kwargs["params"]["qType"]
        lists = {
            0: [{**_item(code), "reportType": 2, "title": "算力基础设施"}
                for code in (duplicate, stock)],
            1: [_item(FIRST), _item(duplicate),
                {**_item(unknown), "industryCode": "", "industryName": ""},
                {**_item(coal), "industryCode": "1250", "industryName": "煤炭开采"}],
            2: [{**_item(SECOND), "reportType": 4, "title": "宏观经济年报"},
                {**_item(routine), "reportType": 4, "title": "粤开市场日报"}],
        }
        return _response(lists[q], TotalPage=1)

    with TemporaryDirectory() as folder:
        root = Path(folder)
        db = root / "business.sqlite"
        registry = registration.load_registry(targets={"business": db})
        with (patch.object(eastmoney.requests, "get", side_effect=request),
              patch.object(sync, "MISSING_DIR", root / "logs"),
              patch.object(sync, "load_registry", return_value=registry)):
            args = ["--only", "report_original", "--start", DAY, "--end", DAY, "--force"]
            stream = StringIO()
            with redirect_stdout(stream):
                assert sync.main([*args, "--dry-run"]) == 0
            preview = stream.getvalue()
            assert "研报会下载（2）" in preview and "研报待确认（1）" in preview and "研报跳过（4）" in preview
            assert all(code in preview for code in (FIRST, SECOND, unknown, coal, duplicate, stock, routine))
            assert downloaded == [] and not db.exists() and not originals.original_directory(db).exists()

            assert sync.main(args) == 0
            assert len(downloaded) == 2 and FIRST in downloaded[0] and SECOND in downloaded[1]
            records = DataPort(db).list_report_originals()
            assert {item["origins"][0]["info_code"] for item in records} == {FIRST, SECOND}
            assert {DataPort(db).read_report_file(item["sha256"]) for item in records} == {body, body + b"\n"}

            for code in (unknown, coal, duplicate, stock, routine):
                detail = sync.run(only=["report_original"], start=DAY, end=DAY, force=True,
                                  registry=registry, param_override={"info_code": code}).iloc[0]
                assert detail["status"] == "无新增" and len(downloaded) == 2
            detail = sync.run(only=["report_original"], start=DAY, end=DAY, force=True, dry_run=True,
                              registry=registry, param_override={"info_code": stock}).iloc[0]
            assert detail["status"] == "dry" and detail["rows"] == 0
            assert detail["listing_preview"][0]["action"] == "skip"
