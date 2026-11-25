"""Publish verified closing snapshots for the last ten trading sessions."""

import argparse
from datetime import date, timedelta

import tushare

from core.config import get_config
from core.local_state import file_lock
from core.logger import get_logger
from core.observability import observed
from tools.kline.calendar import is_trading_day
from tools.market.limit_pools import fetch_market_summary, fetch_pools
from tools.market.limit_snapshots import (
    HISTORY_SESSIONS, PUBLISH_HOUR, load_snapshot, save_snapshot, snapshot_root,
)
from tools.market.refresh_clock import expected_date, market_now, overlap_start

logger = get_logger(__name__)


@observed("market_limit_board", "涨停看板盘后快照")
def publish_recent(target: date, sessions: int = HISTORY_SESSIONS):
    available = expected_date(hour=PUBLISH_HOUR, minute=0)
    if available is None or target > available or not is_trading_day(target):
        raise ValueError("The requested closing session is not available yet")
    with file_lock(snapshot_root() / "publish.lock") as acquired:
        if not acquired:
            return {"status": "busy"}
        start = overlap_start(target, sessions)
        pro = tushare.pro_api(get_config().tushare_token, timeout=15)
        published, failed = [], []
        for offset in range((target - start).days + 1):
            day = target - timedelta(days=offset)
            if not is_trading_day(day):
                continue
            try:
                if load_snapshot(day):
                    continue
                market = fetch_market_summary(pro, day)
                pools = fetch_pools(day)
                save_snapshot(day, {
                    "trade_date": day.isoformat(), "published_at": market_now().isoformat(),
                    "market": market, "pools": pools,
                })
                published.append(day.isoformat())
                logger.info("涨停快照 %s 涨停=%d 炸板=%d 跌停=%d", day,
                            len(pools["up"]), len(pools["broken"]), len(pools["down"]))
            except Exception as error:
                logger.warning("涨停快照采集失败 %s %s", day, type(error).__name__)
                failed.append(day.isoformat())
        return {"status": "partial" if failed else "complete", "date": target.isoformat(),
                "published": published, "failed": failed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--sessions", type=int, choices=range(1, HISTORY_SESSIONS + 1), default=HISTORY_SESSIONS)
    args = parser.parse_args()
    target = args.date or expected_date(hour=PUBLISH_HOUR, minute=0)
    if target is None:
        parser.error("No completed closing session")
    result = publish_recent(target, args.sessions)
    print(result)
    return int(result["status"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
