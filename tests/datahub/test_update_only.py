"""`update --only` 的名字校验 + 空报告不炸 + 手工表的"怎么更新"提示。

2026-11-17 的事故链（三个 bug 叠出一个误导性报错）：

```
update --only gold_etf_holdings
  → 它不在 SOURCES 里（是**手工导入表**，靠人上传 WGC xlsx）
  → run() 静默过滤成空集合 → 返回无列空 DataFrame
  → port.run_update 取 df["status"] → KeyError: 'status'
  → 读起来像"WGC 源挂了"，实际是"这张表不归 update 管"
```

**静默无操作比报错更贵**：用户会以为"跑了但没效果"，然后去别处找原因。
"""

from __future__ import annotations

from tests.datahub.update_fixtures import fixture_registry, source as make_source

import datahub.update as U
from datahub.registration import hint_for, load_registry


def test_unknown_table_raises_and_lists_sources():
    try:
        U.run(only=["not_a_table"])
    except ValueError as e:
        msg = str(e)
        assert "not_a_table" in msg
        assert "SOURCES" in msg or "当前" in msg, msg
        return
    raise AssertionError("未知表名必须报错，不能静默返回空表")


def test_intake_table_raises_with_executable_hint():
    """手工表要给出**可直接执行**的命令，而不是一句"更新失败"。"""
    assert load_registry().intake_dataset("wgc_etf").id == "gold_etf_holdings"
    hint = hint_for("gold_etf_holdings")
    assert hint and "datahub.intake gold_etf_holdings" in hint, hint
    try:
        U.run(only=["gold_etf_holdings"])
    except ValueError as e:
        assert "datahub.intake gold_etf_holdings" in str(e), str(e)
        return
    raise AssertionError("手工表名必须报错并带导入命令")


def test_run_update_survives_empty_report():
    """显式更新的源返回空表时，报告应记为跳过且不推进同步记录。"""
    import hashlib
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    import pandas as pd

    from datahub.core import conn
    from datahub.port import get_port

    default_db = conn.DB_PATH

    def default_fingerprints():
        fingerprints = []
        for suffix in ("", "-wal", "-journal"):
            try:
                with default_db.with_name(default_db.name + suffix).open("rb") as file:
                    fingerprints.append(hashlib.file_digest(file, "sha256").hexdigest())
            except FileNotFoundError:
                fingerprints.append(None)
        return fingerprints

    before = default_fingerprints()
    calls = []

    def source(*, table, **_):
        calls.append(table)
        return pd.DataFrame()

    with TemporaryDirectory() as tmp:
        db = Path(tmp) / "probe.sqlite"
        with closing(sqlite3.connect(db)) as con:
            con.execute('CREATE TABLE "empty_probe" (date TEXT PRIMARY KEY, value REAL)')

        with (patch.object(conn, "DB_PATH", db),
              # ⚠️ 必须把 **update 的 connect** 也指到临时库：只 patch DB_PATH 时，
              # 真实 `connect()` 仍会落到生产库（历史上这里就是在写生产库）。
              patch.object(U, "connect", lambda *a, **k: sqlite3.connect(db)),
              patch.object(U, "MISSING_DIR", Path(tmp) / "missing"),
              patch.object(U, "load_registry", return_value=fixture_registry([make_source("empty_probe", source, {}, enabled=True)]))):
            report = get_port().run_update(only=["empty_probe"])

        assert calls == ["empty_probe"]
        assert report.ok == 0 and report.failed == 0 and report.rows == 0
        assert [(d["table"], d["status"]) for d in report.details] == [("empty_probe", "跳过")]
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT name FROM metadata WHERE name = 'empty_probe'").fetchone() == ("empty_probe",)
            assert con.execute('SELECT COUNT(*) FROM "empty_probe"').fetchone() == (0,)
            assert con.execute("SELECT COUNT(*) FROM sync_log").fetchone() == (0,)

    assert default_fingerprints() == before
