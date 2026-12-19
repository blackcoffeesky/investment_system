from unittest.mock import Mock, patch

import pandas as pd

from datahub.registration import FetchResult
from datahub.sources.feeds import akshare


def _frame(day):
    return pd.DataFrame({"\u57fa\u91d1\u4ee3\u7801": ["510050", "159919"],
                         "\u7edf\u8ba1\u65e5\u671f": [day, day],
                         "\u57fa\u91d1\u4efd\u989d": [123, 456]})


def test_etf_fetch_uses_exact_sse_sessions_and_scope():
    api = Mock()
    api.fund_etf_scale_sse.side_effect = lambda date: _frame(pd.Timestamp(date))
    with patch.object(akshare, "_ak", return_value=api):
        result = akshare.etf_shares("2024-05-01", "2024-05-06")
    assert isinstance(result, FetchResult)
    api.fund_etf_scale_sse.assert_called_once_with(date="20240506")
    assert result.data["code"].tolist() == ["sh510050"]
    assert result.data["date"].tolist() == [pd.Timestamp("2024-05-06")]


def test_etf_rejects_stale_dates_and_preserves_partial_warning():
    api = Mock()
    api.fund_etf_scale_sse.side_effect = [_frame("2024-05-06"), _frame("2024-05-06")]
    with patch.object(akshare, "_ak", return_value=api):
        result = akshare.etf_shares("2024-05-06", "2024-05-07", workers=1)
    assert isinstance(result, FetchResult)
    assert result.data["date"].tolist() == [pd.Timestamp("2024-05-06")]
    assert not result.complete
    assert len(result.warnings) == 1 and "2024-05-07" in result.warnings[0]


def test_etf_does_not_confirm_an_empty_observation():
    api = Mock()
    api.fund_etf_scale_sse.return_value = _frame("2024-05-06").iloc[:0]
    with patch.object(akshare, "_ak", return_value=api):
        try:
            akshare.etf_shares("2024-05-06", "2024-05-06")
        except RuntimeError:
            pass
        else:
            raise AssertionError("unconfirmed SSE absence was treated as a success")


def test_etf_explicit_partial_writes_rows_but_does_not_confirm_window():
    import sqlite3
    from contextlib import closing
    from dataclasses import replace
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from datahub.port import DataPort
    from datahub.registration import load_registry

    with TemporaryDirectory() as tmp:
        db = Path(tmp) / "etf.sqlite"
        base = load_registry(targets={"business": db})
        registry = replace(base, plans={"etf_shares": base.plans["etf_shares"]})
        api = Mock()
        api.fund_etf_scale_sse.side_effect = lambda date: _frame("2024-05-06")
        with (patch.object(akshare, "_ak", return_value=api),
              patch("datahub.registration.load_registry", return_value=registry)):
            report = DataPort(db).run_update(start="2024-05-06", end="2024-05-07",
                                             only=["etf_shares"])
        assert report.rows == 1 and not report.window_complete
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT date FROM etf_shares").fetchall() == [("2024-05-06",)]
            assert conn.execute("SELECT * FROM sync_log WHERE name='etf_shares'").fetchall() == []


def test_etf_automatic_coverage_excludes_current_day_at_21():
    import sqlite3
    from contextlib import closing
    from dataclasses import replace
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from datahub.check import coverage
    from datahub.registration import load_registry

    with TemporaryDirectory() as tmp:
        db = Path(tmp) / "etf.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE etf_shares(code TEXT,date TEXT,shares REAL)")
        base = load_registry(targets={"business": db})
        reg = replace(base, plans={"etf_shares": base.plans["etf_shares"]})
        with patch.object(coverage, "_as_now", return_value=pd.Timestamp("2024-05-07 21:00", tz="Asia/Shanghai")):
            fact = coverage.coverage(db, reg, start="2024-05-06", end="2024-05-07")["etf_shares"]
        from service.ops.states.data import FetchState
        from service.ops.context import Context, ServiceBag
        from types import SimpleNamespace

        port = Mock()
        port.run_update.return_value = SimpleNamespace(success=True, details=[], summary=lambda: "ok")
        ctx = Context(services=ServiceBag({"datahub": port}),
                      gap_facts=("2024-05-07", {"etf_shares": fact}))
        FetchState().run(ctx)
        assert port.run_update.call_args.kwargs["source_requests"] == {
            "etf_shares": ("2024-05-06", "2024-05-06", {})}
        assert fact.expected_end == "2024-05-06"
        assert fact.missing == (("etf_shares", "2024-05-06", "2024-05-06"),)
