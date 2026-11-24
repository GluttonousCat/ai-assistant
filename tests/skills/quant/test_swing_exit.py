from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.adaptive_tranches import _Campaign
from skills.quant.daily_wave_exit import DailyWaveExit
from skills.quant.prepare import MarketSeries
from skills.quant.swing_exit import HourlyStructureExit, SwingExit
from skills.quant.swing_followthrough import rank_matured
from skills.quant.tranches import TrancheConfig
from skills.quant.v4_bid_curve import CURVES


def position(today=False):
    days = pd.date_range("2026-01-05 15:00", periods=2)
    p = _Campaign({"stop": 98}, 0, (.5, .3, .2), 98)
    entry = days[int(today)].normalize() + pd.Timedelta(hours=9, minutes=30)
    p.inventory.buy(1000, 100000, entry.date())
    p.peak = p.first_price = 100
    p.buys = 1
    p.fills.append({"time": entry.isoformat()})
    data = {k: np.full((2, 8), val) for k, val in [
        ("swing_open", 100.), ("swing_high", 106.), ("swing_low", 99.), ("swing_close", 104.),
        ("swing_volume", 1e6), ("swing_stall", False),
    ]}
    data.update(scale=np.ones(2), down_limit=np.full(2, 90.), up_limit=np.full(2, 110.))
    stock = SimpleNamespace(code="000001.SZ", times=days, data=data)
    return p, stock


def apply(rule, p, s):
    return rule(p, s, 1, 1, fixed_policy(), s.times[0], TrancheConfig(), Counter())


def test_resting_order_only_uses_overnight_stock_and_strict_trade_through():
    rule = SwingExit("test", resting=True)
    p, s = position(today=True)
    assert apply(rule, p, s) == 0
    p, s = position()
    s.data["swing_high"][:] = 105.
    assert apply(rule, p, s) == 0
    s.data["swing_high"][1, 2] = 106.
    assert apply(rule, p, s) > 0
    fill = p.fills[-1]
    assert (fill["price"], fill["quantity"], fill["time"][11:]) == (105., 500, "11:00:00")


def test_a_fading_bar_executes_only_at_a_later_open():
    p, s = position()
    s.data["swing_stall"][1, 0] = True
    s.data["swing_open"][1, 2] = 103.
    assert apply(SwingExit("test", intraday=True), p, s) > 0
    fill = p.fills[-1]
    assert fill["decision_time"][11:] == "10:00:00" and fill["time"][11:] == "10:30:00"
    assert fill["price"] == pytest.approx(103 * (1 - TrancheConfig().base.slippage))


def test_later_high_cannot_trigger_an_earlier_trim():
    p, s = position()
    s.data["swing_high"][1, :7] = 104.
    s.data["swing_stall"][1, 0] = True
    assert apply(SwingExit("test", intraday=True), p, s) == 0


@pytest.mark.parametrize("close,previous,last_low,reason", [
    (99., 99., 98., "signal_body_failed"), (99., 101., 98., ""),
    (97., 96., 95., "stop_loss"), (112., 110., 109., ""), (112., 110., 98., "tranche_profit_1"),
])
def test_structure_confirmation_preserves_stop_and_defers_only_rising_profit(close, previous, last_low, reason):
    p, stock = position()
    p.signal.update(family="trend_pullback", body_floor=100.)
    stock.data.update(adjusted_close=[close], adjusted_high=[close + 1], trail_a=[99.], atr=[1.],
                      tranche_trend_failed=[False], scale_in_ready=[False],
                      hour_close=np.array([[previous, close]]), hour_low=np.array([[99., last_low]]))
    HourlyStructureExit("research").review_close(p, stock, 0, 1, fixed_policy(), TrancheConfig())
    assert p.sell_reason == reason


@pytest.mark.parametrize("close,penultimate,old_stop,reason", [
    (99., 99., 98., "failed_daily_support"),
    (99., 100., 98., ""),
    (97., 99., 98., "stop_loss"),
    (106., 105., 98., "tranche_profit_1"),
    (106., 105., 107., "protected_stop"),
])
def test_daily_wave_uses_completed_closes_and_preserves_existing_stop(close, penultimate, old_stop, reason):
    p, stock = position(today=True)
    p.stop = old_stop
    p.signal.update(i=0, family="trend_pullback")
    # The third close lies after this decision.
    stock.data.update(adjusted_close=np.array([102., close, 150.]), adjusted_high=[103., close + 1, 151.],
                      adjusted_low=[100., close - 1, 145.], atr=[1., 1., 1.], trail_a=[98., 105., 140.],
                      daily_wave_floor=[np.nan, min(100., close - 1), close - 1],
                      scale_in_ready=[False] * 3, tranche_trend_failed=[False] * 3)
    stock.data["swing_close"][1, [5, 7]] = [penultimate, close]
    rule = DailyWaveExit("research", follow_wave=True, exit_failed_probe=True)
    rule.review_close(p, stock, 1, 1, replace(fixed_policy(), state="balanced"), TrancheConfig())
    assert p.sell_reason == reason
    assert p.stop >= old_stop
    if reason == "tranche_profit_1":
        assert p.sell_to == 800
        assert 100 <= p.stop < 101


def test_daily_tail_waits_for_a_profit_fill_and_a_confirmed_close():
    p, stock = position()
    p.signal["i"] = 0
    p.fills[0].update(side="buy", reason="probe")
    stock.data.update(adjusted_close=np.array([100., 102., 104.]), adjusted_high=[103., 104., 105.])
    p.profit_stage = 1
    rule = DailyWaveExit("tail", follow_wave=True, after_first_sale=True)
    assert not rule.following(p, stock.data, 2)
    p.fills.append(dict(side="sell", reason="market_exposure_trim"))
    assert not rule.following(p, stock.data, 2)
    p.fills.append(dict(side="sell", reason="resting_profit"))
    assert not rule.following(p, stock.data, 1)
    assert rule.following(p, stock.data, 2)


def test_family_priority_cannot_use_current_or_future_cohort_outcomes():
    days = pd.bdate_range("2026-01-05", periods=35)
    clock = days + pd.Timedelta(hours=15)
    ctx = SimpleNamespace(clock=clock, policies=dict.fromkeys(days, fixed_policy()))
    series = []
    for family, price in (("trend_pullback", 102.), ("base_rebound", 98.)):
        data = {k: np.full(len(days), x) for k, x in (
            ("open", 100.), ("scale", 1.), ("up_limit", 110.), ("down_limit", 90.),
            ("adjusted_close", price), ("volume", 10000.))}
        signals = [dict(i=i, family=family, score=-2., stop=98., evidence={"opening_bid_mode": "uncapped"})
                   for i in range(len(days))]
        series.append(MarketSeries(family, family, days[0], clock, data, signals))
    def scores():
        return [s["score"] for s in rank_matured(series, ctx, TrancheConfig(), CURVES[0])[0].signals if s["i"] <= 20]
    before = scores()
    assert before[-1] > 0
    series[0].data["adjusted_close"][20:] = 90.
    assert before == scores()
