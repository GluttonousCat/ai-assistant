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
