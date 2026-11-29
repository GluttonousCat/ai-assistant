"""Native 15-minute bars for the tracked indexes, from the Sina rolling window.

The supplier keeps about half a year of 15F sessions and nothing older can be
backfilled, so the daily increment is what preserves history. Every index
commits with its own checkpoint and is marked ok only after a per-session
audit against stock.index_daily; that is why the universe is the daily-tracked
index set.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from pathlib import Path

from core.config import get_config
from core.logger import get_logger
from core.local_state import file_lock, read_json, write_json
from core.observability import observed
from storage.repositories import market as store
from storage.schema.market import ensure_intraday_schema
from tools.market.minute_history import drop_leading_partial_session
from tools.market.refresh_clock import SHANGHAI, expected_date, overlap_start
from tools.market.sina_transport import fetch_sina_history
from tools.market.sync_index import INDEXES
from workflows.market.sync_intraday import sync_one

INTERVAL = 15
logger = get_logger(__name__)


def _root() -> Path:
    return Path(get_config().root_dir) / "output" / "market" / "intraday_15f_index"


def read_state() -> dict:
    return read_json(_root() / "status.json")


def window_start(target: date) -> date:
    """First complete session the supplier's window still holds, read from one index."""
    frame = fetch_sina_history(sorted(INDEXES)[0], "2000-01-01", target.isoformat(), period=INTERVAL)
    frame = drop_leading_partial_session(frame, INTERVAL)
    if frame.empty:
        raise ValueError("供应商未返回指数15分钟窗口")
    return frame.bar_end.iloc[0].date()


def needs_sync(target: date) -> bool:
    """Judge by stored bars, not the state file: a tracked index whose last
    closed bar predates the target session is stale."""
    codes = sorted(INDEXES)
    last_days = store.interval_last_days(INTERVAL, codes)
    return any((last_days.get(code) or date(2000, 1, 1)) < target for code in codes)


@observed("intraday_15f_index_sync", "指数15F分钟K线增量")
def run(target: date, *, start: date | None = None, codes=None, pace: float = .3) -> dict:
    """Sync the tracked index windows; complete only when every checkpoint is ok."""
    get_config()
    ensure_intraday_schema()
    codes = sorted(INDEXES) if codes is None else [code.upper() for code in codes]
    if unknown := set(codes) - set(INDEXES):
        raise ValueError(f"指数不在日线跟踪名单内，无法审计: {sorted(unknown)}")
    if start is None:
        last_days = store.interval_last_days(INTERVAL, codes)
        known = [last_days[code] for code in codes if code in last_days]
        if len(known) < len(codes):
            # An index without bars takes the whole supplier window.
            start = window_start(target)
        else:
            # Resume from the stalest index, so an outage longer than the overlap still heals.
            start = min([overlap_start(target), *known])
    first, last = start.isoformat(), target.isoformat()
    with file_lock(_root() / "sync.lock") as acquired:
        if not acquired:
            return {"status": "busy", "target": last}
        last_success = read_state().get("last_success")
        _write_state(status="running", stage="window", target=last, start=first,
                     pending=len(codes), last_success=last_success)
        results = [sync_one(code, first, last, pace, INTERVAL, index=True) for code in codes]
        failures = [row for row in results if row["status"] != "ok"]
        imported = sum(row["rows"] for row in results)
        status = "complete" if not failures else "error"
        _write_state(status=status, stage="done", target=last, start=first,
                     pending=len(codes), imported=imported, failures=len(failures),
                     results=results,
                     last_success=last if status == "complete" else last_success)
    logger.info("指数15F增量 %s: 待抓%s 失败/缺根%s", last, len(codes), len(failures))
    return {"status": status, "target": last, "start": first, "universe": len(codes),
            "pending": len(codes), "imported": imported, "failures": len(failures),
            "results": results}


def _write_state(**values) -> None:
    write_json(_root() / "status.json", {
        "updated_at": datetime.now(SHANGHAI).isoformat(), **values,
    })


def main() -> int:
    parser = argparse.ArgumentParser(
        description="跟踪指数原生15分钟K线入库：审计完整才记ok；滚动窗口之前的历史不可回补")
    parser.add_argument("--start", default=None, help="回补起点；缺省为最近5个交易日（调度同款）")
    parser.add_argument("--end", default=None, help="目标交易日，默认为最近一个已收盘交易日")
    parser.add_argument("--code", action="append", help="只同步指定指数，可多次传入")
    parser.add_argument("--pace", type=float, default=.3)
    args = parser.parse_args()
    if args.pace < 0:
        parser.error("pace不得为负")
    end = (datetime.strptime(args.end, "%Y-%m-%d").date() if args.end
           else expected_date() or datetime.now(SHANGHAI).date())
    start = datetime.strptime(args.start, "%Y-%m-%d").date() if args.start else None
    if start and start > end:
        parser.error("开始日期晚于结束日期")
    result = run(end, start=start, codes=args.code, pace=args.pace)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
