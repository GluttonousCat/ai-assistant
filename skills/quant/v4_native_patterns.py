"""Three native hourly setups, anchored to observed support and paired 30F demand."""

import numpy as np
import pandas as pd

from skills.trend import family_risk_limit

NAMES = ("first_retest", "gap_recovery", "box_breakout")
FIELDS = ("open", "high", "low", "close", "volume")
HOURS = (630, 690, 840, 900)
HALVES = (600, 630, 660, 690, 810, 840, 870, 900)


def _lag(values, n=1):
    result = np.full(values.shape, np.nan)
    result[n:] = values[:-n]
    return result


def _rolling(values, window, method):
    return getattr(pd.DataFrame(values).rolling(window), method)().to_numpy()


def _slot_effort(volume):
    reference = np.full(volume.shape, np.nan)
    for slot in range(4):
        sample = pd.DataFrame(volume[slot::4])
        reference[slot::4] = sample.shift().rolling(10, min_periods=6).median()
    return volume / np.where(reference > 0, reference, np.nan)


def _grid(raw, codes, days, slots, scale):
    times = pd.DatetimeIndex(raw.bar_end)
    day = days.get_indexer(times.normalize())
    slot = pd.Index(slots).get_indexer(times.hour * 60 + times.minute)
    stock = codes.get_indexer(raw.ts_code)
    keep = stock >= 0
    if np.any(day[keep] < 0) or np.any(slot[keep] < 0):
        raise ValueError("Native bar outside the declared exchange grid")
    row = day[keep] * len(slots) + slot[keep]
    col = stock[keep]
    if len(np.unique(row * len(codes) + col)) != len(row):
        raise ValueError("Duplicate native stock and timestamp")
    result = {}
    for field in FIELDS:
        a = np.full((len(days) * len(slots), len(codes)), np.nan)
        values = raw[field].to_numpy(dtype=float)[keep]
        a[row, col] = values if field == "volume" else values * scale[day[keep], col]
        result[field] = a
    return result


def _acceptance(hour, halves, atr):
    left = {k: v[::2] for k, v in halves.items()}
    right = {k: v[1::2] for k, v in halves.items()}
    merged = dict(
        open=left["open"],
        high=np.maximum(left["high"], right["high"]),
        low=np.minimum(left["low"], right["low"]),
        close=right["close"],
    )
    valid = (left["volume"] > 0) & (right["volume"] > 0)
    valid &= hour["volume"] == left["volume"] + right["volume"]
    for key in merged:
        valid &= np.isclose(merged[key], hour[key], rtol=1e-9, atol=0)
    early = _slot_effort(np.where(valid, left["volume"], np.nan))
    late = _slot_effort(np.where(valid, right["volume"], np.nan))
    r = right["high"] - right["low"]
    location = (right["close"] - right["low"]) / np.where(r > 0, r, np.nan)
    continues = (
        (right["close"] > left["close"] + 1e-8 * atr)
        & (right["close"] >= right["open"])
        & (location >= 0.60)
        & (late >= 0.75)
    )
    holds = (
        (left["close"] > left["open"] + 0.1 * atr)
        & (early >= 1.0)
        & (late <= early * 0.95)
    )
    holds &= (right["low"] >= 0.5 * (left["open"] + left["close"]) - 0.12 * atr) & (
        right["close"] >= left["close"] - 0.2 * atr
    )
    return (
        valid & (continues | holds),
        raw_half_type(continues, holds, valid),
        early,
        late,
    )


def raw_half_type(continues, holds, valid):
    return np.select(
        [valid & continues, valid & holds], ["follow_through", "quiet_hold"], default=""
    )


def _first_retest(high, low, close, atr, effort, location, demand):
    ceiling = _lag(_rolling(high, 20, "max"))
    impulse = (close > ceiling + 0.1 * atr) & (effort >= 1.15) & (location >= 0.65)
    result = np.zeros(close.shape, dtype=bool)
    stop = np.full(close.shape, np.nan)
    zone = np.full(close.shape[1], np.nan)
    test_low = zone.copy()
    origin = np.full(close.shape[1], -20)
    tested = np.full(close.shape[1], -20)
    for i in range(len(close)):
        expired = (
            (i - origin > 10) | (low[i] < zone - 0.85 * atr[i]) | ~np.isfinite(close[i])
        )
        zone[expired] = np.nan
        active = np.isfinite(zone)
        first_touch = active & (tested < origin) & (low[i] <= zone + 0.45 * atr[i])
        rejected = first_touch & (effort[i] > 1.05)
        zone[rejected] = np.nan
        touched = first_touch & ~rejected
        tested[touched] = i
        test_low[touched] = low[i, touched]
        pending = np.isfinite(zone) & (tested >= origin)
        test_low[pending] = np.minimum(test_low[pending], low[i, pending])
        reclaim = (
            pending & (i - tested <= 2) & demand[i] & (close[i] >= zone + 0.08 * atr[i])
        )
        result[i] = reclaim
        stop[i, reclaim] = test_low[reclaim] - 0.12 * atr[i, reclaim]
        zone[reclaim | (pending & (i - tested >= 2))] = np.nan
        start = impulse[i] & (i - origin > 10)
        zone[start] = ceiling[i, start]
        origin[start] = i
    return result, stop


def detect_native(hour, halves, daily):
    """Inputs have four/eight slots per day, NaNs for every absent trade."""
    op, hi, lo, cl, vol = (hour[k] for k in FIELDS)
    spread = hi - lo
    previous = _lag(cl)
    tr = np.maximum(spread, np.maximum(abs(hi - previous), abs(lo - previous)))
    atr = _lag(_rolling(tr, 14, "mean"))
    where = (cl - lo) / np.where(spread > 0, spread, np.nan)
    effort = _slot_effort(vol)
    pair, half_type, early, late = _acceptance(hour, halves, atr)
    demand = pair & (where >= 0.55) & (cl > op + 0.04 * atr)
    retest, retest_stop = _first_retest(hi, lo, cl, atr, effort, where, demand)

    top = _lag(_rolling(hi, 12, "max"))
    bottom = _lag(_rolling(lo, 12, "min"))
    compression = _lag(_rolling(spread, 4, "mean")) / _lag(_rolling(spread, 20, "mean"))
    box = demand & (top - bottom <= 3.0 * atr) & (100 * (top / bottom - 1) <= 5)
    box &= (compression <= 0.90) & (cl > top + 0.08 * atr) & (spread <= 1.65 * atr)
    box &= (where >= 0.65) & (effort >= 1.05) & (effort <= 3.0)
    box_stop = np.minimum(lo, _lag(_rolling(lo, 4, "min"))) - 0.12 * atr

    prior = _lag(daily["close"])
    peak = _lag(_rolling(daily["high"], 20, "max"))
    gap_pct = 100 * (op[::4] / prior - 1)
    morning = (
        (prior <= 0.92 * peak)
        & (prior <= _lag(daily["close"], 6))
        & (gap_pct >= 0.8)
        & (gap_pct <= 6)
    )
    morning &= pair[::4] & (effort[::4] >= 1.05) & (where[::4] >= 0.50)
    gap = np.zeros(cl.shape, dtype=bool)
    gap[1::4] = morning & pair[1::4] & (cl[1::4] >= cl[::4] - 0.35 * atr[1::4])
    gap[1::4] &= (lo[1::4] >= prior + 0.35 * (op[::4] - prior)) & (where[1::4] >= 0.50)
    gap_stop = np.full(cl.shape, np.nan)
    gap_stop[1::4] = np.minimum(lo[::4], lo[1::4]) - 0.12 * atr[1::4]
    return dict(
        first_retest=(retest, retest_stop),
        gap_recovery=(gap, gap_stop),
        box_breakout=(box, box_stop),
    ), dict(
        atr=atr,
        close_location=where,
        effort_60f=effort,
        compression=compression,
        half_pattern=half_type,
        effort_first_30f=early,
        effort_second_30f=late,
    )


def native_orders(stocks, frames, days, market_states, *, max_entry_risk_pct=4.0):
    days = pd.DatetimeIndex(days).normalize()
    codes = pd.Index([s.code for s in stocks])
    daily = {
        k: np.full((len(days), len(stocks)), np.nan)
        for k in ("scale", "amount", "close", "high")
    }
    rows = np.full(daily["scale"].shape, -1, dtype=int)
    for j, s in enumerate(stocks):
        r = days.get_indexer(s.times.normalize())
        if np.any(r < 0):
            raise ValueError("Daily tape outside native signal calendar")
        rows[r, j] = np.arange(len(r))
        for key, data_key in (
            ("scale", "scale"),
            ("amount", "amount"),
            ("close", "adjusted_close"),
            ("high", "adjusted_high"),
        ):
            daily[key][r, j] = s.data[data_key]
    hour = _grid(frames["60F"], codes, days, HOURS, daily["scale"])
    halves = _grid(frames["30F"], codes, days, HALVES, daily["scale"])
    with np.errstate(divide="ignore", invalid="ignore"):
        patterns, f = detect_native(hour, halves, daily)
    liquid = _lag(_rolling(daily["amount"], 20, "mean")) >= 30_000_000
    cl = hour["close"]
    all_slots = np.isfinite(cl.reshape(len(days), 4, len(stocks))).all(axis=1)
    complete = liquid & all_slots & (rows >= 0)
    plan = {s.code: [] for s in stocks}
    for name, (hit, stop) in patterns.items():
        family = "base_rebound" if name == "gap_recovery" else "trend_pullback"
        cap = family_risk_limit(max_entry_risk_pct, family) + (1e-12 if max_entry_risk_pct > 4 else 0)
        risk = 100 * (1 - stop / cl)
        eod = np.repeat(daily["close"], 4, axis=0)
        closing_risk = 100 * (1 - stop / eod)
        keep = (
            hit
            & np.repeat(complete, 4, axis=0)
            & (risk > 0)
            & (risk <= cap)
            & (closing_risk > 0)
            & (closing_risk <= cap)
        )
        keep &= eod >= cl - 0.5 * f["atr"]
        for slot in range(3):
            later = (
                hour["low"]
                .reshape(len(days), 4, len(stocks))[:, slot + 1 :]
                .min(axis=1)
            )
            keep[slot::4] &= later > stop[slot::4]
        for i, j in np.argwhere(keep):
            d, slot = divmod(int(i), 4)
            trigger = (days[d] + pd.Timedelta(minutes=HOURS[slot])).isoformat()
            evidence = {
                k: (float(v[i, j]) if np.isfinite(v[i, j]) else None)
                for k, v in f.items()
                if k not in ("half_pattern", "atr")
            }
            evidence.update(
                trigger=trigger,
                market=market_states[d],
                native_pattern=name,
                native_30f=True,
                baseline=False,
                staircase=False,
                spring=False,
                confirmed_30f=True,
                half_pattern=f["half_pattern"][i, j],
                risk_pct=float(risk[i, j]),
                closing_risk_pct=float(closing_risk[i, j]),
            )
            plan[codes[j]].append(
                dict(
                    i=int(rows[d, j]),
                    family=family,
                    preferred=True,
                    leg=trigger,
                    stop=float(stop[i, j]),
                    score=-float(risk[i, j]),
                    evidence=evidence,
                )
            )
    return plan


def native_grid():
    from skills.quant.v4_signal_search import SignalRule

    return [
        SignalRule(source="combined", gate=gate, ranking="new_" + name + "_" + rank)
        for name in (*NAMES, "mix")
        for gate in ("v2", "v4")
        for rank in ("support", "demand")
    ]


def native_scores(book):
    f = book.rows
    scores = {}
    quality = (f.close_location + f.effort_60f.clip(0.6, 2) / 2) / 2
    support = 1 - f.closing_risk_pct / 4
    for name in (*NAMES, "mix"):
        match = (
            f.native_pattern.isin(NAMES) if name == "mix" else f.native_pattern.eq(name)
        )
        scores["new_" + name + "_support"] = support.where(match).to_numpy(dtype=float)
        scores["new_" + name + "_demand"] = (
            (0.65 * quality + 0.35 * support).where(match).to_numpy(dtype=float)
        )
    return scores
