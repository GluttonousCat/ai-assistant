"""Estimate order feasibility from the stock's previous opening auctions."""

from dataclasses import dataclass, replace
import numpy as np

from skills.quant.v4_opening_bids import price_ceiling


@dataclass(frozen=True)
class BidFilter:
    threshold: float
    edge: float | None
    ranking: str


def bid_filters():
    return [
        BidFilter(0, None, "original"),
        *(
            BidFilter(prob, edge, rank)
            for prob in (0.18, 0.32, 0.48)
            for edge in (None, -0.25, 0, 0.25)
            for rank in ("probability", "edge", "balanced")
        ),
    ]


def history_estimate(stock, signal, policy, slip, steps):
    i = signal["i"]
    d = stock.data
    close = d["adjusted_close"]
    raw_cap = price_ceiling(
        close[i],
        signal["stop"],
        d["scale"][i],
        signal["evidence"]["opening_bid_mode"],
        policy,
    )
    lower = signal["stop"] / (close[i] * (1 + slip)) - 1
    upper = (
        signal["stop"] / ((1 - policy.max_entry_risk_pct / 100) * close[i] * (1 + slip))
        - 1
    )
    if raw_cap is not None:
        upper = min(upper, raw_cap * d["scale"][i] / (close[i] * (1 + slip)) - 1)
    start = max(1, i - 59)
    index = np.arange(start, i + 1, dtype=int)
    index = index[steps[index] == steps[index - 1] + 1]
    if len(index) < 15 or upper <= lower:
        return np.nan, np.nan
    gap = d["adjusted_open"][index] / close[index - 1] - 1
    possible = (gap > lower) & (gap < upper)
    p = (3 + possible.sum()) / (6 + len(index))
    mature = index + 4 <= i
    mature[mature] &= steps[index[mature] + 4] == steps[index[mature]] + 4
    known = index[mature]
    outcomes = np.clip(
        100 * (close[known + 4] / d["adjusted_open"][known] - 1) - 0.21, -8, 8
    )
    earlier = possible[mature]
    edge = outcomes[earlier].sum() / (12 + earlier.sum())
    return float(p), float(edge)


def estimate_orders(series, context, slip):
    result = {}
    for stock in series:
        steps = context.clock.get_indexer(stock.times)
        for s in stock.signals:
            key = (stock.code, s["leg"], s["family"])
            day = stock.times[s["i"]].normalize()
            result[key] = history_estimate(stock, s, context.policies[day], slip, steps)
    return result


def prioritize(series, stats, rule):
    if rule.ranking == "original":
        return series
    selected = []
    for stock in series:
        orders = []
        for signal in stock.signals:
            p, edge = stats[stock.code, signal["leg"], signal["family"]]
            if (
                not np.isfinite(p)
                or p < rule.threshold
                or (rule.edge is not None and edge < rule.edge)
            ):
                continue
            strength = np.clip(edge, -2, 2)
            change = {
                "probability": 2 * p,
                "edge": strength,
                "balanced": p + 0.5 * strength,
            }[rule.ranking]
            orders.append(
                {
                    **signal,
                    "score": signal["score"] + float(change),
                    "evidence": {
                        **signal["evidence"],
                        "prior_fill_fraction": p,
                        "prior_conditional_return": edge,
                    },
                }
            )
        if orders:
            selected.append(replace(stock, signals=orders))
    return selected
