"""状态调度器。

职责边界：
- Manager 决定**谁可以跑**、调用 start/run/end、把消息转交消息层、把用户的确认
  反馈给对应状态
- Manager **不解释**消息内容；只按 level + action 决定"继续 / 停 / 重跑"
- 持久化全部走 `service.ops.store.OpsStore`（单事务落盘）

崩溃语义：进程在 running 时崩掉 → 重启后该状态变 **blocked** 并生成一条
`UNEXPECTED_INTERRUPT`（ERROR），**不自动重跑**——因为 run() 可能有副作用
（生成卡片、发通知），重跑等于重复执行。必须由用户 RETRY。

性能：`run()` 开头取一次状态快照，之后在内存里更新，不再每个状态都查库。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any
from pathlib import Path

from service.ops.context import Context, ServiceBag
from service.ops.states.base_state import BaseState
from service.ops.messages import (ALLOWED_ACTIONS, PASSABLE_VALUES, AckAction, Message,
                                  MessageLevel, StateResult, StateStatus)
from service.ops.store import OPS_DB_PATH, OpsStore, matches_snooze


class Manager:
    def __init__(self, states: list[BaseState], services=None,
                 db_path: Path | None = None):
        self.states = {s.name: s for s in states}
        self.order = [s.name for s in states]
        # 自己建的 bag 就自己负责关（面板服务持有 sqlite 连接）
        self._owns_services = services is None
        if services is None:
            # 统一装配：模块端口 + 面板服务（与 Web 走同一个函数）
            from service.assembly import build_services

            services = build_services()
        self.services = services
        self.store = OpsStore(db_path)
        self.log = logging.getLogger("service.ops")
        self.run_id: str = ""
        self._snap: dict[str, dict] = {}
        
        self._gap_facts = None
        self._refresh()      # 构造只读快照，不写库

    # ---------------- 快照
    def _refresh(self) -> dict[str, dict]:
        self._snap = self.store.load_all()
        return self._snap

    def _set(self, name: str, status: str, msg_id: str | None = None) -> None:
        row = self._snap.setdefault(name, {"state": name, "attempts": 0})
        row["status"] = status
        row["blocking_msg_id"] = msg_id

    # ---------------- 恢复
    def recover(self) -> None:
        """running → blocked + UNEXPECTED_INTERRUPT，不自动重跑。

        **只在启动和每次 run 开始时调用**——页面加载不该触发写库，
        否则后台任务在写时，打开 /ops 就会撞锁。
        """
        for name, row in self.store.load_all().items():
            if row["status"] != StateStatus.RUNNING.value:
                continue
            st = self.states.get(name)
            if st is not None and st.replayable:
                self.store.set_status(name, StateStatus.PENDING.value)
                continue
            msg = Message(
                MessageLevel.ERROR,
                "上次运行在该状态执行中被中断（进程崩溃或被杀）。"
                "因为该状态可能有副作用，不会自动重跑——请检查后选择 RETRY。",
                state=name,
            )
            self.store.save_result(
                name, StateStatus.BLOCKED.value,
                messages=[msg.to_dict()],
                blocking_msg_id=msg.id,
                touch=False,
            )
            self.log.warning("状态 %s 上次中断，已置为 blocked（消息 %s）", name, msg.id)
        self._refresh()

    # ---------------- 查询
    def status(self) -> dict:
        snap = self._snap or self._refresh()
        out = {}
        for name in self.order:
            row = snap.get(name, {})
            out[name] = {
                "state": row.get("status", StateStatus.PENDING.value),
                "label": self.states[name].label,
                "last_run_at": row.get("last_run_at"),
                "attempts": row.get("attempts", 0),
                "last_attempts": row.get("last_attempts", 0),
                "blocking_msg_id": row.get("blocking_msg_id"),
            }
        return out

    def _passable(self, name: str) -> bool:
        row = self._snap.get(name)
        return bool(row) and row.get("status") in PASSABLE_VALUES

    def ready(self, name: str) -> bool:
        return all(self._passable(p) for p in self.states[name].prefix)

    # ---------------- 执行
    def purge_orphan_messages(self) -> int:
        """把"已经不在 STATES 里"的状态遗留的未确认消息作废。

        状态被删掉（例如 manual_check 并进 validate）后，它的旧消息
        永远不会再被 save_result 覆盖，会一直挂在待办里。
        """
        known = set(self.states)
        gone = [m for m in self.store.messages(unacked_only=True)
                if m["state"] not in known]
        for m in gone:
            self.store.ack_message(m["id"], by="system", action="superseded")
        return len(gone)

    def run(self, only: list[str] | None = None, *, resume_after: str | None = None) -> dict:
        self._gap_facts = None
        self.recover()
        self.purge_orphan_messages()       # 上次崩溃遗留的 running 先折算成 blocked
        self.run_id = f"r-{uuid.uuid4().hex[:10]}"
        self.store.log_run_start(self.run_id)
        self._refresh()
        results: dict[str, Any] = {"run_id": self.run_id}

        # 确认后的续跑从该状态开始，不重跑更早的（可能 snoozed 的）前置状态。
        resume_index = self.order.index(resume_after) if resume_after in self.order else 0
        for index, name in enumerate(self.order):
            if only and name not in only:
                continue
            if index < resume_index:
                results[name] = {"status": "already_done"}
                continue
            st = self.states[name]

            if not self.ready(name):
                results[name] = {"status": "waiting_prefix"}
                continue

            row = self._snap.get(name, {})
            cur = row.get("status", StateStatus.PENDING.value)
            if cur == StateStatus.SNOOZED.value and name == resume_after:
                # 网页确认后的这一次续跑不再执行刚跳过的状态；独立的下一轮照常检查。
                results[name] = {"status": "skipped"}
                continue
            if cur == StateStatus.DONE.value and not st.replayable:
                results[name] = {"status": "already_done"}
                continue
            if cur in (StateStatus.BLOCKED.value, StateStatus.WAITING_ACK.value):
                results[name] = {"status": cur, "msg_id": row.get("blocking_msg_id")}
                break


            results[name] = self._execute(st, regular_fetch=not only)
            if results[name]["status"] in ("blocked", "waiting_ack"):
                break

        ok = all(v.get("status") in ("done", "already_done", "skipped", "snoozed",
                                     "waiting_prefix")
                 for v in results.values() if isinstance(v, dict))
        blocked = any(v.get("status") in ("blocked", "waiting_ack")
                      for v in results.values() if isinstance(v, dict))
        status = "blocked" if blocked else ("ok" if ok else "partial")
        self.store.log_run_end(self.run_id, status,
                               ",".join(f"{k}={v.get('status')}"
                                        for k, v in results.items() if isinstance(v, dict)))
        return results

    def _execute(self, st: BaseState, *, regular_fetch: bool = True) -> dict:
        name = st.name
        # attempts 记的是"没跑顺的次数"：DONE/SNOOZED 不累加，避免每天正常跑也涨
        prev_attempts = int(self._snap.get(name, {}).get("attempts") or 0)
        # 只有"开始执行"才更新 last_run_at
        self.store.set_status(name, StateStatus.RUNNING.value,
                              attempts=prev_attempts, touch=True)
        self._set(name, StateStatus.RUNNING.value)

        ctx = Context(services=self.services, logger=self.log, state_name=name,
                      store=self.store, run_id=self.run_id, regular_fetch=regular_fetch, gap_facts=self._gap_facts)
        try:
            st.start(ctx)
            result = st.run(ctx)
            self._gap_facts = ctx.gap_facts
        except Exception as e:  # noqa: BLE001
            self.log.exception("状态 %s 抛异常", name)
            result = StateResult.error(f"{type(e).__name__}: {e}", name)
        finally:
            try:
                st.end(ctx)
            except Exception:  # noqa: BLE001
                self.log.exception("状态 %s 的 end() 出错", name)

        for m in result.messages:
            m.state = name
            m.run_id = self.run_id

        # 已静音的告警和普通通知与本轮结果一起落盘，不留在待办中。
        snoozed_ids = {m.id for m in result.messages
                       if m.level == MessageLevel.WARNING and self._snoozed(name, m.to_dict())}
        now = datetime.now().isoformat(timespec="seconds")

        def serialized() -> list[dict]:
            rows = []
            for msg in result.messages:
                row = msg.to_dict()
                if msg.id in snoozed_ids or msg.level == MessageLevel.INFO:
                    row.update(acked_at=now, ack_by="system",
                               ack_action="snoozed" if msg.id in snoozed_ids else "info")
                rows.append(row)
            return rows

        level = result.level
        if level == MessageLevel.ERROR:
            err = result.error_message
            self.store.save_result(
                name, StateStatus.BLOCKED.value,
                messages=serialized(),
                blocking_msg_id=err.id if err else None, touch=False,
                attempts=prev_attempts + 1)
            self._set(name, StateStatus.BLOCKED.value, err.id if err else None)
            return {"status": "blocked", "msg_id": err.id if err else None,
                    "text": err.text if err else ""}

        if level == MessageLevel.WARNING:
            # **逐条**判静音：静音一张表不该把整个状态也静音
            warnings = [m for m in result.messages if m.level == MessageLevel.WARNING]
            live = [m for m in warnings if m.id not in snoozed_ids]
            if not live:
                note = Message(
                    MessageLevel.INFO,
                    f"{len(warnings)} 条告警在静音期内，不打断",
                    state=name, key="snoozed")
                note.run_id = self.run_id
                result.messages.append(note)
                self.store.save_result(
                    name, StateStatus.SNOOZED.value,
                    messages=serialized(),
                    blocking_msg_id=None, touch=False)
                self._set(name, StateStatus.SNOOZED.value, None)
                return {"status": "snoozed", "snoozed": True,
                        "messages": [m.text for m in result.messages]}
            warn = next((m for m in live if m.blocking), live[0])
            if not warn.blocking:
                # 数据源抖动但数据仍在保鲜期内：记下来，但别挡住后面的状态
                self.store.save_result(
                    name, StateStatus.WARNED.value,
                    messages=serialized(),
                    blocking_msg_id=None, touch=False,
                    attempts=prev_attempts + 1)
                self._set(name, StateStatus.WARNED.value, None)
                return {"status": "warned", "text": warn.text}
            self.store.save_result(
                name, StateStatus.WAITING_ACK.value,
                messages=serialized(),
                blocking_msg_id=warn.id if warn else None, touch=False,
                attempts=prev_attempts + 1)
            self._set(name, StateStatus.WAITING_ACK.value, warn.id if warn else None)
            return {"status": "waiting_ack", "msg_id": warn.id if warn else None,
                    "text": warn.text if warn else ""}

        self.store.save_result(
            name, StateStatus.DONE.value,
            messages=serialized(),
            blocking_msg_id=None, touch=False)
        self._set(name, StateStatus.DONE.value, None)
        return {"status": "done", "messages": [m.text for m in result.messages]}

    # ---------------- 静音
    def _snoozed(self, state: str, msg: dict) -> bool:
        now = datetime.now().isoformat(timespec="seconds")
        key = msg.get("key") or state
        for row in self.store.snoozes(state):
            if row["key"] != key:
                continue
            if matches_snooze(row, msg, now):
                return True
            self.store.clear_snooze(state, key)
        return False

    def pending_messages(self) -> list[dict]:
        """读待办时也隐藏旧版本遗留的、已经静音的告警。"""
        now = datetime.now().isoformat(timespec="seconds")
        mutes = {(row["state"], row["key"]): row for row in self.store.snoozes()}
        return [m for m in self.store.messages(unacked_only=True)
                if m["state"] in self.states and (m["level"] != "warning" or not matches_snooze(
                    mutes.get((m["state"], m["key"] or m["state"]), {}), m, now))]

    # ---------------- 确认
    def ack(self, msg_id: str, action: str = "retry", by: str = "user",
            remind_at: str | None = None, *, all_in_state: bool = False) -> dict:
        """逐条确认；仅 warning 的 skip 可以应用到本状态当前整批。"""
        try:
            act = AckAction(action)
        except ValueError:
            return {"ok": False, "reason": f"未知操作：{action}"}

        msg = next((m for m in self.store.messages(unacked_only=True) if m["id"] == msg_id), None)
        if not msg:
            return {"ok": False, "reason": "消息不存在或已处理"}
        level = msg["level"]
        state = msg.get("state") or ""
        allowed = ALLOWED_ACTIONS.get(level, set())
        if act not in allowed:
            return {"ok": False, "reason": f"{level.upper()} 不允许 {act.value}",
                    "allowed": sorted(a.value for a in allowed)}
        if all_in_state and (level != "warning" or act != AckAction.SKIP):
            return {"ok": False, "reason": "只有警告可整组跳过"}

        if level == "warning" and act in (AckAction.SKIP, AckAction.ACK_ONLY):
            mode = self._parse_snooze(remind_at, state) if act == AckAction.SKIP else "once"
            until = None
            if mode.startswith("days:"):
                until = (datetime.now() + timedelta(days=int(mode.split(":")[1]))).isoformat(timespec="seconds")
            result = self.store.resolve_warnings(msg_id, by=by, action=act.value, mode=mode,
                                                 all_in_state=all_in_state, until=until)
            if not result["ok"]:
                return result
            self._set(state, result["status"], result["msg_id"])
            return {**result, "result": "skip" if mode == "once" else "snooze",
                    "snooze": mode, "level": level, "action": act.value}

        current = self.store.state(state)
        if act == AckAction.RETRY and (not current or current["status"] not in (
                StateStatus.BLOCKED.value, StateStatus.WAITING_ACK.value, StateStatus.WARNED.value)):
            return {"ok": False, "reason": "该状态已变化，请刷新后再处理"}
        self.store.ack_message(msg_id, by=by, action=act.value)
        if act == AckAction.RETRY:
            self.store.set_status(state, StateStatus.PENDING.value, blocking_msg_id=None)
            self._set(state, StateStatus.PENDING.value, None)
            return {"ok": True, "state": state, "level": level, "action": act.value, "result": "rerun"}
        return {"ok": True, "state": state, "level": level, "action": act.value, "result": "ack_only"}

    def _parse_snooze(self, remind_at: str | None, state: str) -> str:
        """归一化静音参数：once / days:N / period_change。

        没传就用该状态自己声明的默认值。
        """
        if not remind_at:
            return self.states[state].default_snooze if state in self.states else "once"
        v = str(remind_at).strip().lower()
        if v in ("once", "period_change"):
            return v
        if v.startswith("days:") and v[5:].isdecimal() and 1 <= int(v[5:]) <= 365:
            return v
        return "once"

    # ---------------- 整轮重跑
    def reset_all(self, force: bool = False) -> dict:
        """把所有"已结束"的状态打回 pending，准备整轮重跑。

        - 只重置 done / snoozed / pending；**不碰 blocked / waiting_ack**
          （那说明还有未确认的消息，重跑会绕过确认流程）
        - attempts 清零，原值记进 last_attempts
        - 不清静音：静音是用户偏好，重跑不该解除
        """
        self._refresh()
        stuck = [n for n in self.order
                 if self._snap.get(n, {}).get("status")
                 in (StateStatus.BLOCKED.value, StateStatus.WAITING_ACK.value)]
        if stuck and not force:
            return {"ok": False,
                    "reason": "还有未确认的消息，先去处理：" + "、".join(stuck)}

        reset = []
        for n in self.order:
            row = self._snap.get(n, {})
            st = row.get("status", StateStatus.PENDING.value)
            if st in (StateStatus.BLOCKED.value, StateStatus.WAITING_ACK.value):
                continue
            self.store.set_status(n, StateStatus.PENDING.value,
                                  blocking_msg_id=None, attempts=0,
                                  last_attempts=int(row.get("attempts") or 0))
            reset.append(n)
        self._refresh()      # 内存快照必须跟库对齐（attempts/last_attempts 都变了）
        return {"ok": True, "reset": reset}

    def all_settled(self) -> bool:
        """所有状态都 done / snoozed —— 界面此时显示"重跑"。"""
        self._refresh()
        return all((n not in self._snap and self.states[n].replayable)
                   or self._snap.get(n, {}).get("status")
                      in (StateStatus.DONE.value, StateStatus.SNOOZED.value)
                   for n in self.order)

    def has_interrupted_write(self) -> bool:
        self._refresh()
        return any(row["state"] == "running" and not self.states[name].replayable
                   for name, row in self.status().items())

    def has_unacked(self) -> bool:
        self._refresh()
        return any(self._snap.get(n, {}).get("status")
                   in (StateStatus.BLOCKED.value, StateStatus.WAITING_ACK.value)
                   for n in self.order)

    # ---------------- 单个状态重跑
    def reset(self, name: str) -> dict:
        """把某个状态强制打回 pending（与 ack 是两件事）。

        ack 是"回应一条消息"，reset 是"我要重跑这个状态"。
        """
        if name not in self.states:
            return {"ok": False, "reason": f"未知状态：{name}"}
        self.store.set_status(name, StateStatus.PENDING.value, blocking_msg_id=None)
        self._set(name, StateStatus.PENDING.value, None)
        return {"ok": True, "state": name, "status": "pending"}

    def close(self) -> None:
        """释放自己创建的服务（`panels` 的观察连接）。

        外部传入的 bag 不归这里管——Web 那份由应用退出时关闭。
        """
        if not self._owns_services:
            return
        panels = self.services.get("panels")
        if panels is not None and hasattr(panels, "close"):
            panels.close()


def run_cli() -> int:
    import argparse

    from service.assembly import build_services
    from service.ops.states import STATES

    ap = argparse.ArgumentParser(prog="python -m service.ops.manager")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--ack", help="消息 id")
    ap.add_argument("--action", default="retry", choices=["retry", "skip", "ack"])
    ap.add_argument("--reset", help="把某状态强制打回 pending")
    ap.add_argument("--only")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    services = build_services()          # CLI 自己建，退出时自己关（Manager 不拥有外部 bag）
    mgr = Manager(STATES, services, OPS_DB_PATH)
    try:
        if a.status:
            print(json.dumps(mgr.status(), ensure_ascii=False, indent=2))
            return 0
        if a.ack:
            print(json.dumps(mgr.ack(a.ack, a.action), ensure_ascii=False))
            return 0
        if a.reset:
            print(json.dumps(mgr.reset(a.reset), ensure_ascii=False))
            return 0
        res = mgr.run(only=[x.strip() for x in a.only.split(",")] if a.only else None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        mgr.close()                      # 不拥有 → no-op，保留以覆盖将来改为自建的情形
        panels = services.get("panels")
        if panels is not None:
            panels.close()


if __name__ == "__main__":
    raise SystemExit(run_cli())
