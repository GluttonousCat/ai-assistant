from datetime import date
from decimal import Decimal

import pytest

from core.config import get_config
from storage.repositories import intraday_audit as audit
from workflows.market import audit_intraday_30f


def test_coverage_uses_one_report_and_classifies_only_missing_daily_rows(monkeypatch):
    partial = [{"ts_code": "000001.SZ", "cal_date": date(2026, 11, 18),
                "n": 7, "vol": Decimal("2.50")}]
    missing = [{"ts_code": "000002.SZ", "cal_date": date(2026, 11, 18),
                "n": 0, "vol": None}]
    summary = {"expected_pairs": 2}
    calls = []

    def read_report(interval, start, end):
        calls.append((interval, start, end))
        return summary, {"partial": partial, "traded_zero_bars": [], "daily_row_missing": missing}

    monkeypatch.setattr(audit, "interval_coverage_report", read_report)
    monkeypatch.setattr(audit_intraday_30f, "_classify_suspensions", lambda rows: {"rows": rows})
    report = audit_intraday_30f.coverage("2026-11-18", "2026-11-19")
    assert calls == [(30, "2026-11-18", "2026-11-19")]
    assert report == {
        "start": "2026-11-18", "end": "2026-11-19", "summary": summary,
        "partial_detail": partial, "traded_zero_bars_detail": [],
        "daily_row_missing_detail": missing, "daily_row_missing_classification": {"rows": missing},
    }


@pytest.mark.integration
@pytest.mark.parametrize("symbol_count", [0, 503])
def test_report_keeps_original_totals_types_and_per_bucket_limits(monkeypatch, symbol_count):
    # Only synthetic rows reach PostgreSQL. No stock tables or provider calls.
    get_config()
    monkeypatch.setattr(audit, "_COVERAGE_CORE", """
        WITH pairs AS (
            SELECT to_char(id, 'FM0000') AS ts_code, DATE '2026-11-18' + day AS cal_date,
                   CASE WHEN has_daily THEN to_char(id, 'FM0000') END AS daily_code,
                   vol, n, amount_null::bigint AS amount_null
            FROM generate_series(1, %(end)s::int) AS id
            CROSS JOIN (VALUES
                (0, true,  1.50::numeric, 5, 1),   -- partial
                (1, true,  2.25,          0, 0),   -- traded, no minute bars
                (2, false, NULL,          0, 0),   -- no daily reference
                (3, true,  3.00,          8, 2),   -- complete
                (4, true,  NULL,          0, 0),   -- daily row with null volume
                (5, true,  0,             0, 0),   -- daily row with zero volume
                (6, true,  4.25,          9, 1)    -- excess bars, no named bucket
            ) AS v(day,has_daily,vol,n,amount_null)
            WHERE id > day
        )""")
    totals, buckets = audit.interval_coverage_report(30, None, symbol_count)

    # At 503 symbols the seven days contain 503, 502, ... 497 stocks, so a
    # bucket swap or counting excess bars as complete changes these totals.
    assert totals == {
        "expected_pairs": 3500 if symbol_count else 0,
        "universe_stocks": symbol_count,
        "complete": 500 if symbol_count else 0,
        "partial": 503 if symbol_count else 0,
        "traded_zero_bars": 502 if symbol_count else 0,
        "daily_row_missing": 501 if symbol_count else 0,
        "daily_null_volume": 499 if symbol_count else 0,
        "daily_zero_volume": 498 if symbol_count else 0,
        "amount_null_bars": Decimal(2000) if symbol_count else None,
    }
    assert totals == audit.interval_coverage_summary(30, None, symbol_count)
    assert list(buckets) == ["partial", "traded_zero_bars", "daily_row_missing"]
    for name, rows in buckets.items():
        assert rows == audit.interval_coverage_details(30, None, symbol_count, name)
        assert len(rows) == min(totals[name], 500)
    if symbol_count:
        assert list(buckets["partial"][0].keys()) == ["ts_code", "cal_date", "n", "vol"]
        assert buckets["partial"][0] == dict(
            ts_code="0001", cal_date=date(2026, 11, 18), n=5, vol=Decimal("1.50")
        )
        assert isinstance(buckets["partial"][0]["vol"], Decimal)
        assert buckets["partial"][-1]["ts_code"] == "0500"
        assert buckets["traded_zero_bars"][-1]["ts_code"] == "0501"
        assert buckets["daily_row_missing"][-1]["ts_code"] == "0502"
