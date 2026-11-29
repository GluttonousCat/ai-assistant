"""Native half-hour evidence for a specific completed hourly observation."""

import math

import pandas as pd

from skills.trend.volume_trend import _half_evidence
from skills.trend.wyckoff import features
from tools.market.trend_data import adjust_prices


def _measure_pairs(hour, half, end):
    bars, issue = adjust_prices(hour.loc[pd.to_datetime(hour.bar_end).le(end)])
    times = pd.to_datetime(half.bar_end, errors="coerce")
    halves = half.assign(bar_end=times).loc[times.le(end)]
    if issue or halves.empty:
        return pd.DataFrame(), set()
    timestamps = set(halves.bar_end)
    halves = halves.drop_duplicates("bar_end", keep=False)
    factor = pd.to_numeric(halves.adj_factor, errors="coerce")
    ratio = factor.where(factor.gt(0)) / float(bars.adj_factor.iloc[-1])
    prices = ["open", "high", "low", "close"]
    halves[prices] = halves[prices].apply(pd.to_numeric, errors="coerce").mul(ratio, axis=0)
    halves["volume"] = pd.to_numeric(halves.volume, errors="coerce")
    frame = features(bars)
    _half_evidence(frame, halves)
    return frame.set_index("bar_end"), timestamps


def _assessment(at, frame, timestamps):
    result = dict(status="missing_pair", bar_end=at.isoformat(), effort_first_30f=None, effort_second_30f=None)
    if at not in frame.index or at not in timestamps or at - pd.Timedelta(minutes=30) not in timestamps:
        return result
    bar = frame.loc[at]
    if not bar.pair_valid:
        return dict(result, status="pair_mismatch")
    for key in ("effort_first_30f", "effort_second_30f"):
        if math.isfinite(bar[key]):
            result[key] = float(bar[key])
    if None in (result["effort_first_30f"], result["effort_second_30f"]) or not math.isfinite(bar.atr):
        return dict(result, status="insufficient_history")
    result["status"] = bar.half_pattern or ("supply_pressure" if bar.late_supply_pressure else "unconfirmed")
    return result


def attach_half_hour_evidence(hour, half, cutoff, targets):
    """Attach evidence to each trigger at its own close, in the same adjustment basis."""
    targets = [(pd.Timestamp(at), row) for at, row in targets]
    if not targets:
        return
    end = max(at for at, _ in targets)
    if end > pd.Timestamp(cutoff):
        raise ValueError("Half-hour confirmation cannot follow the observation cutoff")
    frame, timestamps = pd.DataFrame(), set()
    if not hour.empty and not half.empty:
        frame, timestamps = _measure_pairs(hour, half, end)
    observations = {at: _assessment(at, frame, timestamps) for at in {at for at, _ in targets}}
    for at, row in targets:
        row["confirmation_30f"] = observations[at]
