"""统一运行时装配：模块端口 + 面板读取服务 → `ServiceBag`。

**为什么单独一层**：模块端口（`registry.ports()`）是"别人能做什么"，
面板读取（`panels`）是"取数这件装配能力"。后者不属于任何业务模块，
但 Web 路由和运维状态机都要用——所以由 service 在**一个地方**绑定，
消费方只从注入位置取，不各自 `import shared.adapter`。

Web 与运维 CLI 共用 `build_services()`，保证同一个进程里两边看到同一份服务集合。
"""

from __future__ import annotations

from typing import Any, Callable

from service.ops.context import ServiceBag
from service.registry import ports

#: 面板服务在 ServiceBag 里的键。消费方统一用这个名字取。
PANELS = "panels"


class PanelService:
    """面板读取的装配能力：**只转发** `shared.adapter`，不自己选列/对齐/截窗。

    选列、派生量、`lag_days` 推后、窗口预热这些口径都还在 adapter 里，
    这里只提供一个可注入的接缝——测试替换 `panels` 就能控制面板与新鲜度。
    """

    def __init__(self,
                 get_data: Callable[..., Any],
                 freshness: Callable[..., Any]) -> None:
        self._get_data = get_data
        self._freshness = freshness

    def get_data(self, panel: Any, *, start: str | None = None,
                 end: str | None = None, fresh: bool = False) -> Any:
        return self._get_data(panel, start=start, end=end, fresh=fresh)

    def freshness(self, panel: Any, *, today: Any = None) -> Any:
        return self._freshness(panel, today=today)

    def __repr__(self) -> str:  # pragma: no cover
        return "<PanelService>"


def build_services(*, panels: PanelService | None = None,
                   extra: dict[str, Any] | None = None) -> ServiceBag:
    """组装运行时服务：模块端口 + 面板服务（+ 可选覆盖）。

    `panels=None` 时绑定 `shared.adapter` 的真实实现；测试可传入替身，
    或用 `extra` 覆盖任意键。显式传入的东西优先。
    """
    if panels is None:
        from shared.adapter import freshness as _freshness
        from shared.adapter import get_data as _get_data

        panels = PanelService(_get_data, _freshness)

    bag: dict[str, Any] = dict(ports())
    bag[PANELS] = panels
    if extra:
        bag.update(extra)
    return ServiceBag(bag)
