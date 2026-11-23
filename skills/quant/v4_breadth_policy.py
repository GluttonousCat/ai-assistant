"""Causal market-breadth overlays for staged 60F portfolios."""

from dataclasses import replace

import pandas as pd

from skills.quant.sentiment_cycle import sentiment_cycle


POLICIES = ("v4", "pause", "cycle", "harvest")
FIVE_THREE_TWO = (0.5, 0.3, 0.2)
FOUR_FOUR_TWO = (0.4, 0.4, 0.2)


def breadth_conditions(raw, calendar):
    """Use the share of upside versus downside tail events at each completed close."""
    frame = sentiment_cycle(raw).set_index("trade_date").reindex(calendar)
    up, down = frame.limit_up_count, frame.limit_down_count
    edge = ((up - down) / (up + down).where((up + down) > 0)).where(
        frame.sentiment_score.notna()
    )
    prior = edge.shift()
    valid = edge.notna() & prior.notna()
    weak = (edge.lt(0) & (edge.lt(prior - 0.15) | prior.lt(0))) | (
        frame.sentiment_score.le(7)
        & frame.sentiment_score.lt(frame.sentiment_score.shift())
    )
    strong = (
        edge.ge(0.20)
        & prior.gt(0)
        & frame.sentiment_score.ge(8)
        & frame.hs300_return.gt(0)
    )
    state = pd.Series("mixed", index=frame.index)
    state.loc[strong.fillna(False)] = "confirm"
    state.loc[weak.fillna(False)] = "worsening"
    state.loc[~valid] = "unavailable"
    return state


def adjust_policy(base, condition, mode):
    if mode not in POLICIES:
        raise ValueError(f"Unknown portfolio breadth policy: {mode}")
    if mode == "v4" or base.state in {"halt", "unknown", "protect"}:
        return base
    if condition in {"worsening", "unavailable"}:
        return replace(
            base,
            state="breadth_pause",
            risk_multiplier=0.0,
            allow_add=False,
            exposure_cap=min(base.exposure_cap, 0.25),
            take_profit_pct=(3.0, 5.0),
            protect_at_pct=min(base.protect_at_pct, 2.5),
            exit_weights=FIVE_THREE_TWO,
        )
    if mode == "pause" or condition != "confirm" or base.regime == "trend_down":
        return base
    trend = base.regime == "trend_up"
    if mode == "harvest":
        targets = (5.0, 9.0) if trend else (3.5, 6.0)
    else:
        targets = (7.0, 12.0) if trend else (5.0, 8.0)
    return replace(
        base,
        state="breadth_trend" if trend else "breadth_recovery",
        exposure_cap=0.9 if trend else 0.65,
        risk_multiplier=1.0 if trend else 0.85,
        entry_weights=FIVE_THREE_TWO if trend else FOUR_FOUR_TWO,
        exit_weights=FOUR_FOUR_TWO if trend else FIVE_THREE_TWO,
        take_profit_pct=targets,
        allow_add=True,
        protect_at_pct=min(base.protect_at_pct, targets[0]),
    )


def portfolio_policies(base, conditions, mode):
    return {
        day: adjust_policy(plan, conditions.at[day], mode) for day, plan in base.items()
    }
