"""装配接线：Web 路由必须走注入的 `panels` / `state`，且与 CLI 路径结果一致。

三个断言点：
1. `regenerate` 从 `services["panels"]` 取面板与新鲜度（`today` = 卡片日）
2. `regenerate` 从 `services["state"]` 取状态端口（不自己 `get_port()`）
3. `view_for(port, …)` 与 `state_view(…)` 装配出的 `state` 等价 → 卡片逐字节相同

> 仓库的测试跑器是 `tests/run_tests.py`（不带 pytest fixture），所以这里手工
> 打桩 + `try/finally` 复原，不用 `monkeypatch`。
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient

from causual.causual_core import cli as causual_cli
from causual.causual_core import pipeline
from causual.port import CausalPort, get_port
from service.app import app
from shared.adapter import Panel

DATE = "2026-11-24"
KIND = Panel.CAUSUAL_ASHARE


class _SpyPanels:
    """记录调用并转给真实实现（面板与新鲜度都真实，只看"谁被调用"）。"""

    def __init__(self, inner):
        self.inner = inner
        self.data_calls: list[tuple] = []
        self.fresh_calls: list[tuple] = []

    def get_data(self, panel, **kw):
        self.data_calls.append((panel, kw))
        return self.inner.get_data(panel, **kw)

    def freshness(self, panel, *, today=None):
        self.fresh_calls.append((panel, today))
        return self.inner.freshness(panel, today=today)


class _SpyState:
    def __init__(self, inner):
        self.inner = inner
        self.view_calls: list[str] = []
        self.profile_calls: list[str] = []

    def state_view(self, asset, panel):
        self.view_calls.append(asset)
        return self.inner.state_view(asset, panel)

    def profile(self, asset, panel):
        self.profile_calls.append(asset)
        return self.inner.profile(asset, panel)


def test_regenerate_uses_injected_panels_and_state():
    # 生产装配已经跑过（`service.app` 启动时建好）。这里**不替换整个 bag**，
    # 只临时覆盖两个键——`with_override` 退出时按原值还原，异常路径也不漏。
    services = app.state.services
    real_panels, real_state = services["panels"], services["state"]
    spy_panels = _SpyPanels(real_panels)
    spy_state = _SpyState(real_state)

    captured: dict[str, object] = {}
    real_regenerate = CausalPort.regenerate

    def _fake_regenerate(self, asset, date, panel, *, state=None, freshness=None):
        captured.update(asset=asset, date=date, panel=panel, state=state,
                        freshness=freshness)
        return Path("causual/data/output/ashare/cards/2026/11/card_x.md")

    CausalPort.regenerate = _fake_regenerate  # type: ignore[method-assign]
    try:
        with services.with_override("panels", spy_panels), \
                services.with_override("state", spy_state):
            r = TestClient(app).post(f"/card/ashare/{DATE}/regenerate",
                                     follow_redirects=False)
    finally:
        CausalPort.regenerate = real_regenerate  # type: ignore[method-assign]

    # 退出 with 后必须原样还原（不污染同进程的其他测试）
    assert services["panels"] is real_panels
    assert services["state"] is real_state

    assert r.status_code == 303, (r.status_code, r.text)
    assert get_port().panel_kind("ashare") == KIND

    # ① 面板与新鲜度都从注入的 panels 走，today = 卡片日
    assert spy_panels.data_calls == [(KIND, {})], spy_panels.data_calls
    assert spy_panels.fresh_calls == [(KIND, DATE)], spy_panels.fresh_calls

    # ② 状态端口是注入的那个
    assert spy_state.view_calls == ["ashare"], spy_state.view_calls
    assert spy_state.profile_calls == ["ashare"], spy_state.profile_calls

    # ③ 拿到的是真面板
    assert isinstance(captured["panel"], pd.DataFrame)
    assert len(captured["panel"]) > 100

    # ④ state 契约：spec / labels / profile 齐全，profile 按标签名索引
    state = captured["state"]
    assert isinstance(state, dict), type(state)
    assert "spec" in state and "labels" in state
    prof = state["profile"]
    assert isinstance(prof, pd.DataFrame)
    labels = {str(x) for x in pd.Series(state["labels"]).dropna().unique()}
    assert set(map(str, prof.index)) <= labels
    assert "label" not in prof.columns


def test_view_for_matches_cli_state_view_and_card_bytes():
    """`view_for(port, …)` 与 `state_view(…)` 等价；两条路径出的卡逐字节相同。"""
    from state_layer.port import get_port as get_state_port

    panel = causual_cli._load_panel("ashare")

    via_cli = causual_cli.state_view("ashare", panel)
    via_port = causual_cli.view_for(get_state_port(), "ashare", panel)

    assert set(via_cli) == set(via_port), set(via_cli) ^ set(via_port)
    pd.testing.assert_frame_equal(via_cli["profile"], via_port["profile"])
    pd.testing.assert_series_equal(via_cli["labels"], via_port["labels"])

    fresh = causual_cli._freshness("ashare", panel, DATE)
    d1 = Path(tempfile.mkdtemp(prefix="causual_cli_"))
    d2 = Path(tempfile.mkdtemp(prefix="causual_port_"))
    try:
        p1 = pipeline.run("ashare", panel, freshness=fresh, state=via_cli,
                          asof=DATE, out_dir=d1, quiet=True)
        p2 = pipeline.run("ashare", panel, freshness=fresh, state=via_port,
                          asof=DATE, out_dir=d2, quiet=True)
        rel = Path(p1).relative_to(d1)
        assert Path(p1).read_bytes() == (d2 / rel).read_bytes(), \
            "两条装配路径的卡片不是逐字节相同"

        detail_rel = rel.with_name(rel.name.replace("card_", "detail_"))
        if (d1 / detail_rel).exists():
            assert (d1 / detail_rel).read_bytes() == (d2 / detail_rel).read_bytes(), \
                "详情卡（吃 profile）不是逐字节相同"
    finally:
        shutil.rmtree(d1, ignore_errors=True)
        shutil.rmtree(d2, ignore_errors=True)
