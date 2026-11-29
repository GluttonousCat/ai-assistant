"""Price-volume observations on completed hourly candles."""
import numpy as np
import pandas as pd

from skills.trend import family_risk_limit
from skills.trend.wyckoff import sign_of_strength


WATCH_VERSION = 2
_FAMILIES = {
    "低位反转": "base_rebound", "筑底后突破": "base_rebound",
    "放量突破": "trend_pullback", "首次缩量回踩守稳": "trend_pullback",
    "缩量回调再启动": "trend_pullback",
}


def _recovery_watches(f):
    events = {}
    # Keep the observed base alive during the transition between MA regimes.
    base = f.reversal_context.shift(fill_value=False).rolling(8, min_periods=1).max().eq(1)
    episode = (base & ~base.shift(fill_value=False)).cumsum()
    higher_low = f.low.shift().rolling(4).min()
    usable = f.support.gt(0) & f.risk_pct.gt(0) & f.atr.gt(0)
    candidates = (usable & base & f.demand_60f & higher_low.gt(f.floor20 + 0.1 * f.atr)
                  & f.low.ge(higher_low - 1e-8 * f.atr))
    seen = None
    for i in np.flatnonzero(candidates):
        if episode.iat[i] == seen:
            continue
        row = f.iloc[i]
        if sign_of_strength(row.open, row.close, row.high - row.low, row.close_location,
                            row.atr, row.effort_60f, row.ceiling8):
            events[i] = ("筑底后突破", row.ceiling8, {"support_test_low": float(higher_low.iat[i])})
            seen = episode.iat[i]

    quiet = (f.close.lt(f.close.shift() - 1e-8 * f.atr) & f.effort_60f.gt(0)
             & f.effort_60f.lt(1)).to_numpy()
    lows = f.low.to_numpy()
    restart = usable & f.setup.eq("pullback") & f.effort_60f.ge(1) & f.close_location.ge(0.65)
    last_test = None
    for i in np.flatnonzero(restart):
        start = max(0, i - 4)
        tests = np.flatnonzero(quiet[start:i])
        if not len(tests):
            continue
        test = start + tests[-1]
        if test == last_test or lows[test + 1:i + 1].min() < lows[test] - 1e-8 * f.atr.iat[i]:
            continue
        events.setdefault(i, ("缩量回调再启动", lows[test], {
            "pullback_volume_ratio": float(f.effort_60f.iat[test]), "support_test_low": float(lows[test]),
        }))
        last_test = test
    return events


def watch_events(frame, *, max_entry_risk_pct=4.0):
    f = frame
    recoveries = _recovery_watches(f)
    reversal = (f.setup.eq("reversal") & f.risk_ok & f.effort_60f.ge(1)
                & f.close_location.ge(0.7))
    breakout = (f.pullback_context & f.close.gt(f.ceiling8 + 0.1 * f.atr)
                & f.close.gt(f.open + 0.5 * f.atr) & f.effort_60f.ge(2)
                & f.close_location.ge(0.65))
    events = []
    active = None
    last_reversal = -5
    for i, row in enumerate(f.itertuples(index=False)):
        kind = None
        extra = {}
        if breakout.iat[i]:
            kind = "放量突破"
            level = row.ceiling8
            active = (i, level, row.atr, row.effort_60f)
        elif active:
            start, level, atr, effort = active
            if i - start > 20 or row.close < level - 0.25 * atr:
                active = None
            elif row.low <= level + 0.35 * atr:
                active = None
                if (row.close >= level and row.close >= row.open and row.close_location >= 0.6
                        and row.effort_60f < min(1.1, effort)):
                    kind = "首次缩量回踩守稳"
        if kind is None and reversal.iat[i] and i - last_reversal > 4:
            kind, level = "低位反转", row.support
        if reversal.iat[i]:
            last_reversal = i
        if kind is None and i in recoveries:
            kind, level, extra = recoveries[i]
        if kind:
            limit = family_risk_limit(max_entry_risk_pct, _FAMILIES[kind])
            events.append(dict(label=kind, at=pd.Timestamp(row.bar_end).isoformat(),
                               level=float(level), volume_ratio=float(row.effort_60f),
                               risk_pct=float(row.risk_pct), support=float(row.support),
                               max_entry_risk_pct=limit,
                               within_risk=bool(row.support > 0 and 0 < row.risk_pct <= limit), **extra))
    return events
