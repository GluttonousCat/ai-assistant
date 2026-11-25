"""Publish verified closing snapshots for the last ten trading sessions."""

import argparse
from datetime import date, timedelta

import tushare

from core.config import get_config
from core.local_state import file_lock
from core.logger import get_logger
from core.observability import observed
from tools.kline.calendar import is_trading_day
from tools.market.limit_concepts import fetch_memberships
from tools.market.limit_pools import fetch_market_summary, fetch_pools
from tools.market.limit_snapshots import (
    HISTORY_SESSIONS, PUBLISH_HOUR, load_concepts, load_snapshot, save_concepts,
    save_snapshot, snapshot_root,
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


@observed("market_limit_concepts", "涨停看板概念归属")
def publish_concepts(target, sessions):
    with file_lock(snapshot_root() / "concepts" / "publish.lock") as acquired:
        if not acquired:
            return {"status": "busy"}
        start = overlap_start(target, sessions)
        observed_on = market_now().date().isoformat()
        pending, known = {}, {}
        for offset in range((target - start).days + 1):
            day = target - timedelta(days=offset)
            snapshot = load_snapshot(day)
            if not snapshot:
                continue
            codes = {row["ts_code"] for rows in snapshot["pools"].values() for row in rows}
            saved = load_concepts(day)
            tags = saved.get("by_stock", {})
            if saved.get("observed_on") == observed_on:
                known.update(tags)
            if not saved or codes.difference(tags):
                pending[day] = codes
        missing = set().union(*pending.values()).difference(known)
        if missing:
            known.update(fetch_memberships(missing))
        unresolved = 0
        for day, codes in pending.items():
            resolved = {code: known[code] for code in sorted(codes) if code in known}
            unresolved += len(codes) - len(resolved)
            existing = load_concepts(day)
            if set(existing.get("by_stock", {})).issubset(resolved):
                save_concepts(day, {"observed_on": observed_on, "by_stock": resolved})
        logger.info("涨停概念补录 %s 更新范围=%d 查询=%d 未覆盖=%d", target, len(pending), len(missing), unresolved)
        return {"status": "partial" if unresolved else "complete", "unresolved": unresolved}


def refresh_limit_board(target, sessions=HISTORY_SESSIONS):
    result = publish_recent(target, sessions)
    if result["status"] != "busy":
        try:
            result["concepts"] = publish_concepts(target, sessions)
        except Exception as error:
            logger.warning("涨停概念更新失败 %s %s", target, type(error).__name__)
            result["concepts"] = {"status": "error"}
        if result["concepts"]["status"] != "complete":
            result["status"] = "partial"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--sessions", type=int, choices=range(1, HISTORY_SESSIONS + 1), default=HISTORY_SESSIONS)
    args = parser.parse_args()
    target = args.date or expected_date(hour=PUBLISH_HOUR, minute=0)
    if target is None:
        parser.error("No completed closing session")
    result = refresh_limit_board(target, args.sessions)
    print(result)
    return int(result["status"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
