import pandas as pd
import pytest

from skills.quant.prepare import MarketSeries
from workflows.quant.studies.volume_trend_30f import daily_orders


def _inputs():
    times = pd.bdate_range("2026-04-01", periods=20) + pd.Timedelta(hours=15)
    stock = MarketSeries(
        "000001.SZ", "sample", pd.NaT, times, {"amount": [50_000_000] * 20}, []
    )
    end = times[-1].normalize()
    times = end + pd.to_timedelta(["10:30:00", "11:30:00", "14:00:00", "15:00:00"])
    frame = pd.DataFrame(
        dict(
            bar_end=times,
            close=[100.0, 101.0, 100.0, 100.0],
            low=99.0,
            ma8=99.0,
            atr=3.0,
            risk_pct=3.0,
            support=97.0,
            risk_ok=True,
            setup=["pullback", "", "", ""],
            market_state="weak",
            confirmed_30f=True,
            eligible=False,
        )
    )
    return stock, frame


def test_prior_weak_market_only_filters_market_arms():
    stock, frame = _inputs()
    arms = daily_orders(frame, stock)
    assert len(arms["hourly"].signals) == len(arms["hourly_30f"].signals) == 1
    assert arms["hourly"].signals[0]["leg"] == frame.bar_end.iloc[0].isoformat()
    assert not arms["hourly_market"].signals and not arms["hourly_30f_market"].signals


def test_cancel_plan_after_later_loss_of_support_even_if_close_recovers():
    stock, frame = _inputs()
    frame.loc[2, "low"] = 96.0
    assert not any(arm.signals for arm in daily_orders(frame, stock).values())


@pytest.mark.parametrize(("family", "stop"), [("pullback", 95.), ("reversal", 92.)])
def test_closing_risk_cap_uses_the_selected_family_and_keeps_the_original_stop(family, stop):
    stock, frame = _inputs()
    frame.loc[0, "setup"] = family
    frame["support"] = stop
    assert not daily_orders(frame, stock)["hourly_30f"].signals
    signal, = daily_orders(frame, stock, max_entry_risk_pct=8.)["hourly_30f"].signals
    assert signal["stop"] == stop
    frame["support"] = stop - .01
    assert not daily_orders(frame, stock, max_entry_risk_pct=8.)["hourly_30f"].signals


def test_incomplete_session_or_close_giveback_cannot_be_traded():
    stock, frame = _inputs()
    assert not daily_orders(frame.drop(index=2), stock)["hourly"].signals
    frame.loc[3, ["close", "low", "ma8"]] = [98.4, 98.0, 98.0]
    assert not daily_orders(frame, stock)["hourly"].signals
