"""防护：`DATAHUB_TEST=1` 时 `connect()` 不传路径 = **只读**生产库。

根因不是手滑，是**默认值就是生产库**：

```python
def connect(path=None): sqlite3.connect(str(path or DB_PATH))
```

任何测试漏传路径就往真库写。2026-12-01 已经发生过一次（测试把行写进 `stock_daily`），
历史上还留下过 `retry_probe` 这种假表。这条测试把防护本身钉住。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from unittest.mock import patch

from datahub.core import conn


@contextmanager
def _test_mode():
    with patch.dict(os.environ, {"DATAHUB_TEST": "1"}):
        yield


def test_connect_without_path_is_readonly_in_test_mode():
    """不传路径 + 测试模式 → 写入/DDL 立刻炸，且信息清楚（不是静默成功）。"""
    with _test_mode():
        con = conn.connect()
        try:
            # 读得到（只读连接仍可查询）
            n = con.execute("SELECT COUNT(*) FROM metadata").fetchone()[0]
            assert n >= 0
            # 写不进去
            try:
                con.execute("INSERT INTO sync_log(name, last_at) VALUES ('probe','2026-12-01')")
            except sqlite3.OperationalError as e:
                assert "readonly" in str(e).lower(), e
            else:
                raise AssertionError("测试模式下写入居然成功了——防护失效")
            # DDL 也不行
            try:
                con.execute("CREATE TABLE probe_x (a TEXT)")
            except sqlite3.OperationalError as e:
                assert "readonly" in str(e).lower(), e
            else:
                raise AssertionError("测试模式下 DDL 居然成功了")
        finally:
            con.close()


def test_connect_with_explicit_path_stays_writable_in_test_mode():
    """测试模式只改"不传路径"的行为；**显式给路径**照旧可写（临时库测试靠这个）。"""
    import tempfile
    import uuid
    from pathlib import Path

    db = Path(tempfile.gettempdir()) / f"guard_{uuid.uuid4().hex[:6]}.sqlite"
    try:
        with _test_mode():
            con = conn.connect(db)
            try:
                con.execute("CREATE TABLE t (a TEXT)")
                con.execute("INSERT INTO t VALUES ('x')")
                con.commit()
                assert con.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1
            finally:
                con.close()
    finally:
        db.unlink(missing_ok=True)


def test_connect_outside_test_mode_is_writable():
    """非测试模式：不传路径仍是原来的行为（生产入口不能被改坏）。"""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("DATAHUB_TEST", None)
        con = conn.connect()
        try:
            assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        finally:
            con.close()
