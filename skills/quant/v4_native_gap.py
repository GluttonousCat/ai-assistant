"""Rank early hourly gap recovery with known demand, structural risk and peer breadth."""

import numpy as np
import pandas as pd

from skills.quant.v4_sector_signal import sector_research
from skills.quant.v4_signal_search import SignalRule


def gap_rules():
    names = (
        "gap_balance",
        "gap_defended",
        "gap_sector",
        "gap_deep",
        "gap_moderate",
        "gap_tight",
        "gap_recovery_pair",
        "spring_control",
    )
    return [
        SignalRule(source="combined", gate=gate, ranking=name, daily_limit=limit)
        for name in names
        for gate in ("v2", "v4")
        for limit in (None, 2)
    ]


def _unit(value, low, high):
    return ((value - low) / (high - low)).clip(0, 1)


def gap_scores(book, members, calendar):
    _, e = sector_research(book, members, calendar)
    f = book.rows
    gap = f["native_pattern"].eq("gap_recovery")
    spring = f.spring.fillna(False) & f.family.eq("base_rebound")
    keep = gap | spring
    e = e.loc[keep].copy()
    e["native_gap"] = gap.loc[keep]
    e["held_gap_fraction"] = np.nan
    e["retained_gap_fraction"] = np.nan
    dates = pd.DatetimeIndex(calendar).normalize()
    for stock_no, group in e.groupby("stock", sort=False):
        stock = book.series[stock_no]
        ds = stock.times.normalize()
        i = ds.get_indexer(group.day)
        if (i < 0).any():
            raise ValueError("Gap evidence lacks a matching daily bar")
        p = stock.data["adjusted_close"]
        previous = p[np.maximum(0, i - 1)]
        consecutive = (i > 0) & (
            dates.get_indexer(ds[i]) - dates.get_indexer(ds[np.maximum(0, i - 1)]) == 1
        )
        distance = stock.data["adjusted_open"][i] - previous
        usable = consecutive & (distance > 0)
        denom = np.where(usable, distance, np.nan)
        e.loc[group.index, "held_gap_fraction"] = (
            stock.data["adjusted_low"][i] - previous
        ) / denom
        e.loc[group.index, "retained_gap_fraction"] = (p[i] - previous) / denom
    stock = f.loc[e.index]
    demand = (
        _unit(stock.effort_60f, 0.75, 1.8)
        + _unit(stock.effort_second_30f, 0.65, 1.6)
        + stock.close_location
    ) / 3
    tight = 1 - _unit(stock.closing_risk_pct, 0.6, 4)
    depth = _unit(-e.prior_drawdown20_pct, 6, 22)
    width = 1 - _unit(abs(e.gap_pct - 2.2), 0, 3.8)
    defended = (
        _unit(e.held_gap_fraction, -0.2, 1) + _unit(e.retained_gap_fraction, 0.7, 2)
    ) / 2
    sector = (e.sector_rank5 + e.sector_breadth5) / 2
    balance = (width + defended + demand + tight + depth + sector) / 6
    eligible = e.native_gap
    defended_score = (
        0.35 * defended + 0.20 * tight + 0.20 * demand + 0.15 * width + 0.10 * depth
    ).where(e.held_gap_fraction >= 0)
    sector_score = (
        0.40 * sector + 0.20 * defended + 0.15 * demand + 0.15 * tight + 0.10 * depth
    ).where(e.sector_breadth5 >= 0.5)
    tight_score = (0.45 * tight + 0.25 * defended + 0.20 * demand + 0.10 * width).where(
        stock.closing_risk_pct <= 2.5
    )
    scores = dict(
        gap_balance=balance,
        gap_defended=defended_score,
        gap_sector=sector_score,
        gap_deep=balance.where(e.prior_drawdown20_pct <= -14),
        gap_moderate=balance.where(
            e.prior_drawdown20_pct.between(-14, -8, inclusive="right")
        ),
        gap_tight=tight_score,
    )
    scores = {k: v.where(eligible) for k, v in scores.items()}
    # The control has no opening-gap prerequisite and uses only factors shared by both setups.
    common = 0.30 * depth + 0.25 * demand + 0.25 * tight + 0.20 * sector
    scores["spring_control"] = common.where(~eligible)
    scores["gap_recovery_pair"] = common.where(
        eligible | (~eligible & (e.prior_drawdown20_pct <= -8))
    )
    return {k: v.reindex(f.index).to_numpy(dtype=float) for k, v in scores.items()}, e
