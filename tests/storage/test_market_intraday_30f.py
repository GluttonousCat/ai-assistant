"""Offline decision tests and DB roundtrips for the audited 30F checkpoint."""
from datetime import date
from contextlib import nullcontext
from unittest.mock import Mock

import pandas as pd
import pytest

from storage.repositories import intraday_audit, market as store

THIRTY = store.grid_times(30)
FAKE = "999991.SZ"


def _frame(code, day, times, interval=30, amount=1000.0):
    return pd.DataFrame([
        {
            "ts_code": code,
            "bar_end": pd.Timestamp(f"{day} {t}"),
            "interval_minutes": interval,
            "open": 1.0,
            "high": 2.0,
            "low": 0.5,
            "close": 1.5,
            "volume": 100,
            "amount": amount,
            "source": "akshare-sina",
            "adjustment": "none",
        }
        for t in times
    ])


def test_grid_times_cover_full_sessions():
    assert THIRTY == ["10:00", "10:30", "11:00", "11:30",
                      "13:30", "14:00", "14:30", "15:00"]
    assert store.grid_times(60) == ["10:30", "11:30", "14:00", "15:00"]
    assert len(store.grid_times(5)) == 48
    assert len(store.grid_times(15)) == 16
    with pytest.raises(ValueError):
        store.grid_times(45)
    assert store.INTRADAY_BARS_PER_DAY[30] == 8


def test_audit_frame_marks_complete_window_ok():
    status, problem, meta = store.audit_intraday_frame(
        _frame(FAKE, "2026-01-05", THIRTY), [date(2026, 1, 5)], 30)
    assert (status, problem) == ("ok", None)
    assert meta["rows"] == 8 and meta["amount_null"] == 0


def test_audit_frame_flags_missing_one_bar():
    status, problem, _ = store.audit_intraday_frame(
        _frame(FAKE, "2026-01-05", THIRTY[:7]), [date(2026, 1, 5)], 30)
    assert status == "error"
    assert "缺根" in problem and "('2026-01-05', 7)" in problem


def test_audit_frame_rejects_empty_response_with_traded_days():
    status, problem, _ = store.audit_intraday_frame(None, [date(2026, 1, 5)], 30)
    assert status == "error"
    assert "空响应" in problem


def test_audit_frame_empty_without_reference_is_empty():
    status, problem, _ = store.audit_intraday_frame(None, [], 30)
    assert (status, problem) == ("empty", None)


def test_audit_frame_rejects_offgrid_timestamps():
    frame = _frame(FAKE, "2026-01-05", ["10:00", "10:30", "11:00", "11:30"])
    frame.loc[0, "bar_end"] = pd.Timestamp("2026-01-05 09:45")
    status, problem, _ = store.audit_intraday_frame(frame, [date(2026, 1, 5)], 30)
    assert status == "error"
    assert "网格外时点" in problem


def test_audit_frame_bars_without_reference_cannot_be_ok():
    status, problem, _ = store.audit_intraday_frame(
        _frame(FAKE, "2026-01-05", THIRTY), [], 30)
    assert status == "error"
    assert "无日线参照" in problem


def test_audit_frame_counts_missing_amounts():
    frame = _frame(FAKE, "2026-01-05", THIRTY)
    frame.loc[0, "amount"] = None
    status, _, meta = store.audit_intraday_frame(frame, [date(2026, 1, 5)], 30)
    assert status == "ok"
    assert meta["amount_null"] == 1


@pytest.mark.parametrize("sample_codes", [None, ["B"]])
def test_merge_detail_only_reads_symbols_with_sample_rows(monkeypatch, sample_codes):
    pg = Mock()
    pg.fetch_one.return_value = {"comparable": 10, "sample_codes": sample_codes}
    pg.fetch_all.return_value = [{"m_code": "B"}]
    client = Mock(return_value=nullcontext(pg))
    monkeypatch.setattr(intraday_audit, "PgClient", client)

    result = intraday_audit.compare_30f_merge_60f("2026-01-05", "2026-01-07", ["A", "B"])
    assert result == {"summary": {"comparable": 10},
                      "samples": [{"m_code": "B"}] if sample_codes else []}
    client.assert_called_once_with(read_snapshot=True)
    pg.fetch_one.assert_called_once()
    assert pg.fetch_one.call_args.args[1]["codes"] == ["A", "B"]
    if sample_codes:
        pg.fetch_all.assert_called_once()
        assert pg.fetch_all.call_args.args[1]["codes"] == sample_codes
    else:
        pg.fetch_all.assert_not_called()


@pytest.fixture()
def _clean_fake_stock():
    from core.config import get_config

    get_config()
    for table in ("intraday_bar", "intraday_sync_state", "daily"):
        with store.PgClient() as pg:
            pg.execute(f"DELETE FROM stock.{table} WHERE ts_code=%s", (FAKE,))
    yield
    for table in ("intraday_bar", "intraday_sync_state", "daily"):
        with store.PgClient() as pg:
            pg.execute(f"DELETE FROM stock.{table} WHERE ts_code=%s", (FAKE,))


@pytest.mark.integration
def test_audited_save_requires_reference_then_ok(_clean_fake_stock):
    frame = _frame(FAKE, "2020-01-06", THIRTY)
    result = store.save_audited_result(FAKE, 30, "akshare-sina",
                                       "2020-01-01", "2020-01-31", frame)
    assert result["status"] == "error"
    assert "无日线参照" in result["error"]
    with store.PgClient() as pg:
        kept = pg.fetch_one(
            "SELECT count(*) n FROM stock.intraday_bar WHERE ts_code=%s", (FAKE,))["n"]
    assert kept == 8  # bars survive an error checkpoint

    with store.PgClient() as pg:  # traded day must expect 8 bars
        pg.execute(
            "INSERT INTO stock.daily (ts_code,trade_date,close,vol) VALUES (%s,%s,%s,%s)",
            (FAKE, date(2020, 1, 6), 1.5, 10))
    result = store.save_audited_result(FAKE, 30, "akshare-sina",
                                       "2020-01-01", "2020-01-31", frame)
    assert result["status"] == "ok"
    rerun = store.save_audited_result(FAKE, 30, "akshare-sina",
                                      "2020-01-01", "2020-01-31", frame)
    assert rerun["status"] == "ok" and rerun["rows"] == 8
    with store.PgClient() as pg:
        assert pg.fetch_one(
            "SELECT count(*) n FROM stock.intraday_bar WHERE ts_code=%s", (FAKE,))["n"] == 8


@pytest.mark.integration
def test_audited_save_missing_one_bar_keeps_data_as_error(_clean_fake_stock):
    with store.PgClient() as pg:
        pg.execute(
            "INSERT INTO stock.daily (ts_code,trade_date,close,vol) VALUES (%s,%s,%s,%s)",
            (FAKE, date(2020, 1, 6), 1.5, 10))
    result = store.save_audited_result(FAKE, 30, "akshare-sina", "2020-01-01",
                                       "2020-01-31", _frame(FAKE, "2020-01-06", THIRTY[:7]))
    assert result["status"] == "error"
    assert "缺根" in result["error"]
    with store.PgClient() as pg:
        assert pg.fetch_one(
            "SELECT count(*) n FROM stock.intraday_bar WHERE ts_code=%s", (FAKE,))["n"] == 7


@pytest.mark.integration
def test_30f_checkpoints_are_isolated_from_60f(_clean_fake_stock):
    from workflows.market.sync_intraday import SOURCE

    with store.PgClient() as pg:
        for interval in (30, 60):
            pg.execute(
                """INSERT INTO stock.intraday_sync_state
                (ts_code,interval_minutes,source,adjustment,requested_start,requested_end,status)
                VALUES (%s,%s,%s,'none','2020-01-01','2020-01-31','ok')""",
                (FAKE, interval, SOURCE))
    done30 = store.completed_codes(SOURCE, 30, "2020-01-01", "2020-01-31")
    done60 = store.completed_codes(SOURCE, 60, "2020-01-01", "2020-01-31")
    assert FAKE in done30 and FAKE in done60
    store.flag_intraday_gaps(
        [{"ts_code": FAKE, "missing_dates": [date(2020, 1, 6)]}],
        SOURCE, "2020-01-01", "2020-01-31", interval=30)
    with store.PgClient() as pg:
        rows = pg.fetch_all(
            """SELECT interval_minutes,status FROM stock.intraday_sync_state
            WHERE ts_code=%s ORDER BY interval_minutes""", (FAKE,))
    assert rows == [{"interval_minutes": 30, "status": "error"},
                    {"interval_minutes": 60, "status": "ok"}]
