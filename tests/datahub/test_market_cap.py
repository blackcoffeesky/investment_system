"""Individual market caps on a trading-date cutoff."""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from datahub.fin.derive import dividend_yield
from datahub.port import DataPort


def test_market_cap_keeps_observation_dates_and_matches_yield_denominator():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "snapshot.sqlite"
        with closing(sqlite3.connect(path)) as con:
            con.executescript("""
                CREATE TABLE stock_daily (code TEXT, date TEXT, close REAL, PRIMARY KEY(code, date));
                CREATE TABLE shares_history (code TEXT, date TEXT, total_after REAL, PRIMARY KEY(code, date));
                CREATE TABLE adj_factor (code TEXT, date TEXT, dividend REAL, bonus REAL);
                INSERT INTO stock_daily VALUES
                    ('a','2024-06-20',10), ('a','2024-06-28',0),
                    ('b','2024-06-28',20), ('c','2024-06-27',30);
                INSERT INTO shares_history VALUES
                    ('a','2024-05-01',5), ('a','2024-06-25',10),
                    ('b','2024-06-28',5), ('c','2024-06-28',1);
                INSERT INTO adj_factor VALUES ('a','2024-06-17',1,0), ('c','2024-06-17',1,0);
            """)
        port = DataPort(str(path))
        cap = port.market_cap(asof="2024-06-30")
        annual = dividend_yield(asof="2024-06-30", path=path)
        assert list(cap.columns) == ["code", "price_date", "close", "shares_date", "shares", "mcap"]
        assert cap["code"].tolist() == ["a", "b", "c"]
        assert cap["price_date"].tolist() == list(pd.to_datetime(["2024-06-20", "2024-06-28", "2024-06-27"]))
        assert cap.loc[0, "shares_date"] == pd.Timestamp("2024-05-01")
        assert cap.loc[1, "shares_date"] == pd.Timestamp("2024-06-28")
        assert cap.loc[0, "mcap"] == 50 and cap.loc[1, "mcap"] == 100
        assert cap.loc[2, ["shares_date", "shares", "mcap"]].isna().all()
        assert annual.loc[2024, "n_with_shares"] == cap["mcap"].count()
        assert annual.loc[2024, "yield_mcap_weighted"] == round(5 / cap["mcap"].sum() * 100, 4)
        with closing(sqlite3.connect(path)) as con:
            con.executescript("""
                INSERT INTO stock_daily VALUES ('a','2024-07-01',80), ('d','2024-07-01',10);
                INSERT INTO shares_history VALUES ('a','2024-07-01',50), ('d','2024-07-01',10);
                INSERT INTO adj_factor VALUES ('a','2024-07-01',90,0);
            """)
        pd.testing.assert_frame_equal(cap, port.market_cap(asof="2024-06-30"), check_exact=True)
        pd.testing.assert_frame_equal(annual, dividend_yield(asof="2024-06-30", path=path), check_exact=True)
        assert port.market_cap(asof="2024-01-01").empty
