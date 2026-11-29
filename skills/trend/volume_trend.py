"""Research signals from completed 60F bars and their native 30F pairs."""

from __future__ import annotations

import numpy as np
import pandas as pd

from skills.trend.wyckoff import WyckoffConfig, features, same_slot_effort
from skills.trend import family_risk_limit


_OHLC = ["open", "high", "low", "close"]
_VALUES = [*_OHLC, "volume"]


def _local_time(values):
    times = pd.to_datetime(values, errors="raise")
    if times.dt.tz is not None:
        times = times.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    if times.isna().any():
        raise ValueError("Missing bar timestamp")
    return times


def _bars(bars, slots):
    frame = bars[["bar_end", *_VALUES]].copy()
    frame["bar_end"] = _local_time(frame.bar_end)
    times = frame.bar_end
    if (times.duplicated().any() or not times.dt.strftime("%H:%M").isin(slots).all()
            or not times.eq(times.dt.floor("min")).all()):
        raise ValueError("Duplicate or off-grid bar timestamp")
    frame[_VALUES] = frame[_VALUES].astype(float)
    return frame.sort_values("bar_end").reset_index(drop=True)


def _market_state(times, market):
    unknown = np.full(len(times), "unknown", dtype=object)
    if market.empty:
        return unknown
    daily = market[["trade_date", "close"]].copy()
    daily["trade_date"] = _local_time(daily.trade_date.astype(str)).dt.normalize()
    daily = daily.set_index("trade_date").sort_index()
    if not daily.index.is_unique:
        raise ValueError("Expected one index close per market date")
    close = pd.to_numeric(daily.close, errors="coerce")
    close = close.where(np.isfinite(close) & close.gt(0))
    average = close.rolling(21).mean()
    slope = average.diff(4)
    eps = 1e-8 * close
    state = np.select(
        [close.isna() | slope.isna(), (close < average - eps) & (slope < -eps),
         (close > average + eps) & (slope > eps)],
        ["unknown", "weak", "strong"], default="neutral",
    )
    days = pd.DatetimeIndex(times.dt.normalize())
    prior = daily.index.searchsorted(days, side="left") - 1
    available = prior >= 0
    # Missing benchmark sessions must not quietly carry an older regime forward.
    stock_days = days.unique()
    prev_stock_day = pd.Series(stock_days, index=stock_days).shift().reindex(days)
    observed = daily.index.take(prior.clip(0))
    available &= prev_stock_day.isna().to_numpy() | (observed >= prev_stock_day.to_numpy())
    unknown[available] = state[prior[available]]
    return unknown


def _half_evidence(f, half):
    times = pd.DatetimeIndex(f.bar_end)
    bars = half.set_index("bar_end")
    left = bars.reindex(times - pd.Timedelta(minutes=30)).set_axis(f.index)
    right = bars.reindex(times).set_axis(f.index)
    valid = pd.Series(True, index=f.index)
    for bar in (left, right):
        valid &= (np.isfinite(bar[_VALUES]).all(axis=1) & bar.low.gt(0) & bar.volume.gt(0)
                  & bar.high.ge(bar[["open", "close"]].max(axis=1))
                  & bar.low.le(bar[["open", "close"]].min(axis=1)))
    aggregated = pd.DataFrame({
        "open": left.open, "high": np.maximum(left.high, right.high),
        "low": np.minimum(left.low, right.low), "close": right.close,
    })
    valid &= np.isclose(aggregated, f[_OHLC], rtol=1e-9, atol=0).all(axis=1)
    valid &= (left.volume + right.volume).eq(f.volume)
    efforts = []
    for bar in (left, right):
        # Left and right each have four independent same-clock volume histories.
        effort_frame = pd.DataFrame({"bar_end": f.bar_end, "volume": bar.volume.where(valid)})
        efforts.append(same_slot_effort(effort_frame))
    early, late = efforts
    eps = 1e-8 * f.atr
    location = (right.close - right.low) / (right.high - right.low).replace(0, np.nan)
    continued = (
        (right.close > left.close + eps) & (right.close > right.open + eps)
        & location.ge(0.6) & late.ge(1)
    )
    held = (
        (left.close > left.open + eps) & early.ge(1.1) & late.le(0.85 * early)
        & (right.low >= (left.close + left.open) / 2 - eps)
        & (right.close >= left.close - 0.2 * f.atr - eps)
    )
    ready = valid & early.notna() & late.notna()
    f["pair_valid"] = valid
    f["effort_first_30f"], f["effort_second_30f"] = early, late
    f["late_supply_pressure"] = (
        ready & late.ge(1.2) & late.ge(early) & location.le(0.35)
        & (right.high >= left.high - eps) & (right.high - right.close > 0.2 * f.atr)
        & (right.close < left.close - eps) & (right.close < right.open - eps)
    )
    f["half_pattern"] = np.select(
        [ready & continued, ready & held], ["follow_through", "quiet_hold"], default=""
    )
    f["confirmed_30f"] = f.half_pattern.ne("")


def setup_risk_caps(setups, maximum):
    # All prices share a factor base; allow only arithmetic noise at equality.
    eps = 1e-12 if maximum > 4 else 0
    return np.where(setups.eq("pullback"), family_risk_limit(maximum, "pullback"),
                    family_risk_limit(maximum, "reversal")) + eps


def hourly_trend_signals(hourly: pd.DataFrame, half_hourly: pd.DataFrame,
                         market: pd.DataFrame, *, max_entry_risk_pct=4.0) -> pd.DataFrame:
    """Evaluate one stock, common-adjustment OHLC and raw shares on both grids.

    The caller supplies completed bars only. Support uses the input price basis,
    risk_pct is in percentage points, and eligibility never implies an order fill.
    """
    hour_slots = ("10:30", "11:30", "14:00", "15:00")
    half_slots = (*hour_slots, "10:00", "11:00", "13:30", "14:30")
    for key in ("ts_code", "source", "adjustment"):
        tags = [bars[key] for bars in (hourly, half_hourly) if key in bars]
        if tags and pd.concat(tags, ignore_index=True).nunique(dropna=False) > 1:
            raise ValueError(f"Mixed {key} in stock bars")
    f = features(_bars(hourly, hour_slots))
    half = _bars(half_hourly, half_slots)
    for period in (8, 13, 21):
        f[f"ma{period}"] = f.close.rolling(period).mean()
    atr = f.atr   # wyckoff.features uses the preceding completed bar's ATR.
    eps = 1e-8 * atr
    prior_floor = f.low.shift().rolling(4).min()
    floor = np.minimum(prior_floor, f.low)
    # Recognize a local turn before full MA alignment, after observable selling.
    f["reversal_context"] = (
        (f.ma13.shift() < f.ma21.shift() - eps)
        & (f.ceiling20 - floor >= 2 * atr)
        & (floor <= f.floor20 + 0.6 * atr)
    )
    decline = f.close.diff() < -eps
    quiet_decline = decline & f.effort.le(1.0)
    tested_ma = (f.low <= f.ma13 + 0.3 * atr) & (f.close >= f.ma21 - atr)
    f["pullback_context"] = (
        (f.ma13.shift() > f.ma21.shift() + eps) & (f.ma21.shift().diff(4) > eps)
        & quiet_decline.shift().rolling(4).max().eq(1)
        & tested_ma.shift().rolling(4).max().eq(1)
        & (f.ceiling8 - floor).between(0.6 * atr, 3 * atr)
        & (f.close > f.ma8 - eps)
    )
    f["demand_60f"] = (
        (f.close > f.open + 0.2 * atr) & f.close_location.ge(0.60)
        & (f.close > f.close.shift() + eps) & f.effort.ge(0.85)
        & ((f.close > f.high.shift() + eps)
           | (f.close > f.close.shift().rolling(2).max() + 0.15 * atr))
        & (f.close - f.ma13 <= 2.5 * atr)
    )
    f["setup"] = np.select(
        [f.pullback_context & f.demand_60f, f.reversal_context & f.demand_60f],
        ["pullback", "reversal"], default="",
    )
    cfg = WyckoffConfig()
    f["support"] = np.minimum(floor - cfg.stop_buffer_atr * atr, f.close - atr)
    f["risk_pct"] = (f.close - f.support) / f.close * 100
    caps = setup_risk_caps(f.setup, max_entry_risk_pct)
    f["risk_ok"] = f.support.gt(0) & f.risk_pct.gt(0) & f.risk_pct.le(caps)
    _half_evidence(f, half)
    f["market_state"] = _market_state(f.bar_end, market)
    f["eligible"] = (f.setup.ne("") & f.risk_ok & f.confirmed_30f
                     & f.market_state.isin(["neutral", "strong"]))
    return f.rename(columns={"effort": "effort_60f"})
