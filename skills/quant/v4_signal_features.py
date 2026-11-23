"""Closed-hour setup evidence and end-of-session factors for next-open research."""

import numpy as np
import pandas as pd


RANK_FIELDS = (
    "rs5",
    "rs20",
    "ret5",
    "ret20",
    "prior_amount20",
    "compression",
    "effort_60f",
    "effort_first_30f",
    "effort_second_30f",
    "close_location",
    "ma_gap_atr",
    "closing_risk_pct",
    "risk_pct",
    "trend_efficiency8",
    "body_atr",
    "ma21_slope_atr",
    "atr_pct",
    "high20_gap_pct",
)


def rank_features(hourly, stock, market, calendar):
    """Hourly inputs end at trigger time; daily inputs end at the plan-day close."""
    f = hourly.set_index("bar_end").copy()
    dates = pd.DatetimeIndex(calendar).normalize()
    if dates.has_duplicates or not dates.is_monotonic_increasing:
        raise ValueError("Exchange calendar must be unique and ordered")
    trading_days = stock.times.normalize()
    daily = pd.Series(stock.data["adjusted_close"], index=trading_days).reindex(dates)
    turnover = pd.Series(stock.data["amount"], index=trading_days).reindex(dates)
    index = pd.Series(
        market.close.to_numpy(dtype=float),
        index=pd.to_datetime(market.trade_date.astype(str)).dt.normalize(),
    ).reindex(dates)
    days = f.index.normalize()
    for n in (5, 20):
        returns = 100 * (daily / daily.shift(n) - 1)
        relative = returns - 100 * (index / index.shift(n) - 1)
        f[f"ret{n}"] = days.map(returns)
        f[f"rs{n}"] = days.map(relative)
    f["prior_amount20"] = days.map(turnover.shift().rolling(20).mean())
    last_spread = f.spread.shift()
    f["compression"] = last_spread.rolling(4).mean() / last_spread.rolling(
        20
    ).mean().replace(0, np.nan)
    path = f.close.diff().abs().rolling(8).sum()
    f["trend_efficiency8"] = f.close.diff(8) / path.replace(0, np.nan)
    f["ma_gap_atr"] = (f.close - f.ma13) / f.atr
    f["body_atr"] = (f.close - f.open) / f.atr
    f["ma21_slope_atr"] = f.ma21.diff(4) / f.atr
    f["high20_gap_pct"] = 100 * (f.close / f.ceiling20 - 1)
    f["atr_pct"] = 100 * f.atr / f.close
    f["closing_risk_pct"] = 100 * (
        1 - f.support / f.groupby(days).close.transform("last")
    )
    return f


def alternative_setups(f):
    """Require a coherent 30F pair, demand and either orderly pullback or floor reclaim."""
    constructive = (
        f.pair_valid
        & ~f.late_supply_pressure
        & f.effort_first_30f.gt(0)
        & f.effort_second_30f.gt(0)
        & f.close_location.ge(0.55)
        & f.effort_60f.between(0.65, 2.5)
        & f.body_atr.between(0.08, 1.35)
        & f.close.gt(f.close.shift())
    )
    retest = (f.low <= f.ma13 + 0.4 * f.atr) & (f.close >= f.ma21 - 0.5 * f.atr)
    staircase = (
        constructive
        & f.ma21_slope_atr.gt(0)
        & f.ma13.gt(f.ma21)
        & retest.shift().rolling(5).max().eq(1)
        & f.close.ge(f.ma8)
        & f.close.diff().gt(0).rolling(4).sum().ge(2)
        & f.trend_efficiency8.ge(-0.25)
        & f.ma_gap_atr.le(1.75)
    )
    recent_floor = f.low.rolling(3).min()
    spring = (
        constructive
        & f.ma13.shift().le(f.ma21.shift())
        & (recent_floor <= f.floor20 + 0.35 * f.atr)
        & (f.ceiling20 - recent_floor >= 2.5 * f.atr)
        & (f.close > f.floor20 + 0.25 * f.atr)
        & (f.close >= f.ma8)
        & f.effort_60f.ge(0.90)
    )
    return np.select([staircase, spring], ["pullback", "reversal"], default="")
