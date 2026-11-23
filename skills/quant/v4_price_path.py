"""Daily price and volume context for confirmed hourly entries."""

import numpy as np
import pandas as pd

from skills.quant.v4_signal_search import SignalRule


_PATTERNS = (
    "accumulation",
    "leader_retest",
    "floor_recovery",
    "market_rotation",
    "intraday_demand",
    "quiet_leader",
    "resilient",
    "reclaim",
)


def price_path_rules():
    rules = [SignalRule()]
    for pattern in _PATTERNS:
        for gate in ("v2", "v4"):
            for source in ("native", "combined"):
                for cap in (None, 2, 5):
                    rules.append(
                        SignalRule(source, gate, "path_" + pattern, daily_limit=cap)
                    )
    return rules


def price_path_priorities(book, clock):
    days = pd.DatetimeIndex(clock).normalize()
    event_days = days.get_indexer(pd.DatetimeIndex(book.rows.day))
    owners = book.rows.stock.to_numpy(dtype=int)
    if (event_days < 0).any():
        raise ValueError("Candidate date falls outside the price panel")
    shape = (len(days), len(book.series))
    fields = (
        "adjusted_open",
        "adjusted_high",
        "adjusted_low",
        "adjusted_close",
        "amount",
    )
    quotes = {field: np.full(shape, np.nan) for field in fields}
    for owner, stock in enumerate(book.series):
        index = days.get_indexer(stock.times.normalize())
        if (index < 0).any() or np.any(np.diff(index) <= 0):
            raise ValueError("Stock dates differ from the price panel")
        for field in fields:
            quotes[field][index, owner] = stock.data[field]
    opened, high, low, close, turnover = (pd.DataFrame(quotes[f]) for f in fields)

    def read(table):
        return table.to_numpy()[event_days, owners]

    def ranked(table):
        return read(table.rank(axis=1, pct=True))

    change = close.pct_change(fill_method=None)
    momentum20 = close / close.shift(20) - 1
    momentum60 = close / close.shift(60) - 1
    strength = ranked(momentum60.combine_first(momentum20))
    quick = ranked(close / close.shift(5) - 1)
    # Rank daily features once per stock on the common exchange calendar.
    width = high - low
    location = (
        (2 * close - high - low).div(width.where(width > 0)).where(width.ne(0), 0)
    )
    flow = (
        (location * turnover)
        .rolling(10)
        .sum()
        .div(turnover.rolling(10).sum().where(lambda v: v > 0))
    )
    demand = ranked(flow)
    intraday = ranked(np.log(close / opened).rolling(10).mean())
    quiet = 1 - ranked(change.rolling(12).std())
    drawdown = close / high.shift().rolling(20).max() - 1
    cushioned = ranked(drawdown)
    low_before = low.shift().rolling(10).min()
    recovery = (close - low_before) / close
    support = 1 - ranked(recovery)
    today = ranked(location)
    own_volume = ranked(
        turnover / turnover.shift().rolling(20).mean().where(lambda v: v > 0)
    )
    breadth = momentum20.gt(0).sum(axis=1) / momentum20.count(axis=1).replace(0, np.nan)
    participation = breadth.to_numpy()[event_days]
    # Keep a distinct long-trend/reversal interpretation; no outcome is a feature.
    events = book.rows
    half = events.close_location.to_numpy(dtype=float)
    rank = {
        "accumulation": 0.35 * demand
        + 0.25 * intraday
        + 0.25 * strength
        + 0.15 * today,
        "leader_retest": 0.40 * strength
        + 0.20 * (1 - quick)
        + 0.25 * demand
        + 0.15 * support,
        "floor_recovery": 0.35 * (1 - cushioned)
        + 0.25 * today
        + 0.25 * intraday
        + 0.15 * own_volume,
        "intraday_demand": 0.35 * intraday
        + 0.25 * demand
        + 0.25 * half
        + 0.15 * support,
        "quiet_leader": 0.35 * quiet
        + 0.30 * strength
        + 0.20 * demand
        + 0.15 * cushioned,
        "resilient": 0.40 * cushioned
        + 0.25 * strength
        + 0.20 * quiet
        + 0.15 * intraday,
        "reclaim": 0.35 * support + 0.30 * today + 0.20 * own_volume + 0.15 * demand,
    }
    rank["market_rotation"] = np.where(
        np.isfinite(participation),
        np.where(participation >= 0.50, rank["leader_retest"], rank["floor_recovery"]),
        np.nan,
    )
    return {"path_" + name: values for name, values in rank.items()}
