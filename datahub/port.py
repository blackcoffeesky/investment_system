"""datahub 对外的能力（其他模块只能通过这里访问数据层）。

`service` 在启动时拿一次单例，放进 `Context.services["datahub"]`。
**不在这里暴露任何写接口**——写库是数据层自己的事（`/data` 页面走内部 route）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Sequence, cast

if TYPE_CHECKING:
    from datahub.check.backfill import GapPlan

import pandas as pd


@dataclass
class UpdateReport:
    """一轮 `run_update` 的结果（**每源一条** `details`，不是每表一条）。

    计数口径：

    - `ok` —— 源被调用、**写入并提交**的次数
    - `failed` —— 失败次数
    - `skipped` —— 按策略**未调用**（已覆盖 / 事件源未到间隔）
    - `unchanged` —— 被调用、且源**明确确认无新增**（`Source.declares_unchanged`）
    - `rows` —— 已提交行数，含失败源已提交的部分

    ⚠️ "被调用但返回空、原因未确认"既不算 `skipped`（它被调用了）也不算 `unchanged`
    （没确认）——状态仍是 `跳过`，且**不推进 `sync_log`**（下次还会试）。
    """

    ok: int = 0
    failed: int = 0
    skipped: int = 0
    unchanged: int = 0
    rows: int = 0
    details: list[dict] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.failed == 0

    @property
    def window_complete(self) -> bool:
        return bool(self.details) and all(row.get("window_complete") is True for row in self.details)

    @property
    def legacy_window_complete(self) -> bool:
        # The old cursor remains only for sources whose range is not known from stored periods.
        old = [row for row in self.details if row.get("gap_planned") is not True]
        return bool(old) and all(row.get("window_complete") is True for row in old)

    @property
    def all_transient(self) -> bool:
        """**有失败，且失败全是 transient**（网络抖动 / 超时 / 5xx / 限流）。

        上层用它决定：`all_transient` 时降级成 `warn`（不挡后续状态），
        否则（有 structural）仍报 `error`——否则真故障会被吞掉。
        没有失败时返回 `False`（没失败不需要降级）。
        """
        failed = [d for d in self.details if str(d.get("status")) == "失败"]
        return bool(failed) and all(
            str(d.get("kind") or "structural") == "transient" for d in failed)

    def summary(self) -> str:
        return (f"更新 {self.ok} 个源（{self.rows} 行）、跳过 {self.skipped}、无新增 {self.unchanged}、失败 {self.failed}")


@dataclass
class IntakeReport:
    table: str = ""
    written: int = 0
    parsed: int = 0
    message: str = ""
    changes: pd.DataFrame | None = None

    @property
    def success(self) -> bool:
        return not self.message.startswith("失败")


class DataPort:
    """进程内 API。不做缓存、不做变换——数据层给什么就是什么。"""

    def __init__(self, db_path: Path | str | None = None):
        from datahub import DB_PATH

        self.db_path = db_path or DB_PATH

    # ---------------- 读
    def read(self, name: str, *, column: str | None = None,
             start: str | None = None, end: str | None = None,
             codes: list[str] | None = None, sha256: str | None = None):
        """读一张表。`codes` 只对 long/static 有意义，其余 kind 会告警并忽略。"""
        from datahub.core.read import read

        return read(name, column=column, start=start, end=end, codes=codes, path=Path(self.db_path),
                    sha256=sha256)

    def read_many(self, names: list[str], *, start: str | None = None,
                  end: str | None = None) -> pd.DataFrame:
        from datahub.core.read import read_many

        return read_many(names, start=start, end=end, path=Path(self.db_path))

    def stock_consensus_asof(self, day: str, *, codes: list[str] | None = None) -> pd.DataFrame:
        """Shanghai end-of-day consensus state. Future observations are not visible."""
        from datahub.core.read import stock_consensus_asof

        return stock_consensus_asof(day, codes=codes, path=Path(self.db_path))

    def list_report_originals(self, sha256: str | None = None) -> list[dict]:
        from datahub.core.read import list_report_originals

        return list_report_originals(Path(self.db_path), sha256)

    def read_report_file(self, sha256: str) -> bytes:
        from datahub.core.read import report_original_status
        from datahub.sources.reports.originals import original_directory

        db = Path(self.db_path)
        result = report_original_status(db, original_directory(db), sha256, include_bytes=True)
        if result is None or result["status"] != "available":
            raise ValueError(f"{sha256}: {result['status'] if result else 'unregistered'}")
        return result["content"]

    def report_original_status(self, sha256: str) -> dict | None:
        """Check whether a registered report has a usable PDF in the original store."""
        from datahub.core.read import report_original_status
        from datahub.sources.reports.originals import original_directory

        db = Path(self.db_path)
        return report_original_status(db, original_directory(db), sha256)

    def series_map(self, names: list[str], *,
                   start: str | None = None, end: str | None = None,
                   codes: list[str] | None = None) -> dict[str, pd.Series]:
        """把若干张表读成 {key: Series}（**时序数据主接口**）。

        ⚠️ **上层不要直接调我**：其他模块只通过 `shared.adapter.get_data` 声明自己要什么，
        而且只在 `cli.py` / `service/` / `web/routes.py` 这些**装配点**调；
        核心代码（`pipeline` / `features` / `analysis`）只接收传进来的 `DataFrame`。
        这条有静态测试钉住（`tests/cross/test_layering.py`）。

        - single → `{表名: Series}`
        - multi  → `{表名: 列名}`
        - long   → pivot 成宽表后 `{表名: 代码}`（`codes` 会**下推到 SQL**）
        - static → **跳过并告警**：没有日期轴，本来就不是时间序列

        `start` / `end` 是**闭区间**，`None` = 不过滤（向后兼容）；
        `codes` 只对 **long** 表有意义——传给了 single/multi 会**打一行警告并忽略**，
        不能静默忽略（否则调用方以为筛过了，其实拿到全量）。
        ⚠️ long 表的 key 集合**随窗口收缩**：窗口内没有数据的代码不会出现在结果里
        （不等于"这只被筛掉了"，只是这段区间它确实没数据）。

        每个名字**单独判 kind**：一批名字里可能混着 long 和 single，不能假设同 kind。

        static 跳过而不是抛异常：调用方常把整份表清单直接传进来，
        一张 `company` 不该把整个面板带崩（它的 code/name 是文本，`astype(float)` 必炸）。

        装配规则只写在这一个地方，四个调用方（两个 CLI、service、web）
        不用各写一遍。
        """
        import sys

        from datahub.derive import DERIVED
        from datahub.core.read import _long_columns, kind_of, read, read_long
        from datahub.core.read import pivot as pivot_long

        path = Path(self.db_path)
        out: dict[str, pd.Series] = {}

        def add_long(name: str, frame: pd.DataFrame, value: str, *, keep_missing: bool = False) -> None:
            wide = pivot_long(frame, value, keep_missing=keep_missing)
            for code in wide.columns:
                out[f"{name}:{code}"] = cast(pd.Series, wide[code]).astype(float)

        for t in names:
            if t in DERIVED:
                d = DERIVED[t]
                if d.shape == "long":
                    got = d.func(start=start, end=end, codes=codes, path=path)
                    add_long(t, got, d.columns[0], keep_missing=True)
                else:
                    got = d.func(start=start, end=end, path=path)
                    if got is None or got.empty:
                        continue
                    for c in got.columns:
                        out[f"{t}:{c}"] = cast(pd.Series, got[c]).astype(float)
                continue
            kind = kind_of(t, path=path)
            if kind == "eav":
                # EAV（如 `finances`）：没有 code/date 轴，不是时间序列。
                # 和 static 一样**跳过并告警**，不把整个面板带崩；要取请按
                # (实体, 期间) 直接查表。
                print(f"[datahub] series_map 跳过 EAV 表 {t!r}：没有 code/date 轴，"
                      f"不是时间序列（登记在 schema.EAV_TABLES）", file=sys.stderr)
                continue
            if kind == "static":
                print(f"[datahub] series_map 跳过 static 表 {t!r}：没有日期轴，"
                      f"不是时间序列", file=sys.stderr)
                continue
            if kind == "long":
                df = read_long(t, start=start, end=end, codes=codes, path=path)
                if df.empty:
                    continue
                value = "close" if "close" in df.columns else _long_columns(t)[0]
                add_long(t, df, value)
            else:
                if codes:
                    print(f"[datahub] series_map：{t!r} 是 {kind} 表，不支持 codes 过滤"
                          f"（已忽略，返回全量）", file=sys.stderr)
                s = read(t, start=start, end=end, path=path)
                if s is None:
                    continue
                if isinstance(s, pd.DataFrame):
                    for c in s.columns:
                        out[f"{t}:{c}"] = cast(pd.Series, s[c]).astype(float)
                else:
                    out[t] = cast(pd.Series, s)
        return out

    def freshness(self, tables: Sequence[str], *,
                  today: str | None = None) -> list[dict]:
        """每张表的**新鲜度**：`stale`（是否过期）与 `overdue`（是否超出宽限）。

        两个布尔量含义不同（见 `datahub.check.freshness` 的 docstring）：
        `stale & ~overdue` = 源还没发布（正常）；`stale & overdue` = 忘记更新（报警）。

        `today=None` → 用今天；传固定日期便于测试。
        表名不在 `metadata` 里会**打印告警**（清单漂移 = 监控失效）。
        """
        from datahub.check import freshness as _freshness

        return _freshness(tables, today=today)

    def data_health(self, today: str | None = None) -> list[dict]:
        """返回已登记数据表的覆盖情况与新鲜度判定（每表一行）。

    `ok` / `watch` / `alarm` = "已覆盖" / "落后但在宽限内" / "该报了"；
    **消息级别、阻塞与静音由调用方决定**——数据层只给判定，不做通知策略。
    """
        from datahub.check import data_health as _data_health

        return _data_health(today, path=Path(self.db_path))

    def tables(self) -> list[str]:
        from datahub.core.read import tables

        return tables(path=Path(self.db_path))

    def metadata(self) -> pd.DataFrame:
        from datahub.core.read import metadata

        return metadata(path=Path(self.db_path))

    def check(self) -> pd.DataFrame:
        from datahub.check import run

        return run(path=Path(self.db_path))

    def missing(self) -> pd.DataFrame:
        from datahub.check import missing_table

        return missing_table(path=Path(self.db_path))

    def covered_tables(self) -> set[str]:
        """被**启用源**覆盖的表名（含 "a|b" 拆表的每一张）。"""
        from datahub.registration import load_registry

        return load_registry().scheduled_tables(enabled_only=True)

    def plan_fetch_gaps(self, *, end: str, months: int = 3) -> GapPlan:
        """Plan read-only automatic gap repair for explicitly registered sources."""
        from datahub.check.backfill import plan, plan_unresolved
        from datahub.registration import BUSINESS_TARGET, load_registry

        path = Path(self.db_path)
        registry = load_registry(targets={BUSINESS_TARGET: path})
        try:
            return plan(path, registry, end=end, months=months)
        except Exception as exc:  # Preflight is advisory; other sources can still run.
            return plan_unresolved(registry, f"{type(exc).__name__}: {exc}", end=end)

    # ---------------- 受控动作
    def run_update(self, start: str | None = None, end: str | None = None,
                   only: list[str] | None = None, *, dry_run: bool = False,
                   param_override: dict[str, str] | None = None,
                   gap_plan: GapPlan | None = None) -> UpdateReport:
        from datahub import DB_PATH
        from datahub.registration import BUSINESS_TARGET, load_registry
        from datahub.sync import run

        # 缓存失效不在这里做：面板缓存归 `service/panels.py::PanelService`，
        # 它按 `PRAGMA data_version` 发现自己库有新提交后清空（跨进程同样有效）。
        registry = (None if Path(self.db_path) == Path(DB_PATH) else
                    load_registry(targets={BUSINESS_TARGET: self.db_path}))
        options = {}
        if dry_run:
            options["dry_run"] = True
        if param_override is not None:
            options["param_override"] = param_override
        df = run(start=start, end=end, only=only, registry=registry, gap_plan=gap_plan, **options)
        # 空报告（没有任何源被选中 / 全部被过滤掉）不能炸：`df["status"]` 会 KeyError，
        # 而那个报错读起来像"源挂了"，实际是"这张表不归 update 管"。
        if df is None or len(df) == 0 or "status" not in df.columns:
            return UpdateReport(ok=0, failed=0, rows=0, details=[])
        # `skipped` 只算**按策略未调用**的（`_called=False`）；"调用了但返回空、原因未确认"
        # 状态也是 `跳过`，但它被调用过 —— 靠 `_called` 区分，不进 skipped 计数。
        called = df["_called"] if "_called" in df.columns else None
        ok = int((df["status"] == "ok").sum()) if len(df) else 0
        failed = int((df["status"] == "失败").sum()) if len(df) else 0
        unchanged = int((df["status"] == "无新增").sum()) if len(df) else 0
        if called is not None:
            skipped = int(((df["status"] == "跳过") & (~called.astype(bool))).sum())
        else:
            skipped = int((df["status"] == "跳过").sum())
        rows = int(df.loc[df["status"].isin(["ok", "失败"]), "rows"].sum())
        details = df.drop(columns=[c for c in ("_called",) if c in df.columns]).to_dict("records")
        return UpdateReport(ok=ok, failed=failed, skipped=skipped, unchanged=unchanged,
                            rows=rows, details=details)

    def run_intake(self, source: str, path: str, load: bool = True, *,
                   kind: str | None = None) -> IntakeReport:
        from datahub import registration
        from datahub.intake import IntakeError, submit_file
        registry = registration.load_registry(targets={registration.BUSINESS_TARGET: self.db_path})
        dataset = registry.intake_dataset(source)
        table = ", ".join(dataset.tables) if dataset is not None else ""
        kind = kind or ("standard" if Path(path).suffix.lower() == ".csv" else "raw")
        try:
            result = submit_file(source, path, load=load, kind=kind, registry=registry)
        except IntakeError as exc:
            return IntakeReport(table=table, written=0, parsed=0, message=f"失败（{exc.stage}）：{exc}")
        return IntakeReport(table=table, written=result.written_rows, parsed=result.parsed_rows,
                            message="成功", changes=result.flat_changes())

    def __repr__(self) -> str:  # pragma: no cover
        return f"<DataPort {self.db_path}>"


_INSTANCE: DataPort | None = None


def get_port() -> DataPort:
    """模块级单例：注册表里的 factory 指向它。"""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = DataPort()
    return _INSTANCE
