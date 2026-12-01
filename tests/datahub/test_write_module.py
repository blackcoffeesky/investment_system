"""提交 2 测试：write.py 迁移后的契约 + _bump_meta 同事务回滚。

覆盖：
1. 迁移后函数**不提交**（由调用方决定）；
2. `write_frame` / `upsert_single` 的 metadata 失败 → 数据也回滚（同事务）；
3. patch 目标变更（`write.write_multi`）——记录在测试里，防回退。
"""

from __future__ import annotations

import importlib
import sqlite3

import pandas as pd

from datahub.core.schema import DATA_DDL

W = importlib.import_module("datahub.fin.write")
U = importlib.import_module("datahub.fin.update")


def _con():
    con = sqlite3.connect(":memory:")
    con.executescript(DATA_DDL)
    con.execute("CREATE TABLE t (date TEXT PRIMARY KEY, value REAL)")
    con.commit()
    return con


def test_write_functions_take_caller_connection_and_do_not_commit():
    """写函数**不提交**：`rollback()` 后数据必须消失。

    ⚠️ `write_frame(db_path=None)` 会连**生产库**（默认值就是它）——
    这里必须显式给临时库，否则测试会往真库写（2026-12-01 发生过）。
    """
    import tempfile
    import uuid
    from pathlib import Path

    tmp = Path(tempfile.gettempdir()) / f"wm_{uuid.uuid4().hex[:6]}.sqlite"
    con0 = sqlite3.connect(str(tmp))
    con0.executescript(DATA_DDL)
    con0.execute("CREATE TABLE t (date TEXT PRIMARY KEY, value REAL)")
    con0.commit()
    con0.close()
    try:
        W.write_frame("t", pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-20"])),
                      db_path=tmp)          # 显式临时库
    finally:
        tmp.unlink(missing_ok=True)

    con2 = _con()
    W.write_multi(con2, "t", pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-20"])),
                  "2099-01-01")
    n_before = con2.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    con2.rollback()
    n_after = con2.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    con2.close()
    assert n_before == 1, n_before
    assert n_after == 0, f"写函数不该自行提交：回滚后还剩 {n_after} 行"


def test_write_frame_metadata_failure_rolls_back_data():
    """`write_frame`：metadata 更新失败 → **数据也回滚**（同一事务）。"""
    W = importlib.import_module("datahub.fin.write")
    db = None
    import tempfile
    import uuid
    from pathlib import Path

    db = Path(tempfile.gettempdir()) / f"wf_{uuid.uuid4().hex[:6]}.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(DATA_DDL)
    con.execute("CREATE TABLE t (date TEXT PRIMARY KEY, value REAL)")
    con.execute("INSERT INTO metadata(name, kind, freq, market, lag_days) "
                "VALUES ('t','single','D','CN',0)")
    con.commit()
    con.close()

    orig = W._bump_meta

    def boom(con_, table):
        raise sqlite3.OperationalError("metadata locked")

    try:
        W._bump_meta = boom
        try:
            W.write_frame("t", pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-20"])),
                          db_path=db)
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("metadata 失败应当抛错")
    finally:
        W._bump_meta = orig
    try:
        reader = sqlite3.connect(str(db))
        n = reader.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        reader.close()
        assert n == 0, f"metadata 失败时数据应一起回滚，实际 {n} 行"
    finally:
        db.unlink(missing_ok=True)


def test_upsert_single_metadata_failure_rolls_back_data():
    """`upsert_single`：同样同事务（metadata 失败 → 数据回滚）。"""
    import tempfile
    import uuid
    from pathlib import Path

    db = Path(tempfile.gettempdir()) / f"us_{uuid.uuid4().hex[:6]}.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(DATA_DDL)
    con.execute("CREATE TABLE t (date TEXT PRIMARY KEY, value REAL)")
    con.execute("INSERT INTO metadata(name, kind, freq, market, lag_days) "
                "VALUES ('t','single','D','CN',0)")
    con.commit()
    con.close()

    orig = W._bump_meta

    def boom(con_, table):
        raise sqlite3.OperationalError("metadata locked")

    try:
        W._bump_meta = boom
        try:
            W.upsert_single("t", "2026-11-20", 1.0, db_path=db)
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("metadata 失败应当抛错")
    finally:
        W._bump_meta = orig
    try:
        reader = sqlite3.connect(str(db))
        n = reader.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        reader.close()
        assert n == 0, f"metadata 失败时数据应一起回滚，实际 {n} 行"
    finally:
        db.unlink(missing_ok=True)


def test_patch_target_is_write_module():
    """**patch 目标已变**：`update._write` 不存在了，要 patch `write.write_multi`。

    这条防"下次有人 patch 旧名字、静默不生效"。
    """
    assert hasattr(W, "write_multi")
    assert not hasattr(U, "_write"), "update._write 已迁走，不该再有"
    for name in ("write_long", "write_static", "write_eav", "ensure_tables"):
        assert hasattr(W, name), name
