"""底层 writer 的连接与事务契约。"""

from __future__ import annotations

import importlib
import sqlite3

import pandas as pd

from datahub.core.schema import DATA_DDL

W = importlib.import_module("datahub.core.write")
U = importlib.import_module("datahub.sync")


def _con():
    con = sqlite3.connect(":memory:")
    con.executescript(DATA_DDL)
    con.execute("CREATE TABLE t (date TEXT PRIMARY KEY, value REAL)")
    con.commit()
    return con


def test_write_functions_take_caller_connection_and_do_not_commit():
    """外部回滚撤销底层 writer 的写入。"""
    con2 = _con()
    W.write_multi(con2, "t", pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-20"])),
                  "2099-01-01")
    n_before = con2.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    con2.rollback()
    n_after = con2.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    con2.close()
    assert n_before == 1, n_before
    assert n_after == 0, f"写函数不该自行提交：回滚后还剩 {n_after} 行"


def test_patch_target_is_write_module():
    """**patch 目标已变**：`update._write` 不存在了，要 patch `write.write_multi`。

    这条防"下次有人 patch 旧名字、静默不生效"。
    """
    assert hasattr(W, "write_multi")
    assert not hasattr(U, "_write"), "update._write 已迁走，不该再有"
    for name in ("write_long", "write_static", "write_eav", "ensure_tables"):
        assert hasattr(W, name), name
