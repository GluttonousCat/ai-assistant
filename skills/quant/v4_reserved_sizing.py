"""Bounded sizing changes for constructive closes in V4 range regimes."""

from collections import defaultdict
from dataclasses import replace

from skills.quant.v4_breadth_policy import FOUR_FOUR_TWO, FIVE_THREE_TWO


MODES = (
    "original",
    "confirmed_85",
    "confirmed_full",
    "tiered",
    "either_full",
    "all_85",
    "all_full",
    "all_full_442",
    "shape_only",
)


def leader_sessions(stocks):
    by_day = defaultdict(list)
    for stock in stocks:
        for sig in stock.signals:
            if sig["preferred"]:
                day = stock.times[sig["i"]].normalize()
                by_day[day].append("leaders" in sig["evidence"]["confirming_lanes"])
    return frozenset(d for d, votes in by_day.items() if all(votes))


def close_sizing(plan, breadth, all_leaders, mode):
    if mode not in MODES:
        raise ValueError("Unknown reservation sizing rule")
    if (
        mode == "original"
        or plan.regime != "range"
        or plan.state != "balanced"
        or not plan.allow_add
        or plan.risk_multiplier != 0.70
        or breadth in {"worsening", "unavailable"}
    ):
        return plan
    market = breadth == "confirm"
    any_confirmation = market or all_leaders
    both = market and all_leaders
    if mode == "all_85" or (mode == "confirmed_85" and any_confirmation):
        size, weights = 0.85, FOUR_FOUR_TWO
    elif mode == "all_full" or (mode == "confirmed_full" and both):
        size, weights = 1.0, FIVE_THREE_TWO
    elif mode == "all_full_442":
        size, weights = 1.0, FOUR_FOUR_TWO
    elif mode == "shape_only" and any_confirmation:
        size, weights = 0.70, FIVE_THREE_TWO
    elif mode == "tiered" and any_confirmation:
        size, weights = (1.0, FIVE_THREE_TWO) if both else (0.85, FOUR_FOUR_TWO)
    elif mode == "either_full" and any_confirmation:
        size, weights = 1.0, FIVE_THREE_TWO if both else FOUR_FOUR_TWO
    else:
        return plan
    return replace(plan, risk_multiplier=size, entry_weights=weights)
