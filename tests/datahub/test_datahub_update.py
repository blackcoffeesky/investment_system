"""`datahub.sync` 的命令行契约。

2026-11-15 的坑：`if __name__ == "__main__":` 块排在 `write_long` 定义**之前**。
`python -m datahub.sync --backfill <表>` 时主块先执行，
`backfill()` 的 `flush` 去调 `write_long` → `NameError`。
而 `--backfill` 是"先打 10 次接口再落库"，于是**100 次接口额度白烧、一行没写**。

`import` 时看不出来（模块会完整执行一遍），只有 `-m` 跑才炸。所以这两条：
1. 结构性断言：主块之后不允许再出现模块级 `def`
2. `-m ... --help` 冒烟：真的把模块当脚本跑一次（不碰库、不打接口）
"""

from __future__ import annotations

import inspect
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_main_block_is_last_definition():
    """`__main__` 块必须是文件末尾——它一执行就会调 `backfill`，而 `backfill` 要用
    后面定义的 `write_long` / `write_static`。"""
    import datahub.sync as U

    lines = inspect.getsource(U).splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.startswith('if __name__ == "__main__"')), None)
    assert start is not None, "没找到 `if __name__ == \"__main__\"` 块"

    later = [(i + 1, ln) for i, ln in enumerate(lines[start + 1:], start + 1)
             if ln.startswith("def ")]
    assert not later, (
        "主块之后还有模块级定义，`python -m datahub.sync` 会在它们定义之前"
        f"执行主块 → NameError。位置：{later[:3]}")


def test_module_runs_as_script():
    """把模块当脚本跑一次（`--help` 在解析参数时就退出，不读库、不打接口）。

    ⚠️ 必须显式 `encoding="utf-8"`：Windows 默认用 GBK 解码子进程输出，
    帮助文本里有非 GBK 字符 → 读线程抛 UnicodeDecodeError，`stdout` 变成 None
    （表现为 `TypeError: argument of type 'NoneType' is not iterable`）。
    """
    r = subprocess.run([sys.executable, "-m", "datahub.sync", "--help"],
                       cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120)
    assert r.returncode == 0, f"--help 都跑不通：{(r.stderr or '').strip()[:400]}"
    assert "--backfill" in (r.stdout or ""), "帮助里没有 --backfill，参数定义是不是丢了？"
    legacy = subprocess.run([sys.executable, "-m", "datahub.update", "--help"],
                            cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    assert legacy.returncode == 0
    assert legacy.stdout == r.stdout


def test_real_registry_selects_stock_and_adjustment_backfill_callbacks():
    from contextlib import closing
    from dataclasses import replace
    import sqlite3
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch

    import pandas as pd

    from datahub.sync import backfill
    from datahub.registration import load_registry
    from datahub.sources.api import ashare, fuyao

    with TemporaryDirectory() as directory:
        path = Path(directory) / "backfill.sqlite"
        registry = load_registry(targets={"business": path})
        assert {source.id for source, _, schedule in registry.scheduled_sources()
                if schedule.backfill is not None} == {
            "shares_history", "etf_shares", "stock_daily", "adj_factor",
        }
        stock = registry.plans["stock_daily"]
        adj = registry.plans["adj_factor"]
        assert stock.backfill is fuyao.stock_daily_sync
        assert adj.backfill is fuyao.adj_factor_delta

        # stock_daily_sync returns the combined result, so the runner commits its final batch.
        stock_fetch = Mock(return_value=pd.DataFrame({
            "code": ["sh600000"], "date": ["2024-06-03"], "close": [10.0],
        }))
        stock_fixture = replace(stock, backfill=stock_fetch)
        stock_registry = replace(registry, plans={**registry.plans, "stock_daily": stock_fixture})
        result = backfill("stock_daily", chunk_calls=3, max_calls=7, registry=stock_registry)
        assert result == {"table": "stock_daily", "rows": 1, "chunks": 1}
        assert stock_fetch.call_args.kwargs["chunk_calls"] == 3
        assert stock_fetch.call_args.kwargs["max_calls"] == 7

        # The real provider flushes on the 200th code and returns the remainder.
        codes = [f"sh{600000 + index:06d}" for index in range(201)]

        def event(_, code):
            return pd.DataFrame({
                "code": [code], "date": ["2024-06-03"], "dividend": [1.0], "bonus": [0.0],
            })

        with (patch.object(ashare, "_all_codes", return_value=codes),
              patch.object(fuyao, "adjustment_factors", side_effect=event) as fetch):
            result = backfill("adj_factor", chunk_calls=3, max_calls=7, registry=registry)
        assert result == {"table": "adj_factor", "rows": 201, "chunks": 2}
        assert fetch.call_count == 201
        with closing(sqlite3.connect(path)) as con:
            assert con.execute("SELECT COUNT(*) FROM adj_factor").fetchone()[0] == 201
            assert con.execute("SELECT name FROM sync_log ORDER BY name").fetchall() == [
                ("adj_factor",), ("stock_daily",),
            ]


def test_cli_parameter_override_and_dry_run_use_registered_source():
    from unittest.mock import Mock, patch

    import pandas as pd

    from datahub import sync as update
    from tests.datahub.update_fixtures import fixture_registry, source

    fetch = Mock(__name__="fixture", return_value=pd.Series(
        [1.0], index=pd.to_datetime(["2024-06-03"]),
    ))
    other = Mock()
    registry = fixture_registry([
        source("vix", fetch, {"series_id": "default", "extra": "keep"}),
        source("other", other),
    ])
    with (patch.object(update, "load_registry", return_value=registry),
          patch.object(update, "connect") as connect):
        assert update.main(["--only", "vix", "--force", "--dry-run", "--start", "2024-06-01",
                            "--end", "2024-06-30", "--param", "series_id=override"]) == 0
    fetch.assert_called_once_with(start="2024-06-01", end="2024-06-30", table="vix",
                                  series_id="override", extra="keep")
    other.assert_not_called()
    connect.assert_not_called()
