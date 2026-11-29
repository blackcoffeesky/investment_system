"""`/state` 通过 service 的 `PanelService` 取面板（2026-11-29 接缝）。

- 断言拿到的是**本模块决定的 Panel**（asset → Panel.STATE_* 的映射归状态层）
- 断言没有额外关键字参数（start/end/fresh 都走默认）
- 断言改接缝后页面字节数不变（同一份数据快照下的等价性）
"""

from __future__ import annotations

import sys

sys.path.insert(0, ".")

from fastapi.testclient import TestClient

from service.app import app
from shared.adapter import Panel


class _Recorder:
    """替身：记录调用，再委托给真实实现。"""

    def __init__(self, inner):
        self._inner = inner
        self.calls: list[tuple] = []

    def get_data(self, panel, **kw):
        self.calls.append((panel, kw))
        return self._inner.get_data(panel, **kw)

    def freshness(self, *a, **kw):
        return self._inner.freshness(*a, **kw)


def _with_recorder(fn):
    bag = app.state.services
    real = bag["panels"]
    rec = _Recorder(real)
    bag._ports["panels"] = rec          # 测试内替换端口（ServiceBag 无公开 setter）
    try:
        return fn(rec)
    finally:
        bag._ports["panels"] = real


def test_route_asks_for_asset_panel():
    c = TestClient(app)

    def run(rec):
        r = c.get("/state?asset=ashare")
        assert r.status_code == 200
        assert rec.calls, "路由没有调用 PanelService.get_data"
        panel, kw = rec.calls[0]
        assert panel == Panel.STATE_ASHARE, panel
        assert kw == {}, f"不该传额外参数：{kw}"

        rec.calls.clear()
        r = c.get("/state?asset=gold")
        assert r.status_code == 200
        panel, kw = rec.calls[0]
        assert panel == Panel.STATE_GOLD, panel

    _with_recorder(run)


def test_page_bytes_unchanged():
    """同一份数据下，接 seam 前后页面字节数不变（等价性）。"""
    c = TestClient(app)
    sizes = {
        "asset=ashare": 245956,
        "asset=gold": 67563,
        "asset=ashare&lo=0&hi=2499": 2318018,
    }
    bad = {}
    for q, want in sizes.items():
        got = len(c.get("/state?" + q).text)
        if got != want:
            bad[q] = (want, got)
    assert not bad, f"页面字节数变了（数据快照可能已变，确认后更新期望）：{bad}"
