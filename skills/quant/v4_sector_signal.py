"""Close-of-day industry breadth and hourly demand for next-open V4 research.

Industry and membership come from the fixed 2026-11-20 snapshot. Earlier dates
are a retrospective universe study, not a point-in-time industry reconstruction.
"""

import numpy as np
import pandas as pd


def sector_grid():
    """Prespecified economic hypotheses, evaluated with both existing market gates."""
    profiles = (
        ("sector_leadership", "both"),
        ("sector_rotation", "both"),
        ("sector_gap_hold", "both"),
        ("sector_pullback", "trend_pullback"),
        ("sector_spring", "base_rebound"),
    )
    return [
        dict(source=source, gate=gate, ranking=ranking, family=family)
        for ranking, family in profiles
        for source in ("native", "combined")
        for gate in ("v2", "v4")
    ]


def _daily_prices(series, days):
    fields = ("open", "high", "low", "close")
    shape = (len(days), len(series))
    values = {k: np.full(shape, np.nan) for k in fields}
    for j, stock in enumerate(series):
        dates = stock.times.normalize()
        if dates.has_duplicates or not dates.is_monotonic_increasing:
            raise ValueError(f"Invalid daily bars for {stock.code}")
        rows = days.get_indexer(dates)
        keep = rows >= 0
        for k in fields:
            values[k][rows[keep], j] = stock.data["adjusted_" + k][keep]
    return {k: pd.DataFrame(v, index=days) for k, v in values.items()}


def _sector_metrics(close, groups, returns):
    median, breadth, counts = {}, {}, {}
    for label, stocks in groups.items():
        observed = close.iloc[:, stocks].notna().sum(axis=1)
        r = returns.iloc[:, stocks]
        count = r.count(axis=1)
        eligible = (count >= 5) & (count >= 0.6 * observed)
        median[label] = r.median(axis=1).where(eligible)
        breadth[label] = r.gt(0).sum(axis=1).div(count.where(eligible))
        counts[label] = count
    return tuple(
        pd.DataFrame(data, index=close.index) for data in (median, breadth, counts)
    )


def _scale(value, low, high):
    return ((value - low) / (high - low)).clip(0, 1)


def sector_research(book, members, calendar):
    """Return signal-aligned score arrays and same-close evidence for this universe."""
    days = pd.DatetimeIndex(calendar).normalize()
    if days.has_duplicates or not days.is_monotonic_increasing or days.empty:
        raise ValueError("Expected a nonempty, unique, ordered exchange calendar")
    labels = {}
    for member in members:
        code = member["ts_code"]
        if code in labels:
            raise ValueError(f"Duplicate sector membership: {code}")
        label = str(member.get("industry") or "").strip()
        labels[code] = None if label in {"", "未分类", "未知", "其他未分类"} else label
    codes = [stock.code for stock in book.series]
    if len(codes) != len(set(codes)) or set(codes).difference(labels):
        raise ValueError("Stock codes must uniquely match frozen membership")
    groups = {}
    for j, code in enumerate(codes):
        if labels[code]:
            groups.setdefault(labels[code], []).append(j)
    rows = book.rows
    e = rows[["stock", "code", "trigger", "day"]].copy()
    e["industry"] = e.code.map(labels)
    stock = e.stock.to_numpy(dtype=int)
    row = days.get_indexer(pd.DatetimeIndex(e.day).normalize())
    if np.any(row < 0) or not np.array_equal(
        np.asarray(codes)[stock], e.code.to_numpy()
    ):
        raise ValueError(
            "Candidate rows must match research dates and stock identities"
        )
    prices = _daily_prices(book.series, days)
    close = prices["close"]
    group_numbers = {key: j for j, key in enumerate(groups)}
    sector = e.industry.map(group_numbers).fillna(-1).to_numpy(dtype=int)

    def lookup(frame):
        out = np.full(len(e), np.nan)
        valid = sector >= 0
        out[valid] = frame.to_numpy()[row[valid], sector[valid]]
        return out

    for horizon in (5, 20):
        returns = 100 * (close / close.shift(horizon) - 1)
        median, breadth, counts = _sector_metrics(close, groups, returns)
        e[f"sector_count{horizon}"] = lookup(counts)
        e[f"sector_median{horizon}"] = lookup(median)
        e[f"sector_breadth{horizon}"] = lookup(breadth)
        e[f"sector_rank{horizon}"] = lookup(
            (median.rank(axis=1, pct=True) + breadth.rank(axis=1, pct=True)) * 0.5
        )
        e[f"peer_excess{horizon}"] = (
            returns.to_numpy()[row, stock] - e[f"sector_median{horizon}"]
        )

    previous_close = close.shift()
    prior_peak = prices["high"].shift().rolling(20).max()
    e["prior_drawdown20_pct"] = (100 * (previous_close / prior_peak - 1)).to_numpy()[
        row, stock
    ]
    e["gap_pct"] = (100 * (prices["open"] / previous_close - 1)).to_numpy()[row, stock]
    e["intraday_gain_pct"] = (100 * (close / prices["open"] - 1)).to_numpy()[row, stock]
    spread = prices["high"] - prices["low"]
    e["daily_close_location"] = (
        (close - prices["low"]) / spread.where(spread > 0)
    ).to_numpy()[row, stock]

    r5, r20 = e.sector_rank5, e.sector_rank20
    demand = (rows.close_location + _scale(rows.effort_60f, 0.7, 1.8)) / 2
    excess = _scale(e.peer_excess5, -3, 6)
    leadership = (0.35 * r20 + 0.25 * r5 + 0.25 * excess + 0.15 * demand).where(
        e.sector_breadth20 >= 0.50
    )
    rotation = (
        0.35 * r5 + 0.30 * _scale(r5 - r20, -0.10, 0.45) + 0.20 * excess + 0.15 * demand
    ).where((e.sector_breadth5 >= 0.50) & (e.sector_median5 > e.sector_median20 / 4))
    pullback = (
        0.35 * r20
        + 0.20 * r5
        + 0.25 * (1 - _scale(rows.compression, 0.55, 1.25))
        + 0.20 * demand
    ).where((e.sector_median20 > 0) & e.prior_drawdown20_pct.between(-18, -2))
    spring = (
        0.35 * r5
        + 0.25 * _scale(-e.peer_excess20, 0, 12)
        + 0.20 * excess
        + 0.20 * demand
    ).where((e.sector_breadth5 >= 0.50) & (e.prior_drawdown20_pct <= -5))
    gap = (
        0.30 * r5 + 0.20 * r20 + 0.25 * e.daily_close_location + 0.25 * demand
    ).where(
        e.gap_pct.between(0.5, 5)
        & (e.intraday_gain_pct >= 0)
        & (e.daily_close_location >= 0.60)
    )
    profiles = dict(
        sector_leadership=leadership,
        sector_rotation=rotation,
        sector_pullback=pullback,
        sector_spring=spring,
        sector_gap_hold=gap,
    )
    return {key: value.to_numpy(dtype=float) for key, value in profiles.items()}, e
