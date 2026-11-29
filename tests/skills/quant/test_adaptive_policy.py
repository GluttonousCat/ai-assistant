from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from skills.quant.adaptive_policy import fixed_policy, session_policies


def inputs(prices, *, timing="prior"):
    days = pd.bdate_range("2026-01-05", periods=len(prices))
    market = pd.DataFrame({"trade_date": days, "close": prices})
    dates = pd.Series(days, index=days)
    evidence = pd.DataFrame(
        {
            "sentiment_date": dates.shift() if timing == "prior" else dates,
            "sentiment_score": 10.0,
            "risk_off": False,
        },
        index=days,
    )
    if timing == "prior":
        evidence["risk_off"] = evidence.risk_off.astype("boolean")
        evidence.loc[days[0], ["sentiment_score", "risk_off"]] = pd.NA
    return market, evidence, days


@pytest.mark.parametrize("version,regime", [("v3", "strong"), ("v4", "trend_up")])
def test_direction_sentiment_and_next_open_parameters(version, regime):
    market, evidence, days = inputs(np.arange(100, 150))
    evidence.loc[days[-3:], "sentiment_score"] = [7, 4, 1]
    evidence.loc[days[-1], "risk_off"] = True
    plans = session_policies(market, evidence, days, version)
    full, balanced, protect, halt = [plans[d] for d in days[-4:]]
    assert full.regime == regime and full.observed_date == days[-5].date().isoformat()
    assert full.entry_weights == (0.5, 0.3, 0.2) and full.exit_weights == (
        0.4,
        0.4,
        0.2,
    )
    assert balanced.entry_weights == (0.4, 0.4, 0.2) and balanced.exit_weights == (
        0.5,
        0.3,
        0.2,
    )
    assert [p.exposure_cap for p in (full, balanced, protect, halt)] == [
        0.9,
        0.55,
        0.15,
        0.0,
    ]
    assert balanced.protect_at_pct < full.protect_at_pct
    assert balanced.take_profit_pct[0] < full.take_profit_pct[0]
    assert 0 < balanced.max_entry_risk_pct < full.max_entry_risk_pct == 4.0
    assert (
        not protect.allow_add
        and not protect.risk_multiplier
        and not halt.risk_multiplier
    )
    assert (
        fixed_policy().entry_weights
        == fixed_policy().exit_weights
        == full.entry_weights
    )


def test_range_flat_and_choppy_drift_differ_from_directional_tape():
    paths = [
        (200 - np.arange(50), "weak", "trend_down", "defensive"),
        (100 + np.zeros(50), "neutral", "range", "balanced"),
        (
            100 + np.arange(50) * 0.1 + np.resize([-2, 2], 50),
            "strong",
            "range",
            "balanced",
        ),
    ]
    for prices, old_regime, new_regime, state in paths:
        market, evidence, days = inputs(prices, timing="after-close")
        v3 = session_policies(market, evidence, days, "v3", "after-close")[days[-1]]
        v4 = session_policies(market, evidence, days, "v4", "after-close")[days[-1]]
        assert (v3.regime, v4.regime, v4.state) == (old_regime, new_regime, state)
        if new_regime == "trend_down":
            assert (
                not v4.allow_add and v4.risk_multiplier > 0 and v4.exposure_cap == 0.25
            )
            evidence.loc[days[-1], "sentiment_score"] = 7
            defense = session_policies(market, evidence, days, "v4", "after-close")[
                days[-1]
            ]
            assert defense.state == "protect" and defense.exposure_cap < v4.exposure_cap


@pytest.mark.parametrize("timing", ["prior", "after-close"])
def test_no_future_information_under_either_observation_clock(timing):
    market, evidence, days = inputs(100 + np.arange(60), timing=timing)
    market.loc[49:, "close"] -= 20
    evidence.loc[days[50], ["sentiment_score", "risk_off"]] = [3, True]
    complete = session_policies(market, evidence, days, "v4", timing)
    prefix = session_policies(
        market.iloc[:50], evidence.iloc[:50], days[:50], "v4", timing
    )
    assert list(prefix.values()) == [complete[d] for d in days[:50]]
    assert complete[days[49]].regime == ("trend_up" if timing == "prior" else "range")
    assert complete[days[50]].state == "halt"


def test_missing_or_misaligned_sources_and_known_shock():
    market, evidence, days = inputs(np.arange(100, 150))
    market = market.drop(index=45)
    evidence.loc[days[47], "sentiment_score"] = np.nan
    evidence.loc[days[47], "risk_off"] = True
    plans = session_policies(market, evidence, days, "v4")
    missing = plans[days[46]]
    assert (
        missing.state == "unknown"
        and missing.exposure_cap == 1
        and not missing.risk_multiplier
    )
    assert plans[days[47]].state == "halt"
    evidence.loc[days[44], "sentiment_date"] = days[44]
    with pytest.raises(ValueError, match="wrong exchange session"):
        session_policies(market, evidence, days, "v3")
    evidence.loc[days[44], "sentiment_date"] = pd.NaT
    with pytest.raises(ValueError, match="Undated"):
        session_policies(market, evidence, days, "v3")


def test_cycle_only_changes_new_risk_after_a_majority_of_closed_sessions():
    market, evidence, days = inputs(np.arange(100, 150), timing="after-close")
    evidence.loc[days[-5:], "sentiment_score"] = [4, 4, 4, 7, 10]
    plans = session_policies(market, evidence, days, "v4", "after-close", sentiment_context=True)
    high, first_low, week_low = (plans[day] for day in days[[-6, -5, -1]])
    assert first_low == replace(high, observed_date=first_low.observed_date)
    assert week_low == replace(high, risk_multiplier=.35, observed_date=week_low.observed_date)
    prefix = session_policies(market.iloc[:-2], evidence.iloc[:-2], days[:-2], "v4", "after-close",
                              sentiment_context=True)
    assert all(plans[day] == value for day, value in prefix.items())


def test_context_policy_keeps_systemic_halt_and_missing_session_distinct():
    market, evidence, days = inputs(np.arange(150, 100, -1), timing="after-close")
    evidence.loc[days[-9:], "sentiment_score"] = 7
    evidence.loc[days[-3], ["risk_off", "sentiment_score"]] = [True, np.nan]
    plans = session_policies(market, evidence, days, "v4", "after-close", sentiment_context=True)
    weak = plans[days[-4]]
    assert weak.state == "defensive" and not weak.allow_add
    assert weak.risk_multiplier == pytest.approx(.35 * .70)
    assert plans[days[-3]].state == "halt" and plans[days[-3]].exposure_cap == 0
    assert plans[days[-1]].state == "unknown" and plans[days[-1]].risk_multiplier == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"risk_multiplier": np.nan},
        {"exposure_cap": 1.1},
        {"max_entry_risk_pct": 10.01},
        {"exit_weights": (0.4, 0.4, 0.3)},
        {"take_profit_pct": (7.0, 5.0)},
    ],
)
def test_policy_enforces_risk_limits(bad):
    with pytest.raises(ValueError):
        replace(fixed_policy(), **bad)
