"""Merge independently qualified rebound and trend orders before allocating shared cash."""

from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import combinations

from skills.quant.v4_signal_search import SignalRule


LANES = {
    "sector": SignalRule("combined", "v2", "sector_leadership", daily_limit=2),
    "gap": SignalRule("combined", "v4", "gap_deep"),
    "peer": SignalRule("combined", "v2", "peer_10_10_relative"),
    "leaders": SignalRule(
        "combined", "v2", "sector_focus_quiet_leader_80", daily_limit=2
    ),
    "steps": SignalRule("staircase", "v4", "quiet_strength", daily_limit=2),
}


@dataclass(frozen=True)
class Mix:
    lanes: tuple
    bids: str = "sector_only"
    priority: str = "round_robin"


def mix_grid():
    grid = []
    for n in range(1, len(LANES) + 1):
        for lanes in combinations(LANES, n):
            methods = (
                ("round_robin",)
                if n == 1
                else ("round_robin", "agreement", "reversal_first")
            )
            for bids in ("uncapped", "sector_only", "trend_bids", "market_bid"):
                for priority in methods:
                    grid.append(Mix(lanes, bids, priority))
    return grid


def lane_orders(book, rule):
    indexes, scores = book.select(rule)
    f = (
        book.rows.loc[indexes, ["day", "code"]]
        .assign(score=scores[indexes])
        .sort_values(["day", "score", "code"], ascending=[True, False, True])
    )
    rank = f.groupby("day", sort=False).cumcount().to_numpy()
    return [
        (day, code, int(pos), book.original[i])
        for (i, day, code), pos in zip(
            f[["day", "code"]].itertuples(name=None), rank, strict=True
        )
    ]


def mixed_signals(series, lanes, spec):
    candidates = defaultdict(list)
    for name in spec.lanes:
        for day, code, rank, signal in lanes[name]:
            candidates[day, code].append((rank, spec.lanes.index(name), name, signal))
    selected = defaultdict(list)
    for (_, code), options in candidates.items():
        rank, order, lane, signal = min(options, key=lambda x: x[:2])
        bid = (
            spec.bids == "market_bid"
            or (spec.bids == "sector_only" and lane == "sector")
            or (spec.bids == "trend_bids" and lane != "gap")
        )
        bonus = 0.0
        if spec.priority == "agreement":
            bonus = min(2, len(options) - 1)
        elif spec.priority == "reversal_first" and lane == "gap":
            bonus = 1
        # Fixed lane order resolves ties across otherwise independent rankings.
        score = bonus - rank - order / (len(LANES) + 1)
        e = {
            **signal["evidence"],
            "opportunity_lane": lane,
            "confirming_lanes": [v[2] for v in options],
            "opening_bid_mode": "market_bid" if bid else "uncapped",
        }
        selected[code].append({**signal, "score": score, "evidence": e})
    return [replace(s, signals=selected[s.code]) for s in series if s.code in selected]
