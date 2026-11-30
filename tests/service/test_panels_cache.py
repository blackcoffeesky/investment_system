"""面板缓存 + 跨进程失效（`service/panels.py`）。

重点验三件事：

1. **同一库无新提交 → 命中**；**别的进程提交 → 下一次读取看到新值**
2. 构建期间发生提交 → 本次结果**不进入缓存**（慢请求不能覆盖新版本）
3. 副本语义 / 区间隔离 / `fresh=True` / 容量淘汰

用临时 SQLite 库 + 真子进程提交，不碰真实库。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pandas as pd

from service.panels import PanelService


# ---------------------------------------------------------------- 工具
def _tmp_db() -> Path:
    d = tempfile.mkdtemp(prefix="panels_")
    p = Path(d) / "t.sqlite"
    con = sqlite3.connect(p)
    con.execute("PRAGMA journal_mode=WAL")          # 与生产一致
    con.execute("CREATE TABLE px (date TEXT PRIMARY KEY, close REAL)")
    con.execute("INSERT INTO px VALUES ('2026-01-01', 10.0)")
    con.commit()
    con.close()
    return p


def _commit_other_process(db: Path, sql: str) -> None:
    """**真子进程**提交（不是同进程第二个连接）。"""
    code = textwrap.dedent(f"""
        import sqlite3
        con = sqlite3.connect({str(db)!r})
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript({sql!r})
        con.commit()
        con.close()
    """)
    subprocess.run([sys.executable, "-c", code], check=True,
                   env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def _reader(db: Path):
    """读面板的替身：每次调用都**真读库**，模拟 adapter 的构建过程。"""
    calls = {"n": 0}

    def build(panel, *, start=None, end=None):
        calls["n"] += 1
        con = sqlite3.connect(db)
        df = pd.read_sql("SELECT date, close FROM px ORDER BY date", con,
                         index_col="date", parse_dates=True)
        con.close()
        return df

    build.calls = calls  # type: ignore[attr-defined]
    return build


def _svc(db: Path, build, **kw) -> PanelService:
    return PanelService(build, lambda panel, *, today=None: [],
                        db_path=db, **kw)


# ---------------------------------------------------------------- 1. 命中与跨进程失效
def test_second_read_hits_cache():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    svc.get_data("p")
    svc.get_data("p")
    assert build.calls["n"] == 1, build.calls


def test_other_process_commit_is_visible_next_read():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    first = svc.get_data("p")
    assert float(first["close"].iloc[-1]) == 10.0

    _commit_other_process(db, "INSERT INTO px VALUES ('2026-01-02', 11.0);")

    nxt = svc.get_data("p")
    assert len(nxt) == 2, nxt
    assert float(nxt["close"].iloc[-1]) == 11.0
    assert build.calls["n"] == 2, build.calls


def test_other_process_rollback_keeps_cache_and_value():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    svc.get_data("p")
    # 另一个进程写到一半回滚：库里没有新提交，缓存应当继续有效
    _commit_other_process(db, "BEGIN; INSERT INTO px VALUES ('2026-01-02', 99.0); ROLLBACK;")

    again = svc.get_data("p")
    assert len(again) == 1, again
    assert build.calls["n"] == 1, build.calls


# ---------------------------------------------------------------- 2. 构建期间提交
def test_commit_during_build_is_not_cached():
    """构建期间有新提交：结果丢弃并重试一次；再冲突就报错，绝不发布旧面板。"""
    db = _tmp_db()
    inner = _reader(db)
    seq = {"i": 0}

    def build_during_commit(panel, *, start=None, end=None):
        # 先读到当时的值，再让别的进程提交——模拟"慢构建 + 中途新提交"
        df = inner(panel, start=start, end=end)
        seq["i"] += 1
        _commit_other_process(
            db, f"INSERT INTO px VALUES ('2026-01-{2 + seq['i']:02d}', {12.0 + seq['i']});")
        return df

    svc = _svc(db, build_during_commit)

    try:
        svc.get_data("p")
    except RuntimeError as e:
        assert "提交" in str(e), e
    else:
        raise AssertionError("构建期间连续提交，应当报错而不是发布旧结果")

    assert svc.stats()["entries"] == 0, "冲突结果不能进缓存"
    # 库里确实多了行（两次构建各提交一次）
    fresh_read = _reader(db)("p")
    assert len(fresh_read) == 3, fresh_read


# ---------------------------------------------------------------- 3. 语义细节
def test_interval_isolation():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    svc.get_data("p", start="2026-01-01", end="2026-01-01")
    svc.get_data("p", start="2026-01-01", end="2026-12-31")
    assert build.calls["n"] == 2


def test_returned_frame_is_a_copy():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    out = svc.get_data("p")
    out.loc[out.index[0], "close"] = -1.0
    again = svc.get_data("p")
    assert float(again["close"].iloc[0]) == 10.0, again


def test_fresh_bypasses_cache():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    svc.get_data("p")
    svc.get_data("p", fresh=True)
    assert build.calls["n"] == 2


def test_eviction_when_over_capacity():
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build, max_entries=2)

    svc.get_data("p", start="2026-01-01")
    svc.get_data("p", start="2026-01-02")
    svc.get_data("p", start="2026-01-03")     # 淘汰最早那条
    assert svc.stats()["entries"] == 2

    before = build.calls["n"]
    svc.get_data("p", start="2026-01-03")     # 仍命中
    assert build.calls["n"] == before
    svc.get_data("p", start="2026-01-01")     # 已被淘汰 → 重建
    assert build.calls["n"] == before + 1

# ---------------------------------------------------------------- 4. 重连（回归）
def test_reconnect_clears_cache_so_next_read_sees_new_value():
    """重连后旧缓存不能残留。

    旧连接缓存了值 1；重连拿到的新连接 `data_version` 可能**恰好相同**，
    只重建连接不清缓存的话，下一次读取会一直返回 1。
    """
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    first = svc.get_data("p")
    assert float(first["close"].iloc[-1]) == 10.0

    _commit_other_process(db, "INSERT INTO px VALUES ('2026-01-04', 13.0);")
    svc.reconnect()                      # 模拟观察连接失效后重建

    nxt = svc.get_data("p")
    assert len(nxt) == 2, nxt
    assert float(nxt["close"].iloc[-1]) == 13.0


def test_build_started_before_reconnect_cannot_publish():
    """重连前开始的慢构建不能按旧代次发布。"""
    db = _tmp_db()
    inner = _reader(db)
    calls = {"n": 0}

    def build_then_reconnect(panel, *, start=None, end=None):
        df = inner(panel, start=start, end=end)
        calls["n"] += 1
        if calls["n"] == 1:              # 第一次构建期间连接重建
            svc.reconnect()
        return df

    svc = _svc(db, build_then_reconnect)

    out = svc.get_data("p")
    assert calls["n"] == 2, "旧代次的结果必须被丢弃并重试"
    assert len(out) == 1
    assert svc.stats()["entries"] == 1

def test_reconnect_failure_still_drops_old_cache():
    """重连失败也必须先作废旧缓存：下一次连接成功时不能读到旧值。"""
    db = _tmp_db()
    build = _reader(db)
    svc = _svc(db, build)

    first = svc.get_data("p")
    assert float(first["close"].iloc[-1]) == 10.0

    _commit_other_process(db, "INSERT INTO px VALUES ('2026-01-05', 14.0);")

    real_connect = svc._connect
    calls = {"n": 0}

    def failing_connect():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("连接失败（模拟）")
        return real_connect()

    svc._connect = failing_connect          # type: ignore[method-assign]
    try:
        svc.reconnect()
    except RuntimeError as e:
        assert "模拟" in str(e), e
    else:
        raise AssertionError("连接失败应当抛出")

    assert svc.stats()["entries"] == 0, "重连失败时缓存必须已经清空"

    nxt = svc.get_data("p")                 # 惰性重连成功
    assert len(nxt) == 2, nxt
    assert float(nxt["close"].iloc[-1]) == 14.0
