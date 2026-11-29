"""The audited index 15F checkpoint (reference = stock.index_daily) and its read helpers."""
from contextlib import nullcontext
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest

from storage.repositories import intraday_audit, market as store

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


@pytest.mark.parametrize(("codes", "scope", "params"), [
    (None, "", (15,)),
    (["A", "B"], "AND ts_code=ANY(%s)", (15, ["A", "B"])),
])
def test_interval_last_days_narrows_to_codes_through_primary_key(monkeypatch, codes, scope, params):
    pg = Mock()
    pg.fetch_all.return_value = [{"ts_code": "A", "last_day": date(2026, 11, 27)}]
    monkeypatch.setattr(intraday_audit, "PgClient", Mock(return_value=nullcontext(pg)))

    assert intraday_audit.interval_last_days(15, codes) == {"A": date(2026, 11, 27)}

    sql, args = pg.fetch_all.call_args.args
    assert "interval_minutes=%s AND source='akshare-sina' AND adjustment='none'" in sql
    assert ("AND ts_code=ANY(%s)" in sql) == (codes is not None)
    assert args == params


def test_fifteen_minute_grid_matches_the_stored_index_labels():
    assert FIFTEEN == ["09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
                       "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00"]
    assert store.INTRADAY_BARS_PER_DAY[15] == 16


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


@pytest.mark.integration
def test_interval_last_days_reads_the_index_back_through_primary_key(_clean_fake_index):
    with store.PgClient() as pg:
        pg.execute(
            "INSERT INTO stock.index_daily (trade_date,ts_code,close,vol,amount) VALUES (%s,%s,%s,%s,%s)",
            (date(2020, 1, 6), FAKE, 1.5, 10, 1000))
    store.save_audited_result(FAKE, 15, "akshare-sina", "2020-01-01", "2020-01-31",
                              _frame(FAKE, "2020-01-06", FIFTEEN), index=True)

    assert intraday_audit.interval_last_days(15, [FAKE]) == {FAKE: date(2020, 1, 6)}
