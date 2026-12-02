"""Annual dividend yield with an explicit event-date cutoff."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import pandas as pd

from datahub.fin.derive import dividend_yield


def _seed(path: Path) -> None:
    with closing(sqlite3.connect(path)) as con, con:
        con.executescript("""
            CREATE TABLE stock_daily (
                code TEXT, date TEXT, close REAL, PRIMARY KEY (code, date));
            CREATE TABLE adj_factor (
                code TEXT, date TEXT, dividend REAL, bonus REAL, PRIMARY KEY (code, date));
            CREATE TABLE shares_history (
                code TEXT, date TEXT, total_after REAL, PRIMARY KEY (code, date));
            INSERT INTO stock_daily VALUES
                ('a', '2023-12-29', 10),
                ('a', '2024-06-10', 10),
                ('b', '2024-06-28', 20),
                ('c', '2024-06-28', 15);
            INSERT INTO adj_factor VALUES
                ('a', '2023-11-01', 1, 0),
                ('a', '2024-03-02', 2, 0),
                ('a', '2024-06-28', 0, 1),
                ('c', '2024-06-27', 1, 0);
            INSERT INTO shares_history VALUES
                ('a', '2023-01-01', 10),
                ('a', '2024-06-28', 20),
                ('b', '2024-06-28', 5),
                ('c', '2024-07-01', 50);
        """)


def test_explicit_cutoff_is_unchanged_by_future_records():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "yield.sqlite"
        _seed(path)
        before = dividend_yield(asof="2024-06-28", path=path)
        with closing(sqlite3.connect(path)) as con, con:
            con.executescript("""
                INSERT INTO stock_daily VALUES
                    ('a', '2024-07-01', 20),
                    ('b', '2024-07-01', 40),
                    ('c', '2024-07-01', 30),
                    ('a', '2025-01-02', 90);
                INSERT INTO adj_factor VALUES
                    ('a', '2024-07-01', 7, 1),
                    ('b', '2024-07-01', 3, 0),
                    ('a', '2025-01-02', 2, 1);
                INSERT INTO shares_history VALUES
                    ('a', '2024-07-01', 40),
                    ('c', '2024-08-01', 100);
            """)
        after = dividend_yield(asof="2024-06-28", path=path)
        pd.testing.assert_frame_equal(before, after, check_exact=True)
        pd.testing.assert_frame_equal(
            dividend_yield(year=2024, start="2024-05-01", end="2024-05-02",
                           asof="2024-06-28", path=path),
            before.loc[[2024]],
            check_exact=True,
        )

    assert list(before.index) == [2023, 2024] and before.index.name == "year"
    old, partial = before.loc[2023], before.loc[2024]
    assert old["calculation_end"] == pd.Timestamp("2023-12-31")
    assert not old["is_partial"] and old["yield_mcap_weighted"] == 10.0
    assert partial["calculation_end"] == pd.Timestamp("2024-06-28")
    assert partial["is_partial"]
    assert partial["n_priced"] == 3
    assert partial["n_with_shares"] == 2
    assert partial["n_missing_shares"] == 1
    assert partial["n_stocks"] == 2
    # A is suspended through the split; its last price and share count are pre-split.
    # B pays no dividend but contributes 100 to the denominator; C lacks effective shares.
    assert partial["yield_mcap_weighted"] == 10.0
    assert partial["yield_median"] == 13.3333


def test_explicit_cutoff_reports_zero_dividend_and_missing_shares():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "yield.sqlite"
        _seed(path)
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("DELETE FROM adj_factor")
        zero = dividend_yield(year=2024, asof="2024-06-28", path=path).loc[2024]
        assert zero["yield_mcap_weighted"] == 0.0
        assert zero["n_with_shares"] == 2 and zero["n_stocks"] == 0
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("DELETE FROM shares_history WHERE date <= '2024-06-28'")
        row = dividend_yield(year=2024, asof="2024-06-28", path=path).loc[2024]
    assert row["n_priced"] == 3
    assert row["n_with_shares"] == 0
    assert row["n_missing_shares"] == 3
    assert row["n_stocks"] == 0
    assert pd.isna(row["yield_mcap_weighted"])
    assert pd.isna(row["yield_median"])
