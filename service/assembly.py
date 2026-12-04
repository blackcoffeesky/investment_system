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
from service.panels import PanelService
from service.registry import ports

#: 面板服务在 ServiceBag 里的键。消费方统一用这个名字取。
PANELS = "panels"


def build_services() -> ServiceBag:
    """**生产装配**：模块端口 + 面板服务（绑定 `shared.adapter` 的真实实现）。

    只做生产装配，**不接受任何覆盖参数**——测试替换依赖走
    `ServiceBag.with_override(name, obj)`。两套覆盖方式并存时，
    "最终用了哪个依赖"要读两处优先级才说得清；只留一处就没有歧义。
    """
    from datahub import DB_PATH
    from shared.adapter import freshness as _freshness
    from shared.adapter import get_data as _get_data

    # **版本与面板必须同源**：adapter 读的是 `datahub.core.read` 里的 `DB_PATH`，
    # 这里把同一个路径交给 PanelService 做 `PRAGMA data_version` 观察。
    # 若将来 DataPort 用自定义库路径，这里要一起传，否则缓存永远"看起来有效"。
    bag: dict[str, Any] = dict(ports())
    bag[PANELS] = PanelService(_get_data, _freshness, db_path=DB_PATH)
    return ServiceBag(bag)
