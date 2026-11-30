"""面板读取服务：**缓存与跨进程失效**，只做转发 + 缓存。

职责边界（三者不重叠）：

```
service/panels.py     缓存、版本检查、并发、返回副本
service/assembly.py   创建本服务，绑定 adapter 与同一数据源的变更检测
shared/adapter        构建 DataFrame（选列 / 对齐 / 预热 / 派生量 / 截窗）
```

**失效策略（第一版：全库失效）**：缓存里只记一个版本号，来自 `PRAGMA data_version`。
另一个进程对同一个库文件提交后，本进程的观察连接会在下一次 `PRAGMA data_version`
看到变化 → 清空本实例的全部面板。不做按表失效、TTL、mtime 校验。

**版本与面板必须同源**：`db_path` 必须和 adapter 实际读的那个库是同一个文件。
从 A 库取版本、从 B 库建面板会让缓存永远"看起来有效"。
"""

from __future__ import annotations

import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

#: web 进程里同时存活的面板数（日/月频 × 2 资产 ≈ 4）。满了淘汰最久未用。
DEFAULT_MAX_ENTRIES = 4


class PanelService:
    """带缓存的面板读取器：一个实例绑定**一个数据库文件**。

    并发：一把锁保护"读版本 / 清缓存 / 查缓存 / 发布缓存"。
    构建面板在锁外做（可能几秒），发布前再核一次版本——旧请求即使更晚完成，
    也不能把旧面板放回缓存。
    """

    def __init__(self,
                 get_data: Callable[..., Any],
                 freshness: Callable[..., Any],
                 *,
                 db_path: str | Path,
                 max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._get_data = get_data
        self._freshness = freshness
        self._db_path = str(db_path)
        self._max = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._cache: OrderedDict[tuple[Any, Any, Any], Any] = OrderedDict()
        self._ver: int | None = None
        self._con: sqlite3.Connection | None = None
        self._builds = 0

    # ---------------- 版本观察
    def _connect(self) -> sqlite3.Connection:
        # 独立连接：只读 `PRAGMA data_version`，从不写。
        # `check_same_thread=False` + 外层锁，允许在后台线程（运维状态机）里用。
        con = sqlite3.connect(self._db_path, timeout=5.0, check_same_thread=False)
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def version(self) -> int:
        """当前库的 `data_version`。连接失效时重建（并让缓存全部失效）。"""
        with self._lock:
            if self._con is None:
                self._con = self._connect()
            try:
                return int(self._con.execute("PRAGMA data_version").fetchone()[0])
            except sqlite3.Error:
                self._close_locked()
                self._con = self._connect()
                self._ver = None
                return int(self._con.execute("PRAGMA data_version").fetchone()[0])

    def _close_locked(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            except sqlite3.Error:
                pass
            self._con = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()
            self._cache.clear()
            self._ver = None

    # ---------------- 读取
    def get_data(self, panel: Any, *, start: str | None = None,
                 end: str | None = None, fresh: bool = False) -> Any:
        """取面板；命中返回**副本**。

        流程：锁内读版本 →（变则清空）→ 查缓存 → 锁外构建 → 锁内复核版本 → 发布。
        构建期间有新提交时丢弃本次结果并重试一次；再变则报错（不猜新旧）。
        """
        key = (panel, start, end)
        with self._lock:
            ver = self._sync_version_locked()
            if not fresh:
                hit = self._cache.get(key)
                if hit is not None:
                    self._cache.move_to_end(key)
                    return hit.copy()

        last_err: Exception | None = None
        for _ in range(2):          # 首次 + 一次重试
            built = self._get_data(panel, start=start, end=end)
            with self._lock:
                self._builds += 1
                now = self._sync_version_locked()
                if now == ver:
                    self._cache[key] = built
                    self._cache.move_to_end(key)
                    self._evict_locked()
                    return built.copy()
                # 构建期间库变了：这次的结果可能基于混合快照，丢弃重来
                ver = now
            last_err = RuntimeError(
                "面板构建期间数据库被提交，结果已丢弃（重试一次仍冲突）")
        raise last_err  # type: ignore[misc]

    def _sync_version_locked(self) -> int:
        """读版本；与上次不同就清空缓存（全库失效）。"""
        ver = self.version()
        if self._ver is None:
            self._ver = ver
        elif ver != self._ver:
            self._ver = ver
            self._cache.clear()
        return ver

    def _evict_locked(self) -> None:
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)

    # ---------------- 其它
    def freshness(self, panel: Any, *, today: Any = None) -> Any:
        """新鲜度直接转发（不走缓存：它本身是一次轻查询）。"""
        return self._freshness(panel, today=today)

    def stats(self) -> dict[str, int]:
        """给测试/诊断用：当前缓存条目数、本实例累计构建次数。"""
        with self._lock:
            return {"entries": len(self._cache), "builds": self._builds}

    def __repr__(self) -> str:  # pragma: no cover
        return f"<PanelService db={Path(self._db_path).name} max={self._max}>"
