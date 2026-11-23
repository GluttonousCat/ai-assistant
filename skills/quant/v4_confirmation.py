"""Wait for a completed hourly higher low and a demand bar after a screened setup."""

from dataclasses import dataclass, replace

import numpy as np
import pandas as pd


SLOTS = pd.to_timedelta(["10:30:00", "11:30:00", "14:00:00", "15:00:00"])


@dataclass(frozen=True)
class ConfirmationRule:
    wait: int = 0
    volume_ratio: float = 0.8
    raised_stop: bool = True
    early_adds: bool = False


def rules():
    return [
        ConfirmationRule(),
        ConfirmationRule(early_adds=True),
        *(
            ConfirmationRule(n, v, True, early)
            for n in (1, 2, 4)
            for v in (0.8, 1.1)
            for early in (False, True)
        ),
        *(ConfirmationRule(4, v, False) for v in (0.8, 1.1)),
    ]


def closing_evidence(hour):
    f = hour.copy().set_index("bar_end").sort_index()
    slot = f.index - f.index.normalize()
    if not f.index.is_unique:
        raise ValueError("Duplicate hourly evidence")
    f["ma8"] = f.close.rolling(8).mean()
    previous = f.close.shift()
    f["atr"] = (
        pd.concat(
            [(f.high - f.low), (f.high - previous).abs(), (f.low - previous).abs()],
            axis=1,
        )
        .max(axis=1)
        .rolling(14)
        .mean()
    )
    same_slot = f.volume.groupby(slot, sort=False).transform(
        lambda s: s.shift().rolling(10, min_periods=5).median()
    )
    f["relative_volume"] = f.volume / same_slot.where(same_slot.gt(0))
    spread = (f.high - f.low).where(f.high.gt(f.low))
    f["demand"] = (
        f.close.gt(f.open)
        & f.close.gt(previous)
        & ((f.close - f.low) / spread).ge(0.65)
        & f.close.ge(f.ma8)
    )
    # At bar t, the local low at t-1 can be confirmed for the first time.
    pivot = f.low.shift(1).lt(f.low.shift(2)) & f.low.shift(1).lt(f.low)
    p = f.low.shift(1).where(pivot)
    stamps = pd.Series(f.index, index=f.index).shift().where(pivot)
    f["pivot"] = p
    f["pivot_time"] = stamps
    f["prior_pivot"] = p.ffill().shift()
    f["prior_pivot_time"] = stamps.ffill().shift()
    days = f.index.normalize()
    valid = (f.volume.gt(0) & slot.isin(SLOTS)).groupby(days, sort=False)
    complete = valid.transform("size").eq(4) & valid.transform("all")
    batches = {}
    for bar in f.loc[complete].itertuples():
        batches.setdefault(bar.Index.normalize(), []).append(bar)
    return batches


def observe(signal, stock, sessions, hourly):
    seed = stock.times[signal["i"]]
    original = signal["stop"]
    index = sessions.get_loc(seed)
    pivot = None
    outcomes = []
    for span, decision in enumerate(sessions[index + 1 : index + 5], 1):
        day = decision.normalize()
        bars = hourly.get(day)
        if not bars or decision not in stock.times:
            return outcomes, "missing_session"
        if min(b.low for b in bars) <= original:
            return outcomes, "broken_seed_support"
        demand = []
        for b in bars:
            if pivot and b.low <= pivot.pivot:
                pivot = None
                demand = []
            if pd.notna(b.pivot_time) and b.pivot_time > seed:
                # Only keep an intact, rising swing low relative to a distinct prior pivot.
                if (
                    np.isfinite(b.prior_pivot)
                    and b.pivot > max(original, b.prior_pivot)
                    and b.atr > 0
                ):
                    pivot = b
                    demand = []
            if pivot and b.demand and np.isfinite(b.relative_volume):
                demand.append(b)
        last = bars[-1]
        if not pivot or last.close < last.ma8:
            continue
        for b in demand:
            if last.close < b.close - 0.25 * b.atr:
                continue
            stop = max(original, pivot.pivot - 0.20 * pivot.atr)
            if not 0 < stop < last.close:
                continue
            outcomes.append(
                dict(
                    wait=span,
                    decision=decision.isoformat(),
                    seed_close=seed.isoformat(),
                    original_support=float(original),
                    prior_pivot=float(pivot.prior_pivot),
                    prior_pivot_time=pivot.prior_pivot_time.isoformat(),
                    pivot=float(pivot.pivot),
                    pivot_time=pivot.pivot_time.isoformat(),
                    pivot_confirmed_at=pivot.Index.isoformat(),
                    pivot_atr=float(pivot.atr),
                    raised_support=float(stop),
                    demand_at=b.Index.isoformat(),
                    volume_ratio=float(b.relative_volume),
                    confirmation_close=float(last.close),
                )
            )
    return outcomes, "window_complete" if index + 4 < len(sessions) else "panel_ended"


def orders(stocks, events, rule):
    if not rule.wait:
        return stocks
    result = []
    for stock in stocks:
        by_day = {}
        for signal in stock.signals:
            candidates = events[stock.code][(signal["family"], signal["leg"])]
            for event in candidates:
                if (
                    event["wait"] > rule.wait
                    or event["volume_ratio"] < rule.volume_ratio
                ):
                    continue
                stop = event["raised_support"] if rule.raised_stop else signal["stop"]
                if not 0 < 1 - stop / event["confirmation_close"] <= 0.04:
                    continue
                i = stock.times.get_loc(pd.Timestamp(event["decision"]))
                new = {
                    **signal,
                    "i": int(i),
                    "stop": float(stop),
                    "evidence": {**signal["evidence"], "followup_60f": event},
                }
                if i not in by_day or (signal["score"], signal["leg"]) > (
                    by_day[i]["score"],
                    by_day[i]["leg"],
                ):
                    by_day[i] = new
                break
        if by_day:
            result.append(replace(stock, signals=[by_day[i] for i in sorted(by_day)]))
    return result
