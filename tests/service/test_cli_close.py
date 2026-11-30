"""运维 CLI 的关闭责任：**自己建的 bag 自己关**。

`Manager` 只关它自己建的 bag；`run_cli()` 显式把 bag 传进去，所以必须由 CLI 收尾。
这条用例直接验 `run_cli()` 的 finally 路径（不碰真实运维库，用替身接管 Manager）。
"""

from __future__ import annotations

import sys

import service.assembly
import service.ops.manager as M
from service.ops.context import ServiceBag


class _SpyPanels:
    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.closed = False

    def close(self) -> None:
        self.closed = True
        self.log.append("panels")


class _SpyManager:
    """替身 Manager：只记录拿到了哪个 bag、有没有被 close。"""

    last: "_SpyManager | None" = None

    def __init__(self, states, services=None, db_path=None) -> None:
        self.services = services
        self.closed = False
        _SpyManager.last = self

    def status(self) -> dict:
        return {}

    def ack(self, msg_id, action) -> dict:
        return {}

    def reset(self, name) -> dict:
        return {}

    def run(self, only=None) -> dict:
        return {}

    def close(self) -> None:
        self.closed = True


def test_run_cli_closes_the_bag_it_created():
    log: list[str] = []
    spy_panels = _SpyPanels(log)
    real_bs, real_mgr = service.assembly.build_services, M.Manager
    old_argv = sys.argv
    service.assembly.build_services = lambda: ServiceBag({"panels": spy_panels})
    M.Manager = _SpyManager
    sys.argv = ["prog", "--status"]
    try:
        rc = M.run_cli()
    finally:
        sys.argv = old_argv
        service.assembly.build_services = real_bs
        M.Manager = real_mgr

    assert rc == 0
    assert _SpyManager.last is not None
    assert _SpyManager.last.services is not None
    assert spy_panels.closed, "run_cli 必须关闭自己创建的 panels（Manager 不拥有外部 bag）"
    assert _SpyManager.last.closed, "Manager.close() 仍应被调用（对自建 bag 有效）"
