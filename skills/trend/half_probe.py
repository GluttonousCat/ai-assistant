"""Evaluate completed half-hour probes against the preceding hourly trend."""
import numpy as np
import pandas as pd
from skills.trend.probe_sentiment import probe_policy

HALF_SLOTS = ("10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00")


def _bars(raw):
    frame = raw.sort_values(["ts_code", "bar_end"]).reset_index(drop=True).copy()
    fields = ["open", "high", "low", "close"]
    factor = pd.to_numeric(frame.adj_factor, errors="coerce")
    frame[fields] = frame[fields].astype(float).mul(factor.where(factor.gt(0)), axis=0)
    frame.volume = frame.volume.astype(float)
    valid = (np.isfinite(frame[fields]).all(axis=1) & frame.low.gt(0) & frame.volume.gt(0)
             & frame.low.le(frame[["open", "close"]].min(axis=1))
             & frame.high.ge(frame[["open", "close"]].max(axis=1)))
    frame.loc[~valid, fields + ["volume"]] = np.nan
    return frame


def half_hour_probes(hour, half, day, cutoff, previous_day, policy, market_tape=None):
    if hour.empty or half.empty:
        return []
    end = pd.Timestamp(f"{day} {cutoff}")
    h = _bars(hour.loc[hour.bar_end.le(end)])
    f = _bars(half.loc[half.bar_end.le(end)])
    if h.empty or f.empty:
        return []
    hours = h.groupby("ts_code").close
    for period in (8, 13, 21):
        h[f"ma{period}"] = hours.rolling(period).mean().droplevel(0)
    prior = h.groupby("ts_code").shift()
    h["trend"] = np.select([
        (h.close >= h.ma13) & (h.ma13 >= h.ma21) & (h.ma21 >= prior.ma21),
        (prior.ma13 < prior.ma21) & (h.close > h.ma8) & (h.ma8 > prior.ma8) & (h.close > prior.high),
    ], ["trend_pullback", "base_rebound"], default="")
    trend = h.set_index(["ts_code", "bar_end"]).trend
    series = f.groupby("ts_code")
    prev = series.close.shift()
    f["spread"] = pd.concat([f.high - f.low, (f.high - prev).abs(), (f.low - prev).abs()], axis=1).max(axis=1)
    f["atr"] = series.spread.shift().groupby(f.ts_code).rolling(14).mean().droplevel(0)
    clocks = [f.ts_code, f.bar_end.dt.time]
    baseline = f.volume.groupby(clocks).shift().groupby(clocks).rolling(20, min_periods=5).mean().droplevel([0, 1])
    f["effort"] = f.volume / baseline.where(baseline.gt(0))
    f["resistance"] = series.high.shift().groupby(f.ts_code).rolling(2).max().droplevel(0)
    f["probe"] = (f.effort >= 1.2) & (f.high > f.resistance) & (f.close > prev)
    slots = [pd.Timestamp(f"{day} {s}") for s in HALF_SLOTS]
    anchors = [pd.Timestamp(f"{previous_day} 15:00"), slots[1], slots[3], slots[5]]
    out = []
    for code, session in f.loc[f.bar_end.ge(slots[0])].groupby("ts_code"):
        indexed = session.set_index("bar_end")
        for i, anchor in enumerate(anchors):
            at, confirmation = slots[2*i:2*i+2]
            family = trend.get((code, anchor), "")
            if not family or at not in indexed.index:
                continue
            bar = indexed.loc[at]
            if not bar.probe or not np.isfinite(bar.atr):
                continue
            scale = float(bar.adj_factor)
            event = dict(ts_code=code, at=str(at), trend_at=str(anchor), family=family,
                         volume_ratio=round(bar.effort, 2), resistance=round(bar.high / scale, 3),
                         state="watch", position_pct=0.)
            out.append(event)
            if confirmation > end:
                continue
            event["confirmed_at"] = str(confirmation)
            if confirmation not in indexed.index:
                event["state"] = "missing"
                continue
            nxt = indexed.loc[confirmation]
            if pd.isna(nxt.effort) or pd.isna(nxt.close) or pd.isna(nxt.atr):
                event["state"] = "missing"
                continue
            confirmed = (nxt.low >= bar.low and nxt.close > bar.high and nxt.close > nxt.open
                         and nxt.effort >= 1.2 and nxt.high > nxt.low
                         and nxt.close - nxt.low >= .65 * (nxt.high - nxt.low))
            if not confirmed:
                event["state"] = "expired"
                continue
            stop = bar.low - .35 * nxt.atr
            risk = 100 * (1 - stop / nxt.close)
            state = (market_tape or {}).get(str(confirmation), {}).get("state", "insufficient")
            terms = probe_policy(policy, state)
            family_limit = 5 if family == "trend_pullback" else 8
            limit = min(family_limit, terms["max_entry_risk_pct"] or family_limit)
            event.update(market_state=state, market_as_of=str(confirmation),
                         sizing_basis=terms["sizing_basis"], pause_reason=terms["pause_reason"],
                         risk_multiplier=terms["risk_multiplier"])
            event.update(stop=round(stop / scale, 3), price=round(nxt.close / scale, 3),
                         risk_pct=round(risk, 2), risk_limit_pct=limit, confirmation_ratio=round(nxt.effort, 2))
            if not 0 < risk <= limit:
                event["state"] = "risk"
            elif terms["pause_reason"]:
                event["state"] = "policy"
            else:
                size = min(4., 100 * .35 / risk, 100 * terms["exposure_cap"]) * terms["risk_multiplier"]
                event.update(state="trial", position_pct=round(size, 2))
                event["trial_at_confirmation_pct"] = event["position_pct"]
            later = indexed.loc[indexed.index > confirmation]
            if event["state"] == "trial" and not later.empty:
                event.update(state="tracking", initial_position_pct=event["position_pct"], position_pct=0.)
            lost = later.loc[later.low <= stop]
            if not lost.empty:
                event.update(state="broken", invalidated_at=str(lost.index[0]), position_pct=0.)
    return out
