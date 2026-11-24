"""Measure completed five-session outcomes before ranking another hourly setup."""
from collections import defaultdict
from dataclasses import replace

import numpy as np
import pandas as pd

from skills.quant.v4_bid_curve import declare_limits


def rank_matured(series, ctx, plan, curve):
    days = ctx.clock.normalize()
    outcomes = defaultdict(list)
    for stock in declare_limits(series, ctx.policies, curve):
        d = stock.data
        steps = ctx.clock.get_indexer(stock.times)
        for sig in stock.signals:
            i = sig["i"]
            end = i + 5
            if end >= len(steps) or steps[end] != steps[i] + 5:
                continue
            policy = ctx.policies[days[steps[i]]]
            raw = d["open"][i+1] * (1 + plan.base.slippage)
            fill = raw * d["scale"][i+1]
            distance = fill - sig["stop"]
            limit = sig["evidence"].get("declared_auction_limit")
            if (policy.risk_multiplier <= 0 or not 0 < distance / fill <= policy.max_entry_risk_pct / 100
                    or not d["down_limit"][i+1] <= raw < d["up_limit"][i+1]
                    or (limit is not None and (raw >= limit or d["scale"][i] != d["scale"][i+1]))):
                continue
            closes = d["adjusted_close"][i+1:end+1]
            if np.isfinite(closes).all() and np.all(d["volume"][i+1:end+1] > 0):
                # Closing mark in initial risk units, winsorized before pooling.
                result = np.clip((closes[-1] - fill) / distance, -1, 2)
                outcomes[(days[steps[end]], sig["family"])].append(result)
    if not outcomes:
        return series
    daily = pd.Series({key: np.mean(values) for key, values in outcomes.items()}).unstack().reindex(days)
    score = daily.rolling(20, min_periods=5).mean().shift()
    ranked = []
    for stock in series:
        signals = []
        for sig in stock.signals:
            recent = score.loc[stock.times[sig["i"]].normalize()]
            value = recent.get(sig["family"], np.nan)
            if recent.count() >= 2 and np.isfinite(value):
                if value <= 0 and recent.max() <= 0:
                    continue
                # Keep official ordering inside each family.
                if value == recent.max() and value > 0:
                    sig = {**sig, "score": 1 / (1 + abs(sig["score"])), "evidence": {
                        **sig["evidence"], "matured_return_r": value,
                    }}
            signals.append(sig)
        if signals:
            ranked.append(replace(stock, signals=signals))
    return ranked
