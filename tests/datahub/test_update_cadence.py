"""抓取节奏与多表源触发（第二批）。

钉住的规则：

1. **按源全部表判断**：任一张"应到而未到" → 调一次（`triggered_by` 记落后的表）；
   全部已覆盖 → **不调用**（源函数一次都不该被调）。
2. **比较观测期，不是原始日期**：`cn_money` 写月初标签（`2026-10-01` = 10 月），
   "应到"是期末（`2026-10-31`）——两者同属 10 月，不能判成未覆盖。
3. **`unchanged` 的边界**：源**明确确认**无新增才算（`declares_unchanged`）；
   否则"返回空、原因未确认"仍记 `跳过` 且**不推进 `sync_log`**，下次还会试。
4. **节流**：事件源按 `Source.min_interval_days` 判（89 天不够、90 天到）。
5. **`--force`** 只绕过到期判定，不绕过"选源"。
"""

from __future__ import annotations

import importlib
import sqlite3
import tempfile
import uuid
from pathlib import Path

import pandas as pd

from datahub.core.schema import DATA_DDL

U = importlib.import_module("datahub.fin.update")


def _fresh_db() -> Path:
    db = Path(tempfile.gettempdir()) / f"dh_cad_{uuid.uuid4().hex[:8]}.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(DATA_DDL)
    con.commit()
    con.close()
    return db


def _seed(db: Path, rows: list[tuple[str, str, str, int, str]]) -> None:
    """(name, freq, end_date, lag_days, note) → metadata + 空表。"""
    con = sqlite3.connect(str(db))
    U.ensure_tables(con, ["company"])
    for name, freq, end, lag, _ in rows:
        con.execute(f'CREATE TABLE IF NOT EXISTS "{name}" (date TEXT PRIMARY KEY, value REAL)')
        con.execute("INSERT OR REPLACE INTO metadata(name, kind, freq, market, start_date, "
                    "end_date, n_rows, lag_days) VALUES (?,?,?,?,?,?,?,?)",
                    (name, "single", freq, "CN", end, end, 1, lag))
    con.commit()
    con.close()


def _run(db: Path, sources: list, *, only: list[str], today: str, force: bool = False):
    import datahub.core.conn as conn_mod

    orig_connect, orig_sources = conn_mod.connect, U.SOURCES
    try:
        conn_mod.connect = lambda *a, **k: orig_connect(db)      # type: ignore[assignment]
        U.SOURCES = sources
        return U.run(only=only, today=today, force=force)
    finally:
        conn_mod.connect = orig_connect                          # type: ignore[assignment]
        U.SOURCES = orig_sources


def test_multi_table_source_triggered_by_only_the_stale_table():
    """首表已覆盖、后表落后 → 调一次，`triggered_by` 只记落后的那张。"""
    db = _fresh_db()
    calls: list[str] = []

    def src(**_):
        calls.append("ran")
        return pd.DataFrame({"m1_yoy": pd.Series([1.0], index=pd.DatetimeIndex(["2026-10-31"])),
                             "m1_level": pd.Series([2.0], index=pd.DatetimeIndex(["2026-10-31"]))})

    # m1_yoy 已是 10 月（覆盖），m1_level 只到 9 月（落后）
    _seed(db, [("m1_yoy", "M", "2026-10-31", 0, ""), ("m1_level", "M", "2026-09-30", 0, "")])
    try:
        df = _run(db, [U.Source("m1_yoy|m1_level", src, {}, shape="auto")],
                  only=["m1_yoy"], today="2026-11-20")
    finally:
        db.unlink(missing_ok=True)
    row = df.iloc[0]
    assert len(calls) == 1, calls
    assert row["triggered_by"] == ["m1_level"], row["triggered_by"]
    assert row["status"] == "ok"


def test_multi_table_source_not_called_when_all_covered():
    """全部已覆盖 → 源函数**一次都不该被调**。"""
    db = _fresh_db()
    calls: list[str] = []

    def src(**_):
        calls.append("ran")
        return pd.DataFrame()

    _seed(db, [("m1_yoy", "M", "2026-10-31", 0, ""), ("m1_level", "M", "2026-10-31", 0, "")])
    try:
        df = _run(db, [U.Source("m1_yoy|m1_level", src, {}, shape="auto")],
                  only=["m1_yoy"], today="2026-11-20")
    finally:
        db.unlink(missing_ok=True)
    assert calls == [], calls
    assert df.iloc[0]["status"] == "跳过"
    assert "已覆盖" in df.iloc[0]["msg"]


def test_month_start_and_month_end_labels_are_the_same_period():
    """月初标签（`2026-10-01`）与月末（`2026-10-31`）同属 10 月 → 都算覆盖。"""
    for label in ("2026-10-01", "2026-10-31"):
        db = _fresh_db()
        calls: list[str] = []

        def src(**_):
            calls.append("ran")
            return pd.DataFrame()

        _seed(db, [("m1_yoy", "M", label, 0, "")])
        try:
            _run(db, [U.Source("m1_yoy", src, {}, shape="auto")],
                 only=["m1_yoy"], today="2026-11-20")
        finally:
            db.unlink(missing_ok=True)
        assert calls == [], f"标签 {label} 已覆盖 10 月，不该调用；实际调用了"


def test_september_data_triggers_october_update():
    """9 月底数据 vs 应到 10 月 → 触发。"""
    db = _fresh_db()
    calls: list[str] = []

    def src(**_):
        calls.append("ran")
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-10-01"]))

    _seed(db, [("m1_yoy", "M", "2026-09-30", 0, "")])
    try:
        _run(db, [U.Source("m1_yoy", src, {}, shape="auto")],
             only=["m1_yoy"], today="2026-11-20")
    finally:
        db.unlink(missing_ok=True)
    assert len(calls) == 1, calls


def test_empty_result_is_skip_and_does_not_advance_sync_log():
    """返回空、原因未确认 → `跳过` + **不推进 sync_log**，下次还会试。"""
    db = _fresh_db()

    def src(**_):
        return pd.DataFrame()

    _seed(db, [("m1_yoy", "M", "2026-09-30", 0, "")])
    try:
        df1 = _run(db, [U.Source("m1_yoy", src, {}, shape="auto")],
                   only=["m1_yoy"], today="2026-11-20")
        con = sqlite3.connect(str(db))
        synced = con.execute("SELECT COUNT(*) FROM sync_log WHERE name='m1_yoy'").fetchone()[0]
        con.close()
        df2 = _run(db, [U.Source("m1_yoy", src, {}, shape="auto")],
                   only=["m1_yoy"], today="2026-11-20")
    finally:
        db.unlink(missing_ok=True)
    assert df1.iloc[0]["status"] == "跳过"
    assert "原因未确认" in df1.iloc[0]["msg"]
    assert synced == 0, "空结果不该推进 sync_log"
    assert df2.iloc[0]["status"] == "跳过"      # 第二次仍被调用（不是被节流压住）


def test_declared_unchanged_counts_and_advances_sync_log():
    """源**明确确认**无新增 → `无新增`、进 `unchanged`、推进 `sync_log`。"""
    db = _fresh_db()

    def src(**_):
        return pd.DataFrame()

    _seed(db, [("shares_history", "SPARSE", "", 0, "")])   # 事件表：按间隔节流
    try:
        df = _run(db, [U.Source("shares_history", src, {}, shape="long",
                                min_interval_days=90, declares_unchanged=True)],
                  only=["shares_history"], today="2026-11-20")
        con = sqlite3.connect(str(db))
        synced = con.execute(
            "SELECT COUNT(*) FROM sync_log WHERE name='shares_history'").fetchone()[0]
        con.close()
    finally:
        db.unlink(missing_ok=True)
    assert df.iloc[0]["status"] == "无新增", df.iloc[0]
    assert synced == 1, "确认无新增应当推进 sync_log"


def test_event_throttle_89_vs_90_days():
    """事件源节流边界：89 天不够、90 天到。"""
    for age, expect_called in ((89, False), (90, True)):
        db = _fresh_db()
        calls: list[str] = []

        def src(**_):
            calls.append("ran")
            return pd.DataFrame()

        _seed(db, [("adj_factor", "SPARSE", "", 0, "")])
        con = sqlite3.connect(str(db))
        last = (pd.Timestamp("2026-11-20") - pd.Timedelta(days=age)).isoformat()
        con.execute("INSERT INTO sync_log(name, last_at) VALUES ('adj_factor', ?)", (last,))
        con.commit()
        con.close()
        try:
            _run(db, [U.Source("adj_factor", src, {}, shape="long",
                               min_interval_days=90, enabled=False)],
                 only=["adj_factor"], today="2026-11-20")
        finally:
            db.unlink(missing_ok=True)
        assert bool(calls) is expect_called, f"age={age} 期望调用={expect_called}，实际 {calls}"


def test_force_bypasses_due_but_not_selection():
    """`--force` 绕过到期判定；但 `--only` 之外的源仍不被选。"""
    db = _fresh_db()
    calls: list[str] = []

    def src_a(**_):
        calls.append("a")
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-10-31"]))

    def src_b(**_):
        calls.append("b")
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-10-31"]))

    _seed(db, [("m1_yoy", "M", "2026-10-31", 0, ""), ("m2_yoy", "M", "2026-10-31", 0, "")])
    try:
        _run(db, [U.Source("m1_yoy", src_a, {}, shape="auto"),
                  U.Source("m2_yoy", src_b, {}, shape="auto")],
             only=["m1_yoy"], today="2026-11-20", force=True)
    finally:
        db.unlink(missing_ok=True)
    assert calls == ["a"], calls       # 已覆盖也该因 force 而跑；m2 未被选中


def test_first_run_without_metadata_is_called():
    """没有任何 metadata（首次）→ 必须调用。"""
    db = _fresh_db()
    calls: list[str] = []

    def src(**_):
        calls.append("ran")
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-10-31"]))

    try:
        _run(db, [U.Source("new_tbl", src, {}, shape="auto")],
             only=["new_tbl"], today="2026-11-20")
    finally:
        db.unlink(missing_ok=True)
    assert len(calls) == 1, calls


def test_partial_reported_when_column_lands_empty():
    """调用了但该列**全空** → 进 `partial`，msg 写明仍未覆盖。"""
    db = _fresh_db()

    def src(**_):
        return pd.Series([float("nan")], index=pd.DatetimeIndex(["2026-10-31"]))

    _seed(db, [("m1_yoy", "M", "2026-09-30", 0, "")])
    try:
        df = _run(db, [U.Source("m1_yoy", src, {}, shape="auto")],
                  only=["m1_yoy"], today="2026-11-20")
    finally:
        db.unlink(missing_ok=True)
    row = df.iloc[0]
    assert row["status"] == "ok"
    assert "m1_yoy" in (row["partial"] or []) or "仍未覆盖" in str(row["msg"]), row
