"""Offline checks for the tracked-index 15F window job: no provider or PG access."""
from datetime import date
import json
import sys
from unittest.mock import Mock

import pandas as pd
import pytest

from tools.market import sync_index
from workflows.market import sync_intraday, sync_intraday_15f_index as sync

TARGET = date(2026, 11, 27)
TRACKED = sorted(sync_index.INDEXES)
CURRENT = {code: TARGET for code in TRACKED}


@pytest.fixture()
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(sync, "_root", lambda: tmp_path)
    monkeypatch.setattr(sync, "get_config", lambda: None)
    monkeypatch.setattr(sync, "ensure_intraday_schema", lambda: None)
    return tmp_path


def test_window_start_is_the_first_complete_session(monkeypatch):
    frame = pd.DataFrame({"bar_end": pd.to_datetime(
        ["2026-05-29 14:45:00", "2026-05-29 15:00:00", "2026-06-01 09:45:00"])})
    fetch = Mock(return_value=frame)
    monkeypatch.setattr(sync, "fetch_sina_history", fetch)

    assert sync.window_start(TARGET) == date(2026, 6, 1)
    fetch.assert_called_once_with("000001.SH", "2000-01-01", "2026-11-27", period=15)
    fetch.return_value = frame.iloc[:2]
    with pytest.raises(ValueError, match="未返回"):
        sync.window_start(TARGET)


@pytest.mark.parametrize(("last_days", "expected", "whole_window"), [
    ({}, "2026-06-01", True),                                # fresh table
    ({"000001.SH": TARGET}, "2026-06-01", True),             # one index without bars
    (CURRENT, "2026-11-20", False),                          # all current: five sessions
    ({**CURRENT, "000905.SH": date(2026, 11, 10)}, "2026-11-10", False),  # stalest index resumes
])
def test_run_start_follows_stored_bars(offline, monkeypatch, last_days, expected, whole_window):
    last = Mock(return_value=last_days)
    monkeypatch.setattr(sync.store, "interval_last_days", last)
    window = Mock(return_value=date(2026, 6, 1))
    monkeypatch.setattr(sync, "window_start", window)
    monkeypatch.setattr(sync, "overlap_start", lambda target: date(2026, 11, 20))
    one = Mock(side_effect=lambda code, *args, **kwargs: {"ts_code": code, "status": "ok", "rows": 16})
    monkeypatch.setattr(sync, "sync_one", one)

    result = sync.run(TARGET)

    rows = [{"ts_code": code, "status": "ok", "rows": 16} for code in TRACKED]
    last.assert_called_once_with(15, TRACKED)
    assert result == {"status": "complete", "target": "2026-11-27", "start": expected,
                      "universe": len(TRACKED), "pending": len(TRACKED),
                      "imported": 16 * len(TRACKED), "failures": 0, "results": rows}
    assert [call.args[0] for call in one.call_args_list] == TRACKED
    assert {call.args[1:4] for call in one.call_args_list} == {(expected, "2026-11-27", .3)}
    assert all(call.args[4] == 15 and call.kwargs == {"index": True} for call in one.call_args_list)
    assert window.call_count == (1 if whole_window else 0)
    # Same shape as the 30F status file; per-index detail stays inline because there are only six.
    state = sync.read_state()
    assert {key: state[key] for key in ("status", "stage", "target", "start", "pending",
                                        "imported", "failures", "last_success")} == {
        "status": "complete", "stage": "done", "target": "2026-11-27", "start": expected,
        "pending": len(TRACKED), "imported": 16 * len(TRACKED), "failures": 0, "last_success": "2026-11-27"}
    assert state["results"] == rows


def test_failed_index_marks_error_and_keeps_previous_success(offline, monkeypatch):
    (offline / "status.json").write_text(json.dumps({"last_success": "2026-11-26"}), encoding="utf-8")
    monkeypatch.setattr(sync.store, "interval_last_days", Mock(return_value=CURRENT))
    monkeypatch.setattr(sync, "overlap_start", lambda target: date(2026, 11, 20))

    def one(code, *args, **kwargs):
        failed = code == "000905.SH"
        return {"ts_code": code, "status": "error" if failed else "ok",
                "rows": 0 if failed else 16, "error": "原生15F缺根" if failed else None}

    monkeypatch.setattr(sync, "sync_one", one)

    outcome = sync.run(TARGET)

    assert (outcome["status"], outcome["failures"], outcome["imported"]) == ("error", 1, 16 * (len(TRACKED) - 1))
    assert [row["ts_code"] for row in outcome["results"] if row["status"] != "ok"] == ["000905.SH"]
    state = sync.read_state()
    assert (state["status"], state["stage"], state["failures"], state["last_success"]) == (
        "error", "done", 1, "2026-11-26")


def test_index_without_daily_reference_is_rejected(offline):
    with pytest.raises(ValueError, match="399001"):
        sync.run(TARGET, codes=["399001.SZ"])
    assert not (offline / "status.json").exists()


@pytest.mark.parametrize(("stale", "expected"), [(None, False), ("000905.SH", True)])
def test_needs_sync_judges_by_stored_bars(monkeypatch, stale, expected):
    last_days = {**CURRENT}
    if stale:
        last_days[stale] = date(2026, 11, 26)
    last = Mock(return_value=last_days)
    monkeypatch.setattr(sync.store, "interval_last_days", last)

    assert sync.needs_sync(TARGET) is expected
    last.assert_called_once_with(15, TRACKED)  # tracked codes keep the read on the primary key


def test_explicit_start_reaches_only_requested_indexes(offline, monkeypatch):
    last = Mock(return_value={})
    monkeypatch.setattr(sync.store, "interval_last_days", last)
    one = Mock(return_value={"ts_code": "000001.SH", "status": "ok", "rows": 16})
    monkeypatch.setattr(sync, "sync_one", one)

    outcome = sync.run(TARGET, start=date(2026, 6, 1), codes=["000001.SH"])

    one.assert_called_once_with("000001.SH", "2026-06-01", "2026-11-27", .3, 15, index=True)
    last.assert_not_called()
    assert (outcome["universe"], outcome["imported"]) == (1, 16)
    assert [row["ts_code"] for row in sync.read_state()["results"]] == ["000001.SH"]


def test_cli_defaults_to_latest_closed_session_and_maps_exit_code(offline, monkeypatch):
    monkeypatch.setattr(sync, "expected_date", lambda: TARGET)
    run = Mock(return_value={"status": "complete"})
    monkeypatch.setattr(sync, "run", run)
    monkeypatch.setattr(sys, "argv", ["sync_intraday_15f_index", "--code", "000001.sh", "--start", "2026-06-01"])

    assert sync.main() == 0
    run.assert_called_once_with(TARGET, start=date(2026, 6, 1), codes=["000001.sh"], pace=.3)
    run.return_value = {"status": "error"}
    assert sync.main() == 1


def test_index_sync_trims_window_head_and_audits_against_index_daily(monkeypatch):
    window = pd.DataFrame({"bar_end": pd.to_datetime(["2026-05-29 15:00:00", "2026-06-01 09:45:00"])})
    monkeypatch.setattr(sync_intraday, "fetch_sina_history", Mock(return_value=window))
    saver = Mock(return_value={"ts_code": "000001.SH", "status": "ok", "rows": 1})
    monkeypatch.setattr(sync_intraday.repository, "save_audited_result", saver)
    monkeypatch.setattr(sync_intraday.time, "sleep", lambda seconds: None)

    assert sync_intraday.sync_one("000001.SH", "2026-06-01", "2026-11-27", 0, 15, index=True)["status"] == "ok"

    assert saver.call_args.args[5].bar_end.tolist() == [pd.Timestamp("2026-06-01 09:45:00")]
    assert saver.call_args.args[:5] == ("000001.SH", 15, sync_intraday.SOURCE, "2026-06-01", "2026-11-27")
    assert saver.call_args.kwargs == {"index": True}


def test_stock_sync_keeps_window_head_and_stock_reference(monkeypatch):
    window = pd.DataFrame({"bar_end": pd.to_datetime(["2026-05-29 15:00:00", "2026-06-01 09:45:00"])})
    monkeypatch.setattr(sync_intraday, "fetch_sina_history", Mock(return_value=window))
    saver = Mock(return_value={"status": "ok", "rows": 2})
    monkeypatch.setattr(sync_intraday.repository, "save_audited_result", saver)
    monkeypatch.setattr(sync_intraday.time, "sleep", lambda seconds: None)

    sync_intraday.sync_one("600000.SH", "2026-01-01", "2026-11-27", 0, 30, True)

    assert len(saver.call_args.args[5]) == 2 and saver.call_args.kwargs == {"index": False}


def test_index_sync_failure_records_error_checkpoint(monkeypatch):
    monkeypatch.setattr(sync_intraday, "fetch_sina_history", Mock(side_effect=TimeoutError("sina")))
    fallback = Mock()
    monkeypatch.setattr(sync_intraday.repository, "save_result", fallback)
    monkeypatch.setattr(sync_intraday.time, "sleep", lambda seconds: None)

    result = sync_intraday.sync_one("000001.SH", "2026-06-01", "2026-11-27", 0, 15, index=True)

    assert result["status"] == "error" and result["error"].startswith("TimeoutError")
    assert fallback.call_args.args[:6] == ("000001.SH", 15, sync_intraday.SOURCE, "2026-06-01", "2026-11-27", None)
