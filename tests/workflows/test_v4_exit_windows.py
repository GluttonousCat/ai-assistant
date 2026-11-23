from dataclasses import replace

import pandas as pd

from skills.quant.adaptive_policy import fixed_policy
from workflows.quant.inputs.v4_context import V4Context
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.volume_trend_30f import PLAN


def test_exit_windows_preserve_opening_risk_and_weak_market_terms():
    days = pd.bdate_range("2026-01-05", periods=2)
    base = fixed_policy()
    tradable = replace(base, state="balanced", regime="range")
    defensive = replace(
        base,
        state="defensive",
        regime="trend_down",
        allow_add=False,
        risk_multiplier=0.35,
    )
    ctx = V4Context(
        days + pd.Timedelta(hours=15),
        dict(zip(days, (tradable, defensive))),
        frozenset(),
    )
    tuned, plan = exit_terms(ctx, "protect_runner", PLAN)
    assert tuned.policies[days[0]] == replace(
        tradable, take_profit_pct=(5, 10), protect_at_pct=2.5
    )
    assert tuned.policies[days[1]] is defensive
    assert plan.base == replace(PLAN.base, min_trend_holding_bars=5)
    assert ctx.policies[days[0]] is tradable
