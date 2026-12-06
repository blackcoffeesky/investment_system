"""连接与事务：所有 sqlite 操作的唯一入口。

为什么要统一：
- 连接超时（默认 5 秒太短，源函数内部还要读库）
- 事务边界（"状态 + 消息"必须一起成功或一起失败）
- DDL 只跑一次（不要每次连接都 executescript）
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from datahub import DB_PATH


_bound_db: ContextVar[Path | None] = ContextVar("datahub_db", default=None)


def database_path(path: Path | None = None) -> Path:
    return Path(path or _bound_db.get() or DB_PATH)


@contextmanager
def bind_database(path: Path):
    """Bind implicit connections in the current synchronous execution context."""
    token = _bound_db.set(path)
    try:
        yield
    finally:
        _bound_db.reset(token)


def connect(path: Path | None = None, timeout: float = 30.0, *,
            readonly: bool = False) -> sqlite3.Connection:
    """连接 + 统一 PRAGMA。

    WAL：让"一个写、多个读"能并存（后台抓数时页面仍可打开）。
    busy_timeout：拿不到锁时等待，而不是立刻抛 database is locked。

    测试模式（DATAHUB_TEST=1）下，默认库只读，显式指定其他库可写。
    """
    default = Path(DB_PATH).resolve()
    target = database_path(path).resolve()
    if readonly or (os.environ.get("DATAHUB_TEST") == "1" and target == default):
        con = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=timeout)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000")
        return con
    con = sqlite3.connect(target, timeout=timeout)
    con.row_factory = sqlite3.Row
    # busy_timeout 先设：后面所有语句（包括切 journal_mode）都要等锁
    con.execute("PRAGMA busy_timeout=30000")
    # journal_mode 是库级属性，已经是 WAL 就别再切——切换需要独占锁，
    # 别的连接正在写时这一步会卡住甚至报 database is locked。
    try:
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError:
        pass            # 别人正拿着写锁；库已经是 WAL，跳过即可
    con.execute("PRAGMA synchronous=NORMAL")
    return con


@contextmanager
def transaction(path: Path | None = None, timeout: float = 15.0):
    """一个事务。正常退出提交，异常回滚。

    sqlite3 的 autocommit 行为容易踩坑，这里显式 BEGIN/COMMIT。
    """
    con = connect(path, timeout)
    try:
        con.execute("BEGIN")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


@contextmanager
def connection(path: Path | None = None, timeout: float = 15.0, *,
               readonly: bool = False):
    """单语句连接，不自动开事务。"""
    con = connect(path, timeout, readonly=readonly)
    try:
        yield con
    finally:
        con.close()


def exec_ddl(con: sqlite3.Connection, ddl: str) -> None:
    con.executescript(ddl)
    con.commit()
