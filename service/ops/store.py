"""状态机的 SQLite 持久化。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

OPS_DB_PATH = Path(os.environ.get("SERVICE_OPS_DB") or Path(__file__).resolve().parents[1] / "ops.sqlite")
_INITIALIZED_SQL = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ops_state'"
_OPS_TABLES = ("ops_state", "ops_messages", "ops_run_log", "ops_snooze")
_OPS_DDL = """
CREATE TABLE IF NOT EXISTS ops_state (
    state           TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    last_run_at     TEXT,
    attempts        INTEGER DEFAULT 0,
    last_attempts   INTEGER DEFAULT 0,   -- 上一轮的尝试次数（重跑会清零 attempts）
    blocking_msg_id TEXT,
    payload         TEXT
);

CREATE TABLE IF NOT EXISTS ops_messages (
    id          TEXT PRIMARY KEY,
    run_id      TEXT,
    state       TEXT,
    level       TEXT NOT NULL,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    acked_at    TEXT,
    ack_by      TEXT,
    ack_action  TEXT,
    key         TEXT,      -- 静音标识（如 cb_holdings）
    period      TEXT       -- 该警告对应的数据期（如 2026-06-30）
);

-- 每次运行一条：看门狗用它判断"状态机还在不在跑"
CREATE TABLE IF NOT EXISTS ops_run_log (
    run_id      TEXT PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT,
    summary     TEXT
);

-- 消息静音：按 (state, key) 记，不依附于某条消息
CREATE TABLE IF NOT EXISTS ops_snooze (
    state       TEXT NOT NULL,
    key         TEXT NOT NULL,
    mode        TEXT NOT NULL,   -- days / period
    remind_at   TEXT,            -- days 模式：到点恢复
    period      TEXT,            -- period 模式：数据期变了才恢复
    created_at  TEXT NOT NULL,
    PRIMARY KEY (state, key)
);

"""


def connection(path: Path):
    con = sqlite3.connect(path.as_uri() + "?mode=rwc", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return closing(con)


@contextmanager
def transaction(path: Path):
    with connection(path) as con, con:
        con.execute("BEGIN")
        yield con


def matches_snooze(row: dict, msg: dict, now: str) -> bool:
    """判断单条告警是否静音；读取展示时不清除或修改记录。"""
    if row.get("key") != (msg.get("key") or msg.get("state")):
        return False
    if row.get("mode") == "days":
        return bool(row["remind_at"] and row["remind_at"] > now)
    return row.get("mode") == "period" and (row.get("period") or "") == (msg.get("period") or "")


class OpsStore:
    def __init__(self, db_path: Path | None = None, *, legacy_path: Path | None = None):
        self.db_path = Path(db_path or OPS_DB_PATH).resolve()
        if legacy_path is None and self.db_path == OPS_DB_PATH.resolve():
            if os.environ.get("DATAHUB_TEST") != "1":
                from datahub import DB_PATH

                legacy_path = DB_PATH
        if legacy_path is not None and self.db_path == legacy_path.resolve():
            raise ValueError("运维库与旧数据源必须是不同文件")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with connection(self.db_path) as con:
            if con.execute(_INITIALIZED_SQL).fetchone():
                return
            if con.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                con.execute("PRAGMA journal_mode=WAL")
            has_legacy = legacy_path is not None and legacy_path.is_file()
            if legacy_path is not None and has_legacy:
                con.execute("ATTACH DATABASE ? AS legacy", (legacy_path.resolve().as_uri() + "?mode=ro",))
            with con:
                con.execute("BEGIN IMMEDIATE")
                initialized = con.execute(_INITIALIZED_SQL).fetchone()
                for statement in _OPS_DDL.split(";"):
                    if statement.strip():
                        con.execute(statement)
                if not initialized and has_legacy:
                    self._copy_legacy(con)

    @staticmethod
    def _copy_legacy(con: sqlite3.Connection) -> None:
        for table in _OPS_TABLES:
            exists = con.execute(
                "SELECT 1 FROM legacy.sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists:
                columns = ", ".join(row["name"] for row in con.execute(f"PRAGMA main.table_info({table})"))
                con.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM legacy.{table}")

    # ---------------- 读
    def load_all(self) -> dict[str, dict]:
        with connection(self.db_path) as con:
            rows = con.execute("SELECT * FROM ops_state").fetchall()
        return {r["state"]: dict(r) for r in rows}

    def state(self, name: str) -> dict | None:
        with connection(self.db_path) as con:
            row = con.execute("SELECT * FROM ops_state WHERE state=?", (name,)).fetchone()
        return dict(row) if row else None

    def messages(self, state: str | None = None, run_id: str | None = None,
                 unacked_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM ops_messages"
        cond, args = [], []
        if state:
            cond.append("state=?")
            args.append(state)
        if run_id:
            cond.append("run_id=?")
            args.append(run_id)
        if unacked_only:
            cond.append("acked_at IS NULL")
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY created_at"
        with connection(self.db_path) as con:
            return [dict(r) for r in con.execute(sql, args).fetchall()]

    def fetch_progress(self) -> dict:
        row = self.state("fetch")
        return json.loads(row["payload"] or "{}") if row else {}

    def record_fetch(self, request: dict, completed: bool | None) -> dict:
        """Persist the requested window independently of the operational status."""
        with connection(self.db_path) as con, con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT payload FROM ops_state WHERE state='fetch'").fetchone()
            progress = json.loads(row[0] or "{}") if row else {}
            if completed is None and request["mode"] == "regular":
                boundary = progress.get("confirmed_end") or request["end"]
                request = {**request, "start": min(boundary, request["end"])}
            if completed is None or progress.get("request", {}).get("run_id") == request["run_id"]:
                progress["request"] = {**request, "completed": completed}
            if request["mode"] == "regular" and completed:
                progress["confirmed_end"] = max(progress.get("confirmed_end", request["end"]), request["end"])
            con.execute("""INSERT INTO ops_state(state,status,payload) VALUES ('fetch','pending',?)
                        ON CONFLICT(state) DO UPDATE SET payload=excluded.payload""",
                        (json.dumps(progress, ensure_ascii=False),))
        return request

    # ---------------- 写：状态 + 消息，一个事务
    def save_result(self, state: str, status: str, *,
                    messages: Iterable[dict] = (),
                    attempts: int | None = None,
                    blocking_msg_id: str | None = None,
                    payload: dict | None = None,
                    touch: bool = True) -> None:
        """**单事务**写入：状态行 + 该次产生的所有消息。

        旧实现是 add_messages 和 upsert_state 两次 commit，中间崩溃会留下
        "消息有了、状态没更新"的孤儿数据。
        """
        now = datetime.now().isoformat(timespec="seconds")
        with transaction(self.db_path) as con:
            con.execute(
                "INSERT INTO ops_state(state, status, last_run_at, attempts,"
                " blocking_msg_id, payload) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(state) DO UPDATE SET"
                "   status=excluded.status,"
                "   last_run_at=CASE WHEN ? THEN excluded.last_run_at"
                "                     ELSE ops_state.last_run_at END,"
                "   attempts=COALESCE(?, ops_state.attempts),"
                "   blocking_msg_id=excluded.blocking_msg_id,"
                "   payload=COALESCE(excluded.payload, ops_state.payload)",
                (state, status, now, attempts or 0, blocking_msg_id,
                 json.dumps(payload, ensure_ascii=False) if payload else None,
                 1 if touch else 0, attempts),
            )
            rows = []
            for m in messages:
                rows.append((
                    m["id"], m.get("run_id"), m.get("state", state), m["level"],
                    m["text"], m.get("created_at") or now,
                    m.get("acked_at"), m.get("ack_by"), m.get("ack_action"),
                    m.get("key"), m.get("period"),
                ))
            if rows:
                # 一次执行产出的就是"当前真值"：该状态所有**不在本批**的未确认消息
                # 一律作废。否则重跑成功后，上一轮的错误/告警还挂在待办里。
                ids = [r[0] for r in rows]
                marks = ",".join("?" for _ in ids)
                con.execute(
                    "UPDATE ops_messages SET acked_at=?, ack_by='superseded',"
                    " ack_action='superseded'"
                    f" WHERE state=? AND acked_at IS NULL AND id NOT IN ({marks})",
                    (now, state, *ids))
                con.executemany(
                    "INSERT OR REPLACE INTO ops_messages"
                    "(id, run_id, state, level, text, created_at, acked_at,"
                    " ack_by, ack_action, key, period) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    rows)

    def set_status(self, state: str, status: str, *,
                   blocking_msg_id: str | None = None,
                   attempts: int | None = None,
                   last_attempts: int | None = None,
                   touch: bool = False) -> None:
        """只改状态行（用于恢复、确认后的状态迁移）。"""
        now = datetime.now().isoformat(timespec="seconds")
        with transaction(self.db_path) as con:
            con.execute(
                "INSERT INTO ops_state(state, status, last_run_at, attempts,"
                " last_attempts, blocking_msg_id) VALUES (?,?,?,COALESCE(?,0),"
                " COALESCE(?,0),?)"
                " ON CONFLICT(state) DO UPDATE SET"
                "   status=excluded.status,"
                "   last_run_at=CASE WHEN ? THEN excluded.last_run_at"
                "                     ELSE ops_state.last_run_at END,"
                "   attempts=COALESCE(?, ops_state.attempts),"
                "   last_attempts=COALESCE(?, ops_state.last_attempts),"
                "   blocking_msg_id=excluded.blocking_msg_id",
                (state, status, now, attempts, last_attempts, blocking_msg_id,
                 1 if touch else 0, attempts, last_attempts),
            )

    def ack_message(self, msg_id: str, *, by: str = "user",
                    action: str | None = None) -> dict | None:
        now = datetime.now().isoformat(timespec="seconds")
        with transaction(self.db_path) as con:
            row = con.execute("SELECT * FROM ops_messages WHERE id=?", (msg_id,)).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE ops_messages SET acked_at=?, ack_by=?, ack_action=? WHERE id=?",
                (now, by, action, msg_id))
            out = dict(row)
            out.update({"acked_at": now, "ack_by": by, "ack_action": action})
            return out


    def resolve_warnings(self, msg_id: str, *, by: str, all_in_state: bool,
                         mode: str, action: str, until: str | None = None) -> dict:
        """一次事务确认本轮告警、写每条静音并选定下一条阻塞消息。"""
        now = datetime.now().isoformat(timespec="seconds")
        with connection(self.db_path) as con, con:
            con.execute("BEGIN IMMEDIATE")
            anchor = con.execute(
                "SELECT * FROM ops_messages WHERE id=? AND level='warning' AND acked_at IS NULL",
                (msg_id,)).fetchone()
            if anchor is None:
                return {"ok": False, "reason": "该警告已处理或已被新一轮替换"}
            state, run_id = anchor["state"], anchor["run_id"]
            current = con.execute("SELECT status,blocking_msg_id FROM ops_state WHERE state=?",
                                  (state,)).fetchone()
            if current is None or current["status"] not in ("waiting_ack", "warned"):
                return {"ok": False, "reason": "该状态已变化，请刷新后再处理"}
            if current["blocking_msg_id"]:
                blocker = con.execute("SELECT run_id FROM ops_messages WHERE id=?",
                                      (current["blocking_msg_id"],)).fetchone()
                if blocker is None or blocker["run_id"] != run_id:
                    return {"ok": False, "reason": "该警告不属于当前等待确认的结果"}
            pending = [dict(row) for row in con.execute(
                "SELECT * FROM ops_messages WHERE state=? AND run_id IS ?"
                " AND level='warning' AND acked_at IS NULL ORDER BY created_at,rowid", (state, run_id))]
            snoozes = [dict(row) for row in con.execute(
                "SELECT * FROM ops_snooze WHERE state=?", (state,))]
            already_muted = {row["id"] for row in pending
                             if any(matches_snooze(mute, row, now) for mute in snoozes)}
            if msg_id in already_muted:
                return {"ok": False, "reason": "该警告已静音，请刷新后再处理"}
            chosen = [row for row in pending if row["id"] not in already_muted
                      and (all_in_state or row["id"] == msg_id)]
            excluded = already_muted | {row["id"] for row in chosen}
            con.executemany("UPDATE ops_messages SET acked_at=?,ack_by=?,ack_action=? WHERE id=?",
                            [(now, "system", "snoozed", mid) for mid in already_muted]
                            + [(now, by, action, row["id"]) for row in chosen])
            for row in chosen:
                if mode == "once":
                    continue
                # 没有期标签时不能永久静音；按天静音仍然可用。
                key, period = row["key"] or state, row["period"]
                mute_mode = "days" if until is not None else "period"
                if mute_mode == "period" and not period:
                    continue
                con.execute(
                    "INSERT OR REPLACE INTO ops_snooze"
                    "(state,key,mode,remind_at,period,created_at) VALUES (?,?,?,?,?,?)",
                    (state, key, mute_mode, until, period if mute_mode == "period" else None, now))
            remaining = [row["id"] for row in pending if row["id"] not in excluded]
            resume = current["status"] == "waiting_ack" and not remaining
            status = "snoozed" if resume else current["status"]
            next_id = None
            if status == "waiting_ack":
                blocker_id = current["blocking_msg_id"]
                next_id = blocker_id if blocker_id in remaining else remaining[0]
            con.execute("UPDATE ops_state SET status=?,blocking_msg_id=? WHERE state=?",
                        (status, next_id, state))
            return {"ok": True, "state": state, "status": status, "msg_id": next_id,
                    "resolved": len(chosen), "remaining": len(remaining), "resume": resume}

    # ---------------- 静音
    def snooze(self, state: str, key: str, mode: str, *,
               remind_at: str | None = None, period: str | None = None) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with transaction(self.db_path) as con:
            con.execute(
                "INSERT OR REPLACE INTO ops_snooze"
                "(state, key, mode, remind_at, period, created_at) VALUES (?,?,?,?,?,?)",
                (state, key, mode, remind_at, period, now))

    def snoozes(self, state: str | None = None) -> list[dict]:
        sql = "SELECT * FROM ops_snooze"
        args: list = []
        if state:
            sql += " WHERE state=?"
            args.append(state)
        sql += " ORDER BY created_at"
        with connection(self.db_path) as con:
            return [dict(r) for r in con.execute(sql, args).fetchall()]

    def clear_snooze(self, state: str, key: str) -> None:
        with transaction(self.db_path) as con:
            con.execute("DELETE FROM ops_snooze WHERE state=? AND key=?", (state, key))

    def stale_snoozes(self, days: int = 90) -> list[dict]:
        """静音超过 N 天的条目（运维页当待办展示，不弹告警）。"""
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        with connection(self.db_path) as con:
            rows = con.execute(
                "SELECT * FROM ops_snooze WHERE created_at < ? ORDER BY created_at",
                (cutoff,)).fetchall()
        return [dict(r) for r in rows]


    # ---------------- 运行日志（看门狗）
    def log_run_start(self, run_id: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with transaction(self.db_path) as con:
            con.execute(
                "INSERT OR REPLACE INTO ops_run_log(run_id, started_at, status)"
                " VALUES (?,?,?)", (run_id, now, "running"))

    def log_run_end(self, run_id: str, status: str, summary: str = "") -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with transaction(self.db_path) as con:
            con.execute(
                "UPDATE ops_run_log SET finished_at=?, status=?, summary=?"
                " WHERE run_id=?", (now, status, summary, run_id))

    def last_run(self) -> dict | None:
        with connection(self.db_path) as con:
            row = con.execute(
                "SELECT * FROM ops_run_log ORDER BY started_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None
