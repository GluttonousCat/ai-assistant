from dataclasses import replace

import numpy as np
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.progressive_exit import ProgressiveExit, RUNNER_WEIGHTS, confirmed_floor
from skills.quant.tranches import TrancheConfig
from tests.skills.quant.test_swing_exit import position


def setup():
    p, stock = position()
    p.fills[0].update(side="buy", reason="probe")
    p.signal.update(i=0, family="trend_pullback")
    stock.data.update(adjusted_close=np.array([101., 106.]), adjusted_high=[103., 107.],
                      atr=[1., 1.], trail_a=[98., 99.], scale_in_ready=[False, True],
                      tranche_trend_failed=[False, False])
    return p, stock


@pytest.mark.parametrize("state,ready,stop,expected,remaining", [
    ("balanced", True, 98., "tranche_profit_1", 800),
    ("balanced", False, 98., "tranche_profit_1", 500),
    ("defensive", True, 98., "tranche_profit_1", 500),
    ("balanced", True, 106., "protected_stop", 0),
])
def test_first_trim_requires_strength_and_respects_stop(state, ready, stop, expected, remaining):
    p, stock = setup()
    stock.data["scale_in_ready"][1] = ready
    p.stop = stop
    rule = ProgressiveExit("smaller")
    rule.review_close(p, stock, 1, 1, replace(fixed_policy(), state=state), TrancheConfig())
    assert p.sell_reason == expected
    assert p.sell_to == remaining


def test_second_trim_keeps_half_of_original_units_after_regime_changes():
    p, stock = setup()
    policy = replace(fixed_policy(), state="balanced")
    rule = ProgressiveExit("smaller")
    rule.review_close(p, stock, 1, 1, policy, TrancheConfig())
    p.inventory.sell(200, 21200, stock.times[1].date())
    p.sell_to = None
    stock.data["adjusted_close"][1] = 110.
    stock.data["adjusted_high"][1] = 111.
    stock.data["scale_in_ready"][1] = False
    rule.review_close(p, stock, 1, 2, replace(policy, state="defensive"), TrancheConfig())
    assert p.sell_reason == "tranche_profit_2"
    assert p.sell_to == 500
    assert p.exit_weights == RUNNER_WEIGHTS


def test_pivot_needs_a_closed_recovery_and_uses_adjusted_price_across_days():
    _, stock = setup()
    d = stock.data
    d["scale"][1] = 2.
    for field in ("low", "high", "close"):
        d["swing_" + field][1] /= 2
    d["swing_low"][0, 6:] = 98.
    d["swing_high"][0, 6:] = 105.
    d["swing_close"][1, 1] = 52.5
    prior, today = [str(day.date()) for day in stock.times]
    assert confirmed_floor(stock, 1, prior) is None
    d["swing_close"][1, 1] = 53.
    assert confirmed_floor(stock, 1, prior) == 98.
    assert confirmed_floor(stock, 1, today) is None
    d["swing_volume"][0, 7] = 0
    assert confirmed_floor(stock, 1, prior) is None


def test_pivot_switch_waits_for_an_actual_profit_sale_and_never_lowers_stop():
    rule = ProgressiveExit("runner", support=True, pivot_runner=True)
    p, stock = setup()
    p.exit_weights = RUNNER_WEIGHTS
    stock.data["swing_low"][1, 4:] = [102., 102., 103., 103.]
    policy = replace(fixed_policy(), state="balanced")

    def review():
        rule(p, stock, 1, 1, policy, stock.times[0], TrancheConfig(), {})

    review()
    assert p.stop == pytest.approx(101.9)
    p.fills.append(dict(side="sell", reason="tranche_profit_1", time=stock.times[1].isoformat()))
    stock.data["swing_low"][1, 4:] = [104., 104., 105., 105.]
    review()
    assert p.stop == pytest.approx(101.9)
