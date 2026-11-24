"""Bind the sector breadth and board index returns to the same closed hour."""
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from skills.trend.resonance import BENCHMARKS, benchmark_for, sector_context
from tools.kline.calendar import get_last_trading_day
from tools.market.queries import stock_industries
from tools.market.sina_transport import fetch_sina_history
from tools.market.trend_data import hourly_returns


def market_context(members, cutoff):
    stamp = pd.Timestamp(cutoff)
    prior = get_last_trading_day(stamp.date().isoformat())
    previous = pd.Timestamp(prior) + pd.Timedelta(hours=15)
    codes = [m["ts_code"] for m in members]
    slots = [stamp.normalize() + pd.Timedelta(minutes=m) for m in (630, 690, 840, 900)]
    previous_hour = ([previous] + slots)[slots.index(stamp)]
    moves = hourly_returns(codes, str(stamp), prior, str(previous_hour))
    industries = stock_industries()["data"]

    def read(code):
        bars = fetch_sina_history(code, str(prior), str(stamp.date()), 60)
        prices = bars.set_index("bar_end").close
        if not prices.index.is_unique or not {previous, stamp}.issubset(prices.index):
            raise ValueError(f"{BENCHMARKS[code]} 缺少基准收盘或当轮60F，等待重试")
        base, close = float(prices[previous]), float(prices[stamp])
        if not (base > 0 and close > 0):
            raise ValueError(f"{BENCHMARKS[code]} 指数收盘无效")
        return code, 100 * (close / base - 1)

    with ThreadPoolExecutor(max_workers=5) as pool:
        indices = dict(pool.map(read, sorted({benchmark_for(c) for c in codes})))
    ctx, audit = sector_context(members, moves, industries, indices)
    return ctx, {"cutoff": str(stamp), "prior_session": str(prior), "index_returns": indices,
                 **audit, "aligned_stocks": len(ctx)}
