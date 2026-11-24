import pandas as pd
import pytest

from workflows.quant.studies.hourly_drawdown import mark_account


def test_hourly_marks_capture_recovered_drawdown_and_reconcile_adjusted_sales():
    day = pd.Timestamp("2026-04-08")
    next_day = day + pd.Timedelta(days=1)
    code = "sample"
    fills = [
        dict(time=str(day + pd.Timedelta(hours=9, minutes=30)), side="buy", quantity=50, price=10, notional=500, fee=1),
        dict(time=str(next_day + pd.Timedelta(hours=9, minutes=30)), side="sell", quantity=100,
             price=5.5, notional=550, fee=1),
    ]
    report = dict(config={"base": {"initial_cash": 1000}}, trades=[dict(ts_code=code, fills=fills)],
                  open_positions=[], equity=[dict(date=str(day.date()), cash=499, equity=999),
                                             dict(date=str(next_day.date()), cash=1048, equity=1048)])
    quotes = {(code, day + pd.Timedelta(minutes=m)): p for m, p in [(630, 11.), (690, 9.), (900, 10.)]}
    result = mark_account(report, quotes, {(code, day): 1., (code, next_day): 2.})
    assert result["drawdown_pct"] == pytest.approx(100 * (1 - 949 / 1049))
    assert result["stale_position_marks"] == 1
    assert result["trough"] == "2026-04-08T11:30:00"
    report["equity"][0]["equity"] += 1
    with pytest.raises(ValueError, match="closing ledger"):
        mark_account(report, quotes, {(code, day): 1., (code, next_day): 2.})
