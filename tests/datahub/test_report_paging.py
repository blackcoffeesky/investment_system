"""Validate the complete provider listing before any filtering or download."""
from unittest.mock import patch

import requests

from datahub.sources.reports import eastmoney
from tests.datahub.test_research_fetch import DAY, FIRST, SECOND, _item, _response

THIRD = "AP202612021832307211"
FOURTH = "AP202612021832307212"


def _page(items, *, hits=None, page=1, **overrides):
    count = len(items) if hits is None else hits
    return _response(items, hits=count, TotalPage=(count + 1) // 2, pageNo=page, **overrides)


def _discover(industry, *, stock=None, **options):
    calls = []

    def request(url, **kwargs):
        assert url == "https://reportapi.eastmoney.com/report/list"
        params = kwargs["params"]
        category, page = params["qType"], params["pageNo"]
        calls.append((category, page))
        if category == 1:
            return industry(page, calls)
        if category == 0 and stock is not None:
            return stock
        return _page([])

    with (patch.object(eastmoney, "_LIST_PAGE_SIZE", 2),
          patch.object(eastmoney.requests, "get", side_effect=request)):
        return eastmoney.discover(DAY, DAY, **options), calls


def _reject(industry, text, **options):
    try:
        _discover(industry, **options)
    except (ValueError, requests.HTTPError) as exc:
        assert text in str(exc), exc
    else:
        raise AssertionError(f"accepted bad listing: {text}")


def test_report_paging_complete_empty_single_multi_and_before_local_filtering():
    found, calls = _discover(lambda page, timeline: _page([]))
    assert found == [] and calls == [(0, 1), (1, 1), (2, 1)]
    found, _ = _discover(lambda p, t: _page([_item(FIRST)]))
    assert [c.origin.info_code for c in found] == [FIRST]

    def paged(page, timeline):
        items = [_item(FIRST), _item(SECOND, "2026-12-01")] if page == 1 else [_item(THIRD)]
        return _page(items, hits=3, page=page)

    found, calls = _discover(paged, stock=_page([{**_item(FIRST), "reportType": 2}]))
    assert [c.origin.info_code for c in found] == [FIRST, FIRST, THIRD]  # The duplicate is across categories.
    assert calls == [(0, 1), (1, 1), (1, 2), (2, 1)]
    found, calls = _discover(paged, info_code=THIRD)
    assert [c.origin.info_code for c in found] == [THIRD] and (1, 2) in calls
    _reject(paged, "未出现在", info_code=FOURTH)
    _reject(paged, "分页上限", max_pages=1)


def test_report_paging_rejects_positive_empty_first_middle_and_tail():
    broken = _response([], hits=3, TotalPage=1)  # Original false-success regression, exactly as reported.
    _reject(lambda p, t: broken, "TotalPage")
    _reject(lambda p, t: _page([], hits=2), "应有 2 条")
    _reject(lambda p, t: _page([_item(FIRST), _item(SECOND)] if p == 1 else [],
                               hits=3, page=p), "第 2 页应有 1 条", info_code=FIRST)
    _reject(lambda p, t: _page([_item(FIRST), _item(SECOND)] if p == 1 else [],
                               hits=5, page=p), "第 2 页应有 2 条")

    def page_failed(p, timeline):
        if p == 1:
            return _page([_item(FIRST), _item(SECOND)], hits=3)
        failed = _page([], hits=3, page=p)
        failed.raise_for_status.side_effect = requests.HTTPError("fixture middle page HTTP failure")
        return failed

    _reject(page_failed, "middle page HTTP failure")


def test_report_paging_requires_metadata_and_valid_row_identity():
    for key in ("hits", "TotalPage", "size", "pageNo", "data"):
        response = _page([_item(FIRST)])
        response.json.return_value.pop(key)
        _reject(lambda p, t: response, key)
    _reject(lambda p, t: _page([_item(FIRST)], page=2), "返回页码")
    _reject(lambda p, t: _page([_item(FIRST)], size=2), "size=2")
    _reject(lambda p, t: _page([{"publishDate": DAY}]), "infoCode")
    _reject(lambda p, t: _page([{"infoCode": FIRST}]), "publishDate")


def test_report_paging_drift_restarts_once_and_does_not_mix_pages():
    def moving(page, calls):
        attempt = calls.count((1, 1))
        if attempt == 1:
            return (_page([_item(FIRST), _item(SECOND)], hits=3) if page == 1
                    else _page([_item(THIRD), _item(FOURTH)], hits=4, page=2))
        return _page([_item(THIRD), _item(FOURTH)])

    found, calls = _discover(moving)
    assert [c.origin.info_code for c in found] == [THIRD, FOURTH]
    assert calls == [(0, 1), (1, 1), (1, 2), (1, 1), (2, 1)]

    def persistently_moving(page, calls):
        return (_page([_item(FIRST), _item(SECOND)], hits=3) if page == 1
                else _page([_item(THIRD), _item(FOURTH)], hits=4, page=2))

    _reject(persistently_moving, "重读仍不完整")
    _reject(lambda p, t: _page([_item(FIRST), _item(SECOND)] if p == 1 else [_item(FIRST)],
                               hits=3, page=p), "重复 infoCode")
