"""First demand breakout after an existing 60F reversal and a quiet retest."""

import math

import numpy as np
import pandas as pd

from skills.trend.wyckoff import same_slot_effort, sign_of_strength


_SLOTS = ("10:30", "11:30", "14:00", "15:00")
_FIELDS = {
    "bar_end", "open", "high", "low", "close", "volume", "atr", "ma13", "ma21",
    "reversal_start", "reversal_age", "reversal_floor", "reversal_gain_atr",
}


def _confirmation(frame, effort, start, index, cfg):
    bar = frame.iloc[index]
    prior = frame.iloc[index - 8:index]
    atr = float(prior.atr.iloc[-1])
    floor = float(bar.reversal_floor)
    values = (atr, bar.atr, floor, bar.open, bar.high, bar.low, bar.close,
              bar.ma13, bar.ma21, effort.iloc[index], bar.reversal_gain_atr)
    if not all(math.isfinite(v) for v in values) or min(atr, bar.atr, floor, bar.low) <= 0:
        return None
    spread = bar.high - bar.low
    if spread <= 0 or not bar.low <= bar.open < bar.close <= bar.high:
        return None
    location = (bar.close - bar.low) / spread
    body = (bar.close - bar.open) / atr
    level = float(prior.high.max(skipna=False))
    if (not 0 < bar.reversal_gain_atr <= 3 or body < 0.5
            or bar.close - bar.ma13 > cfg.max_extension_atr * bar.atr
            or bar.close - bar.ma21 > 2 * bar.atr
            or not sign_of_strength(bar.open, bar.close, spread, location, atr,
                                    effort.iloc[index], level)):
        return None
    begin = max(start + 1, index - 4)
    quiet = frame.iloc[begin:index]
    widths = (quiet.high - quiet.low).to_numpy()
    supply = effort.iloc[begin:index].to_numpy()
    if (not np.isfinite(widths).all() or not np.isfinite(supply).all()
            or np.any(widths < 0) or np.any(supply <= 0)
            or widths.mean() > atr or quiet.high.max() - quiet.low.min() > 2 * atr
            or supply.mean() > 0.8):
        return None
    stop = min(floor - 0.15 * bar.atr, bar.close - cfg.stop_atr * bar.atr)
    if stop <= 0 or stop >= bar.close:
        return None
    risk = float((bar.close - stop) / bar.close * 100)
    return {
        "confirmed_at": bar.bar_end.isoformat(), "origin": bar.reversal_start.isoformat(),
        "level": level, "close": float(bar.close), "stop_price": float(stop),
        "risk_pct": risk, "within_risk": risk <= cfg.max_risk_pct,
        "slot_volume_ratio": float(effort.iloc[index]), "body_atr": float(body),
        "close_location": float(location),
    }


def confirmation_today(evaluated, cfg):
    """Replay only eligible origins and keep the first confirmation's price evidence."""
    if (evaluated.empty or not cfg.fresh_reversal or not _FIELDS.issubset(evaluated)
            or not pd.api.types.is_datetime64_any_dtype(evaluated.bar_end)):
        return None
    times = evaluated.bar_end
    tail = times.iloc[-5:]
    if tail.isna().any() or not tail.is_monotonic_increasing or not tail.is_unique:
        return None
    day = tail.iloc[-1].normalize()
    today = tail[tail >= day]
    if tuple(today.dt.strftime("%H:%M")) != _SLOTS[:len(today)]:
        return None
    first = len(evaluated) - len(today)
    ages = evaluated.reversal_age.iloc[first:]
    eligible = ages.between(4, 12) & evaluated.reversal_start.iloc[first:].notna()
    if not eligible.any():
        return None
    effort = same_slot_effort(evaluated)
    seen = set()
    for offset in np.flatnonzero(eligible.to_numpy()):
        at = first + int(offset)
        start = at - int(ages.iloc[offset]) + 1
        origin = evaluated.reversal_start.iloc[at]
        if start in seen or start < 0 or times.iloc[start] != origin:
            continue
        seen.add(start)
        # Include earlier sessions so the same structure cannot break out twice.
        for index in range(max(8, start + 3), min(len(evaluated), start + 12)):
            if evaluated.reversal_start.iloc[index] != origin:
                break
            hit = _confirmation(evaluated, effort, start, index, cfg)
            if hit is None:
                continue
            if index < first:
                break
            later = evaluated.iloc[index + 1:]
            last_close = evaluated.close.iloc[-1]
            if not np.isfinite(later.close).all() or not math.isfinite(last_close):
                return None
            eps = 1e-8 * evaluated.atr.iloc[index]
            failed = (later.close.lt(hit["level"] - eps).any()
                      or later.reversal_start.ne(origin).any())
            return {**hit, "state": "failed" if failed else "holding" if len(later) else "confirmed",
                    "last_close": float(last_close)}
    return None
