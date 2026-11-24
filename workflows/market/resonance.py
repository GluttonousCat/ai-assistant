"""Bind the sector breadth and board index returns to the same closed hour."""
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from skills.trend.resonance import BENCHMARKS, benchmark_for, sector_context, weak_market_sessions
from tools.kline.calendar import get_last_trading_day
from tools.market.queries import stock_industries
from tools.market.sina_transport import fetch_sina_history
from tools.market.trend_data import hourly_returns, previous_screen_breadth, scan_universe, tracking_calendar
from tools.market.universe import strategy_member


def market_context(members, cutoff, hourly_rotation=True, *, closing_guard=False):
    stamp = pd.Timestamp(cutoff)
    prior = get_last_trading_day(stamp.date().isoformat())
    previous = pd.Timestamp(prior) + pd.Timedelta(hours=15)
    codes = [m["ts_code"] for m in members]
    slots = [stamp.normalize() + pd.Timedelta(minutes=m) for m in (630, 690, 840, 900)]
    previous_hour = ([previous] + slots)[slots.index(stamp)]
    moves = hourly_returns(codes, str(stamp), prior, str(previous_hour))
    industries = stock_industries()["data"]

    start = str((stamp - pd.Timedelta(days=65)).date())
    broad = {"000001.SH", "399001.SZ"}

    def read(code):
        since = start if closing_guard and code in broad else str(prior)
        bars = fetch_sina_history(code, since, str(stamp.date()), 60)
        prices = bars.set_index("bar_end").close
        if not prices.index.is_unique or not {previous, stamp}.issubset(prices.index):
            raise ValueError(f"{BENCHMARKS[code]} 缺少基准收盘或当轮60F，等待重试")
        base, close = float(prices[previous]), float(prices[stamp])
        if not (base > 0 and close > 0):
            raise ValueError(f"{BENCHMARKS[code]} 指数收盘无效")
        return code, 100 * (close / base - 1), prices.loc[prices.index.hour == 15]

    with ThreadPoolExecutor(max_workers=5) as pool:
        needed = {benchmark_for(c) for c in codes} | (broad if closing_guard else set())
        quotes = list(pool.map(read, sorted(needed)))
    indices = {code: move for code, move, _ in quotes}
    ctx, audit = sector_context(members, moves, industries, indices, hourly_rotation=hourly_rotation)
    if closing_guard:
        days = pd.to_datetime(tracking_calendar(start, str(stamp.date())))[-26:]
        index = pd.DataFrame({c: p.astype(float) for c, _, p in quotes if c in broad})
        index.index = index.index.normalize()
        index = index.reindex(days)
        if len(days) != 26 or days[-1] != stamp.normalize() or index.isna().any().any():
            raise ValueError("双指数防守缺少完整的26个交易日")
        history = previous_screen_breadth(str(days[-10].date()), str(days[-1].date()))
        history[str(days[-1].date())] = audit["day"]["advance"]
        advance = pd.Series(history, dtype=float)
        advance.index = pd.to_datetime(advance.index)
        advance = advance.reindex(days)
        for day in advance.tail(10)[lambda s: s.isna()].index:
            pool = scan_universe(str(day.date()), listed=True, exact_listed=True)
            codes_on_day = [m["ts_code"] for m in pool if strategy_member(m)]
            if codes_on_day:
                end = day + pd.Timedelta(hours=15)
                prev = days[days.get_loc(day)-1]
                changes = hourly_returns(codes_on_day, str(end), str(prev.date()), str(end-pd.Timedelta(hours=1)))
                if len(changes) >= .9 * len(codes_on_day):
                    advance.loc[day] = sum(move > 0 for move, _ in changes.values()) / len(changes)
        if advance.tail(10).isna().any():
            raise ValueError("双指数防守缺少最近10个交易日的非ST市场广度")
        audit["guard_paused"] = bool(weak_market_sessions(index, advance).iloc[-1])
    return ctx, {"cutoff": str(stamp), "prior_session": str(prior), "index_returns": indices,
                 **audit, "aligned_stocks": len(ctx)}
