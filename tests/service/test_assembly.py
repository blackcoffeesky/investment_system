"""运行时装配：模块端口 + 面板服务（`panels`）。

这一层的价值是**一个注入接缝**：Web 路由与运维状态机都从 `ServiceBag` 取面板，
测试替换 `panels` 就能控制"面板与新鲜度从哪来"，不必改生产代码。
"""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pandas as pd

from service.assembly import PANELS, PanelService, build_services
from service.ops.context import Context, ServiceBag


class FakePanels:
    """记录调用的面板替身：断言"谁用什么参数取了哪个面板"。"""

    def __init__(self, frame: pd.DataFrame | None = None, rows: list | None = None):
        self.frame = frame if frame is not None else pd.DataFrame({"close": [1.0]})
        self.rows = rows if rows is not None else [{"table": "t", "freq": "D"}]
        self.calls: list[tuple] = []

    def get_data(self, panel, *, start=None, end=None, fresh=False):
        self.calls.append(("get_data", panel, start, end, fresh))
        return self.frame

    def freshness(self, panel, *, today=None):
        self.calls.append(("freshness", panel, today))
        return self.rows


def _temp_db(tmp: Path | None = None) -> Path:
    """PanelService 需要一个真实库文件（版本检查走 `PRAGMA data_version`）。"""
    d = Path(tempfile.mkdtemp(prefix="assembly_")) if tmp is None else tmp
    db = d / "t.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS t(x)")
    con.commit()
    con.close()
    return db


def test_panel_service_forwards_arguments():
    seen: list[tuple] = []

    frame = pd.DataFrame({"close": [1.0]})

    def fake_get_data(panel, *, start=None, end=None):
        seen.append(("get_data", panel, start, end))
        return frame

    def fake_freshness(panel, *, today=None):
        seen.append(("freshness", panel, today))
        return "rows"

    svc = PanelService(fake_get_data, fake_freshness, db_path=_temp_db())
    out = svc.get_data("P", start="2026-01-01", end="2026-02-01", fresh=True)
    assert list(out.columns) == ["close"]
    assert svc.freshness("P", today="2026-02-02") == "rows"
    assert seen == [("get_data", "P", "2026-01-01", "2026-02-01"),
                    ("freshness", "P", "2026-02-02")]


def test_build_services_has_panels_and_module_ports():
    bag = build_services()
    assert PANELS in bag
    # 模块端口照旧由注册表提供（不因装配函数而消失）
    assert set(bag.names()) >= {"datahub", "state", "causual", PANELS}


def test_build_services_binds_real_panel_service():
    """生产装配绑定的是真实 `PanelService`——**没有**测试专用参数可传。

    替换依赖只有一条路：`with_override`。
    """
    bag = build_services()
    assert isinstance(bag[PANELS], PanelService)
    import inspect

    assert not list(inspect.signature(build_services).parameters)


def test_with_override_replaces_panels_and_restores():
    bag = build_services()
    real = bag[PANELS]
    fake = FakePanels()
    with bag.with_override(PANELS, fake):
        assert bag[PANELS] is fake
    assert bag[PANELS] is real          # 退出必还原（异常路径同样还原）


def test_context_panels_matches_data_shape():
    fake = FakePanels()
    bag = ServiceBag({PANELS: fake, "datahub": object()})
    ctx = Context(services=bag)
    assert ctx.panels is fake          # 与 ctx.data 对称
    assert ctx.data is bag["datahub"]


def test_manager_default_gets_panels():
    """`Manager(services=None)` 必须走统一装配——否则运维状态机拿不到 panels。"""
    from service.ops.manager import Manager
    from service.ops.states import STATES

    mgr = Manager(STATES, services=None, db_path=None)
    assert PANELS in mgr.services
    assert {"datahub", "state", "causual"} <= set(mgr.services.names())


def test_manager_keeps_explicit_bag():
    """显式传入的 bag 原样保留（测试与其他调用者可完全控制依赖）。"""
    from service.ops.manager import Manager
    from service.ops.states import STATES

    mine = ServiceBag({"panels": FakePanels()})
    mgr = Manager(STATES, services=mine, db_path=None)
    assert mgr.services is mine


def test_missing_port_raises_at_access():
    """缺端口在**取的时候**报错，而不是跑到一半发现是 None。"""
    bag = ServiceBag({PANELS: FakePanels()})
    try:
        bag["datahub"]
    except KeyError as e:
        assert "datahub" in str(e) and "panels" in str(e), e
    else:
        raise AssertionError("缺端口没有报错")
