from datetime import date
import json
import sys
from unittest.mock import Mock

import pytest

from tools.market import refresh_clock
from workflows.market import sync_intraday_30f as sync


def test_overlap_crosses_weekend_and_holiday(monkeypatch):
    holiday = date(2026, 11, 16)
    monkeypatch.setattr(refresh_clock, "is_trading_day", lambda d: d.weekday() < 5 and d != holiday)
    end = date(2026, 11, 17)
    assert refresh_clock.overlap_start(end) == date(2026, 11, 10)
    assert refresh_clock.overlap_start(end, 1) == end


def test_codes_accept_live_and_frozen_listing_dates():
    members = [
        {"ts_code": "B", "list_date": date(2026, 11, 20)},
        {"ts_code": "D", "list_date": None},
        {"ts_code": "C", "list_date": date(2026, 11, 21)},
        {"ts_code": "A", "list_date": "2026-11-19"},
    ]
    assert sync._codes_for(members, date(2026, 11, 20)) == ["A", "B"]


@pytest.mark.parametrize(("arguments", "attempted", "audited"), [
    (["--limit", "1"], "B", ["A", "B", "C"]),
    (["--code", "c", "--code", "b", "--limit", "1"], "C", ["C"]),
])
def test_backfill_limit_preserves_audit_scope_and_ledger(
    monkeypatch, tmp_path, arguments, attempted, audited
):
    members = [{"ts_code": code, "list_date": "2026-01-01"} for code in ("C", "B", "A")]
    monkeypatch.setattr(sync, "_root", lambda: tmp_path)
    monkeypatch.setattr(sync, "get_config", lambda: None)
    monkeypatch.setattr(sync, "ensure_intraday_schema", lambda: None)
    monkeypatch.setattr(sync, "frozen_universe", lambda refresh: {"members": members})
    monkeypatch.setattr(sync.store, "completed_codes", lambda *args: {"A"})
    audit = Mock(return_value={"counts": {}, "gaps_against_daily": [], "invalid_grid": 0})
    monkeypatch.setattr(sync, "_final_audit", audit)
    result = {"status": "ok", "rows": 8, "ts_code": attempted}
    fetch = Mock(return_value=result)
    monkeypatch.setattr(sync, "sync_one", fetch)
    end = "2026-11-20"
    monkeypatch.setattr(sys, "argv", ["sync_intraday_30f", "--end", end, *arguments])

    assert sync.main() == 0
    fetch.assert_called_once_with(attempted, "2026-01-01", end, .3, 30, True)
    audit.assert_called_once_with(audited, "2026-01-01", end)
    ledger, = tmp_path.glob("*.jsonl")
    assert json.loads(ledger.read_text(encoding="utf-8")) == result


@pytest.mark.parametrize(("daily_ready", "expected"), [(True, ["B"]), (False, ["B", "C"])])
def test_pending_selection_uses_gaps_and_only_checks_freshness_before_daily_load(
    monkeypatch, daily_ready, expected
):
    start, end = date(2026, 11, 16), date(2026, 11, 20)
    codes = ["A", "B", "C"]
    audit = {"gaps_against_daily": [{"ts_code": "B"}], "invalid_grid": 1}
    read_audit = Mock(return_value=audit)
    last_days = Mock(return_value={"A": end, "B": start})
    monkeypatch.setattr(sync.store, "listed_audit", read_audit)
    monkeypatch.setattr(sync.store, "latest_daily_date", lambda: end if daily_ready else start)
    monkeypatch.setattr(sync.store, "interval_last_days", last_days)

    assert sync.pending_for_incremental(codes, start, end) == (expected, audit)
    read_audit.assert_called_once_with(codes, start.isoformat(), end.isoformat(), interval=30)
    if daily_ready:
        last_days.assert_not_called()
    else:
        last_days.assert_called_once_with(30)


def test_incremental_cli_checks_schema_once_and_audits_even_with_no_pending(monkeypatch, tmp_path):
    start, end = "2026-11-16", "2026-11-20"
    members = [{"ts_code": "A", "list_date": date(2026, 1, 1)}]
    schema = Mock()
    audit = Mock(return_value={"gaps_against_daily": [], "invalid_grid": 0,
                              "reference_gaps": [{"ts_code": "A"}]})
    monkeypatch.setattr(sync, "_root", lambda: tmp_path)
    monkeypatch.setattr(sync, "get_config", lambda: None)
    monkeypatch.setattr(sync, "ensure_intraday_schema", schema)
    monkeypatch.setattr(sync.store, "listed_universe", lambda: members)
    gaps = Mock(return_value=[])
    monkeypatch.setattr(sync.store, "intraday_gaps_against_daily", gaps)
    monkeypatch.setattr(sync.store, "latest_daily_date", lambda: date.fromisoformat(end))
    monkeypatch.setattr(sync.store, "listed_audit", audit)
    monkeypatch.setattr(sync.store, "flag_intraday_gaps", lambda *args, **kwargs: None)
    monkeypatch.setattr(sys, "argv", ["sync_intraday_30f", "--incremental", "--end", end])

    assert sync.main() == 1
    schema.assert_called_once_with()
    gaps.assert_called_once_with(["A"], start, end, interval=30)
    audit.assert_called_once_with(["A"], start, end, interval=30)
    assert sync.read_state()["status"] == "error"
