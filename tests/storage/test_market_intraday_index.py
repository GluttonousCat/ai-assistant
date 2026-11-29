"""DB roundtrips for the audited index 15F checkpoint; the reference is stock.index_daily."""
from datetime import date

import pandas as pd
import pytest

from storage.repositories import market as store

FIFTEEN = store.grid_times(15)
FAKE = "999991.SH"


def _frame(code, day, times):
    return pd.DataFrame([
        {
            "ts_code": code,
            "bar_end": pd.Timestamp(f"{day} {t}"),
            "interval_minutes": 15,
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 100,
            "amount": 1000.0,
            "source": "akshare-sina",
            "adjustment": "none",
        }
        for t in times
    ])


@pytest.fixture()
def _clean_fake_index():
    from core.config import get_config

    get_config()
    tables = ("intraday_bar", "intraday_sync_state", "daily", "index_daily")
    for table in tables:
        with store.PgClient() as pg:
            pg.execute(f"DELETE FROM stock.{table} WHERE ts_code=%s", (FAKE,))
    yield
    for table in tables:
        with store.PgClient() as pg:
            pg.execute(f"DELETE FROM stock.{table} WHERE ts_code=%s", (FAKE,))


@pytest.mark.integration
def test_index_checkpoint_reads_index_daily_not_stock_daily(_clean_fake_index):
    frame = _frame(FAKE, "2020-01-06", FIFTEEN)
    window = ("2020-01-01", "2020-01-31")
    result = store.save_audited_result(FAKE, 15, "akshare-sina", *window, frame, index=True)
    assert result["status"] == "error" and "无日线参照" in result["error"]

    with store.PgClient() as pg:  # a stock.daily row is no reference for an index
        pg.execute(
            "INSERT INTO stock.daily (ts_code,trade_date,close,vol) VALUES (%s,%s,%s,%s)",
            (FAKE, date(2020, 1, 6), 1.5, 10))
    result = store.save_audited_result(FAKE, 15, "akshare-sina", *window, frame, index=True)
    assert result["status"] == "error" and "无日线参照" in result["error"]

    with store.PgClient() as pg:
        pg.execute(
            "INSERT INTO stock.index_daily (trade_date,ts_code,close,vol,amount) VALUES (%s,%s,%s,%s,%s)",
            (date(2020, 1, 6), FAKE, 1.5, 10, 1000))
    result = store.save_audited_result(FAKE, 15, "akshare-sina", *window, frame, index=True)
    assert result["status"] == "ok" and result["rows"] == 16
    assert (result["first_bar"], result["last_bar"]) == (
        pd.Timestamp("2020-01-06 09:45").to_pydatetime(),
        pd.Timestamp("2020-01-06 15:00").to_pydatetime())
    short = store.save_audited_result(FAKE, 15, "akshare-sina", *window, _frame(FAKE, "2020-01-06", FIFTEEN[:15]),
                                      index=True)
    assert short["status"] == "error" and "('2020-01-06', 15)" in short["error"]
