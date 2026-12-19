"""状态运行期上下文：状态机子类能用什么，全在这里。

不放 kernel / 不放进公共层——只有状态机用得到它。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


class ServiceBag:
    """按模块名取 port。

    缺端口在**取的时候**就报错——而不是让状态跑到一半才发现是 None。
    """

    def __init__(self, ports: dict[str, Any] | None = None):
        self._ports: dict[str, Any] = dict(ports or {})

    def __getitem__(self, name: str) -> Any:
        if name not in self._ports:
            have = "、".join(sorted(self._ports)) or "（无）"
            raise KeyError(
                f"模块 {name} 没有暴露 service_port。现有端口：{have}。"
                "检查该模块 register 时的 service_port_factory。")
        return self._ports[name]

    def get(self, name: str, default: Any = None) -> Any:
        return self._ports.get(name, default)

    def __contains__(self, name: str) -> bool:
        return name in self._ports

    def names(self) -> list[str]:
        return sorted(self._ports)

    @contextmanager
    def with_override(self, name: str, obj: Any):
        """临时替换某个服务（测试用），退出时原样还原。

        比直接改 `_ports` 干净：`with` 结束后一定还原，异常路径也不会漏。
        """
        had = name in self._ports
        old = self._ports.get(name)
        self._ports[name] = obj
        try:
            yield obj
        finally:
            if had:
                self._ports[name] = old
            else:
                self._ports.pop(name, None)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ServiceBag {self.names()}>"


@dataclass
class Context:
    services: ServiceBag = field(default_factory=ServiceBag)
    logger: Any = None
    state_name: str = ""
    store: Any = None
    run_id: str = ""
    regular_fetch: bool = True
    gap_facts: tuple[str, dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        if self.logger is None:
            import logging

            self.logger = logging.getLogger("service.ops")

    @property
    def data(self):
        """数据层端口的快捷方式（几乎所有状态都要用）。"""
        return self.services["datahub"]

    @property
    def panels(self):
        """面板读取服务的快捷方式（与 `data` 对称）。

        状态机**不直接 import `shared.adapter`**：面板与新鲜度都从这里取，
        测试替换 `services["panels"]` 就能控制它们。
        """
        return self.services["panels"]
