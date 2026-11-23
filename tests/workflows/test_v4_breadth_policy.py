from dataclasses import asdict, replace

import pandas as pd

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.v4_breadth_policy import adjust_policy, breadth_conditions
from tests.skills.quant.test_sentiment_cycle import daily
from workflows.quant.studies.v4_breadth_policy import RULES, choose_prefix


def test_breadth_is_known_by_the_close_and_gaps_break_confirmation():
    frame = daily()
    days = pd.DatetimeIndex(frame.trade_date)
    frame["limit_up_count"] = [30, 32, 35, 6, 6, 36, 32, 30]
    frame["limit_down_count"] = 12
    frame["hs300_return"] = 0.01
    states = breadth_conditions(frame, days)
    assert states.iloc[1:5].tolist() == ["confirm", "confirm", "worsening", "worsening"]
    short = breadth_conditions(frame.iloc[:4], days[:4])
    pd.testing.assert_series_equal(short, states.iloc[:4])
    with_gap = breadth_conditions(frame.drop(index=6), days)
    assert (with_gap.iloc[6:] == "unavailable").all()


def test_worsening_blocks_buys_while_recovery_preserves_hard_limits():
    plan = replace(fixed_policy(), regime="range", max_entry_risk_pct=3.25)
    pause = adjust_policy(plan, "worsening", "cycle")
    assert (
        pause.risk_multiplier == 0
        and not pause.allow_add
        and pause.exposure_cap <= 0.25
    )
    for regime, first in (("trend_up", 0.5), ("range", 0.4)):
        confirmed = adjust_policy(replace(plan, regime=regime), "confirm", "cycle")
        assert confirmed.entry_weights[0] == first
        assert confirmed.max_entry_risk_pct == 3.25 and confirmed.risk_multiplier <= 1.0
    for state in ("protect", "halt", "unknown"):
        blocked = replace(plan, state=state, risk_multiplier=0)
        assert adjust_policy(blocked, "confirm", "harvest") == blocked


def test_prefix_choice_uses_only_mature_information():
    baseline = dict(
        rule=asdict(RULES[0]),
        policy="v4",
        prefix=dict(closed=12, return_pct=2, drawdown_pct=2),
    )
    second = dict(
        rule=asdict(RULES[1]),
        policy="cycle",
        prefix=dict(closed=12, return_pct=3, drawdown_pct=3),
    )
    assert choose_prefix([baseline, second]) is second
    second["metrics"] = dict(total_return_pct=-200)
    assert choose_prefix([baseline, second]) is second
    second["prefix"]["closed"] = 11
    assert choose_prefix([baseline, second]) is baseline
