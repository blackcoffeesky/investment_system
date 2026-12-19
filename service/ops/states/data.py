"""数据层的两个状态：抓取 → 数据检查（手工表逾期 + 日期缺口）。

一个模块一个文件：同一模块的状态共享常量与判断逻辑，放在一起才不会散。
**新鲜度不在这里判**：`ctx.data.data_health()` 给出每张表该不该报、报几级；
本模块只决定消息级别、阻塞策略、告警 key 与静音 period，以及 start/run/end 的编排。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from service.ops.states.base_state import BaseState
from service.ops.messages import Message, MessageLevel, StateResult

from service.ops.watchdog import history_start


# ---------------------------------------------------------------- 常量
def _business_date() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


# 新鲜度判定**只在数据层**（`datahub.port.data_health`）：期望覆盖日、宽限、
# SPARSE 上限、空表与冻结表的分类都由那边给结论。这里只决定消息级别与阻塞策略。


# ---------------------------------------------------------------- 状态
class GapCheckState(BaseState):
    name = "gap_check"
    label = "查漏"
    replayable = True

    def start(self, ctx) -> None:
        pass

    def end(self, ctx) -> None:
        pass

    def run(self, ctx) -> StateResult:
        end = _business_date()
        ctx.gap_facts = (end, {})
        reader = getattr(ctx.data, "source_coverage", None)
        if not ctx.regular_fetch or reader is None:
            return StateResult.ok("未执行周期查漏", self.name)
        try:
            start = history_start(date.fromisoformat(end)).isoformat()
            ctx.gap_facts = (end, reader(start=start, end=end))
        except Exception:
            ctx.logger.exception("[gap_check] coverage unavailable")
            return StateResult.ok("历史覆盖暂不可确认，继续抓取", self.name)
        return StateResult.ok("查漏完成", self.name)


class FetchState(BaseState):
    name = "fetch"
    prefix: tuple[str, ...] = ()
    label = "抓取最新数据"
    default_snooze = "days:1"        # 源暂时不可用，明天再看

    def start(self, ctx) -> None:
        ctx.logger.info("[fetch] 开始拉取全部启用源")

    def run(self, ctx) -> StateResult:
        end, facts = ctx.gap_facts or (_business_date(), {})
        request = {"run_id": ctx.run_id, "mode": "regular" if ctx.regular_fetch else "directed",
                   "start": end, "end": end}
        if ctx.store is not None:
            request = ctx.store.record_fetch(request, None)
        requests = {}
        known = {name for name, fact in facts.items() if not fact.unknown}
        for name, fact in facts.items():
            if fact.unknown or fact.partial:
                ctx.logger.info("[gap_check] %s: %s", name, fact.unknown or fact.partial)
            if fact.unknown or not fact.missing:
                continue
            first = min(lo for _, lo, _ in fact.missing)
            last = min(end, fact.expected_end or max(hi for _, _, hi in fact.missing))
            ctx.logger.info("[gap_check] %s: %s - %s, %s missing periods",
                            name, first, last, len(fact.missing))
            requests[name] = (first, last, {})
        options = ({"exclude_sources": tuple(known), "respect_schedule": True,
                    "source_requests": requests} if callable(getattr(ctx.data, "source_coverage", None)) else {})
        report = ctx.data.run_update(start=request["start"], end=end, **options)
        if ctx.store is not None:
            legacy = [row for row in report.details if row.get("source_id") not in known]
            complete = (bool(legacy) and all(row.get("window_complete") is True for row in legacy)
                        if known else report.window_complete)
            ctx.store.record_fetch(request, complete)
        return self._report(ctx, report)

    def _report(self, ctx, report) -> StateResult:
        warnings = [message for detail in report.details
                    if isinstance(detail.get("warnings"), list)
                    for message in detail["warnings"]]
        if report.success:
            if warnings:
                return StateResult.warn(f"{report.summary()}。跳过项：{'；'.join(warnings)}",
                                        self.name, key="fetch_skipped", blocking=False)
            return StateResult.ok(report.summary(), self.name)

        failed = [d for d in report.details if d.get("status") == "失败"]
        names = "；".join(f"{d['table']}: {str(d.get('msg', ''))[:60]}" for d in failed[:3])
        if warnings:
            names += f"。跳过项：{'；'.join(warnings)}"
        # 只关心**自动源覆盖**的表：手工/按需表由 validate 报，冻结表不计入。
        stale = [h["table"] for h in ctx.data.data_health()
                 if h["category"] == "auto" and h["level"] == "alarm"]

        # 区分"网络抖动"与"结构性故障"：
        # 全是 transient（连不上，已重试 2 次）→ warn，不阻塞；
        # 只要有一条 structural（字段变了、解析失败）→ 仍然 error，别让真故障被吞掉。
        if stale and not getattr(report, "all_transient", False):
            return StateResult.error(
                f"更新失败 {report.failed} 个源，且有 {len(stale)} 张关键表已过期："
                f"{'、'.join(stale[:3])}。失败源：{names}", self.name)

        if stale:
            return StateResult.warn(
                f"更新失败 {report.failed} 个源（均为临时网络问题，已自动重试 2 次），"
                f"其中 {len(stale)} 张已过期：{'、'.join(stale[:3])}。失败源：{names}",
                self.name, key="fetch_transient", blocking=False)

        # 个别源暂时不可用（限流、抖动），但数据仍在保鲜期内 → 可跳过
        return StateResult.warn(
            f"{report.failed} 个源暂时不可用（数据仍在保鲜期内）：{names}",
            self.name, key="fetch_unavailable", blocking=False)

    def end(self, ctx) -> None:
        ctx.logger.info("[fetch] 结束")


class ValidateState(BaseState):
    """数据检查：手工表逾期 + 日期缺口。

    原先 manual_check / validate 是两个状态，但两者产出同一种 WARNING、
    用户动作也一样（补数据 / 忽略），却要确认两次——合并成一个。
    消息 key 仍是表名，静音粒度不变。
    """

    name = "validate"
    prefix = ("fetch",)
    label = "数据检查（手工表 + 缺口）"
    # 逾期多半是"新一期还没发布"——按数据期静音，出新的自然恢复
    default_snooze = "period_change"

    def start(self, ctx) -> None:
        ctx.logger.info("[validate] 检查手工表与日期缺口")

    def run(self, ctx) -> StateResult:
        r = StateResult()
        health = ctx.data.data_health()

        # ① 数据健康（期望覆盖 / 宽限 / 空表），**正常运行也发**
        #    以前只在 fetch 失败时才看新鲜度；抓取成功但某表没到位（源返回空、
        #    部分表没写入）就没人报。这里按表发一条 WARNING，key=表名、period=实际覆盖日，
        #    静音粒度与手工表一致。
        #    frozen/static/eav 永远不报（数据层已给 level=ok）。
        claimed: set[str] = set()          # 已经被缺口告警点名的表，别重复报

        # ② 日期缺口
        try:
            issues = ctx.data.check()
        except Exception as e:  # noqa: BLE001
            r.messages.append(Message(
                MessageLevel.ERROR,
                f"完整性检查无法执行：{type(e).__name__}: {e}", self.name))
            return r

        structural, recent = [], []
        by_table = {h["table"]: h for h in health}
        if issues is not None and len(issues):
            for _, row in issues.iterrows():
                text = str(row.get("issues", ""))
                name = str(row.get("name", ""))
                if "读取失败" in text or "空表" in text or "日历失败" in text:
                    structural.append(f"{name}：{text}")
                    claimed.add(name)
                elif isinstance(row.get("actionable_missing"), list):
                    dates = row["actionable_missing"]
                    if not dates:
                        continue
                    claimed.add(name)
                    item = by_table.get(name, {})
                    more = " …" if len(dates) > 5 else ""
                    note = f"{name}：近期缺 {len(dates)} 期（{', '.join(dates[:5])}{more}）"
                    if item.get("category") == "manual" and item.get("text"):
                        note += f"；{item['text']}"
                    r.messages.append(Message(MessageLevel.WARNING, note, self.name,
                                              key=f"gap:{name}", period=dates[-1]))
                elif "近期" in text:
                    recent.append(f"{name}：{text}")
                    claimed.add(name)

        if structural:
            r.messages.clear()
            r.messages.append(Message(
                MessageLevel.ERROR, "数据不可用：" + "；".join(structural[:3]),
                self.name, key="structural"))
            return r

        for h in health:
            if h["level"] != "alarm":
                continue
            if h["category"] in ("frozen", "static", "eav"):
                continue
            if h["table"] in claimed:
                continue                      # 缺口告警已经说过这张表
            r.messages.append(Message(
                MessageLevel.WARNING, h["text"], self.name,
                key=h["table"], period=h["actual"]))

        if recent:
            r.messages.append(Message(
                MessageLevel.WARNING,
                f"近期缺口 {len(recent)} 张表：" + "；".join(recent[:3]),
                self.name, key="recent_gaps"))

        if not r.messages:
            if issues is None or not len(issues):
                return StateResult.ok("数据健康与日期缺口均正常", self.name)
            return StateResult.ok(
                f"无近期缺口；{len(issues)} 张表有历史缺口（已登记，仅提示）", self.name)
        return r

    def end(self, ctx) -> None:
        ctx.logger.info("[validate] 结束")
