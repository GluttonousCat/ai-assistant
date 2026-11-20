"""Native 30-minute bar import and daily incremental for the listed universe.

Shares the Sina transport and per-symbol short-transaction pattern with the
60F pipeline. Checkpoints are only marked ok after an in-transaction per-day
audit against stock.daily; a non-empty provider response alone is never
success. 30F failures never block the daily/60F refresh or the digests.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from core.config import get_config
from core.logger import get_logger
from core.local_state import file_lock, read_json, write_json
from core.observability import observed
from storage.schema.market import ensure_intraday_schema
from storage.repositories import market as store
from tools.kline.calendar import is_trading_day
from workflows.market.sync_intraday import sync_one, SOURCE

INTERVAL = 30
SHANGHAI = ZoneInfo("Asia/Shanghai")
logger = get_logger(__name__)


def _root() -> Path:
    return Path(get_config().root_dir) / "output" / "market" / "intraday_30f"


def _overlap_start(end: date, days: int = 5) -> date:
    # Local mirror of refresh.overlap_start; avoids importing the scan stack.
    start = end
    for _ in range(days - 1):
        start -= timedelta(days=1)
        while not is_trading_day(start):
            start -= timedelta(days=1)
    return start


def frozen_universe(refresh: bool = False) -> dict:
    """Record the listed snapshot once; resumable backfills reuse the freeze."""
    path = _root() / "universe_frozen.json"
    if path.exists() and not refresh:
        return read_json(path)
    members = [
        {
            "ts_code": row["ts_code"],
            "board": row["board"],
            "list_date": str(row["list_date"]) if row["list_date"] else None,
            "snapshot_date": str(row["snapshot_date"]),
        }
        for row in store.listed_universe()
    ]
    payload = {
        "snapshot_date": members[0]["snapshot_date"] if members else None,
        "frozen_at": datetime.now(SHANGHAI).isoformat(),
        "members": members,
        "note": "当前上市非ST名单快照，存在幸存者偏差；回补期间冻结不随每日刷新变动",
    }
    write_json(path, payload)
    return payload


def _codes_for(members, end: date) -> list[str]:
    return sorted(
        row["ts_code"]
        for row in members
        if row.get("list_date") and date.fromisoformat(row["list_date"]) <= end
    )


def _current_codes(end: date) -> list[str]:
    """Daily incremental follows today's listed snapshot, unlike the freeze."""
    return _codes_for(
        [
            {"ts_code": r["ts_code"], "list_date": str(r["list_date"]) if r["list_date"] else None}
            for r in store.listed_universe()
        ],
        end,
    )


def pending_for_incremental(codes, start: date, end: date) -> tuple[list[str], dict]:
    """Resume from actual per-day gaps, never a market-wide watermark."""
    audit = store.listed_audit(codes, start.isoformat(), end.isoformat(), interval=INTERVAL)
    pending = [row["ts_code"] for row in audit["gaps_against_daily"]]
    if (store.latest_daily_date() or date(2000, 1, 1)) < end:
        # Daily reference for the target day is not loaded yet (pre-17:00 run):
        # fall back to actual bar staleness so a post-close manual run still
        # fetches today instead of silently skipping it.
        last_days = store.interval_last_days(INTERVAL)
        pending += [c for c in codes if str(last_days.get(c, "")) < end.isoformat()]
        pending = sorted(set(pending))
    return pending, audit


def _write_state(**values) -> None:
    write_json(_root() / "status.json", {
        "updated_at": datetime.now(SHANGHAI).isoformat(), **values,
    })


def read_state() -> dict:
    return read_json(_root() / "status.json")


def needs_sync(target: date) -> bool:
    state = read_state()
    return state.get("status") != "complete" or str(state.get("target", "")) < target.isoformat()


def _fetch_pool(codes, start: str, end: str, workers: int, pace: float, stream) -> tuple[list, int]:
    failures = []
    imported = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(sync_one, code, start, end, pace, INTERVAL, True): code
            for code in codes
        }
        for n, future in enumerate(as_completed(futures), 1):
            result = future.result()
            stream.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
            stream.flush()
            imported += result["rows"]
            if result["status"] != "ok":
                failures.append(result)
            if n % 100 == 0 or n == len(codes):
                logger.info("30F进度 %s/%s, 行数%s, 失败/空%s", n, len(codes), imported, len(failures))
    return failures, imported


def _final_audit(codes, start: str, end: str) -> dict:
    audit = store.listed_audit(codes, start, end, interval=INTERVAL)
    store.flag_intraday_gaps(audit["gaps_against_daily"], SOURCE, start, end, interval=INTERVAL)
    return audit


@observed("intraday_30f_sync", "30F分钟K线增量")
def run_incremental(target: date, *, workers: int = 4, pace: float = .3) -> dict:
    """Post-close gap repair over a five-trading-day overlap window."""
    get_config()
    ensure_intraday_schema()
    start = _overlap_start(target)
    codes = _current_codes(target)
    with file_lock(_root() / "sync.lock") as acquired:
        if not acquired:
            return {"status": "busy", "target": target.isoformat()}
        _write_state(status="running", stage="gaps", target=target.isoformat(),
                     start=start.isoformat())
        pending, _ = pending_for_incremental(codes, start, target)
        run_id = datetime.now(SHANGHAI).strftime("%Y%m%dT%H%M%S")
        ledger = _root() / f"{run_id}_incremental.jsonl"
        failures = []
        imported = 0
        with ledger.open("w", encoding="utf-8") as stream:
            failures, imported = _fetch_pool(
                pending, start.isoformat(), target.isoformat(), workers, pace, stream)
        audit = _final_audit(codes, start.isoformat(), target.isoformat())
        healthy = (
            not failures
            and not audit["gaps_against_daily"]
            and not audit["invalid_grid"]
            and not audit["reference_gaps"]
        )
        status = "complete" if healthy else "error"
        _write_state(status=status, stage="done", target=target.isoformat(),
                     start=start.isoformat(), pending=len(pending),
                     imported=imported, failures=len(failures),
                     last_success=target.isoformat() if healthy else read_state().get("last_success"))
        report = {
            **audit, "target": target.isoformat(), "start": start.isoformat(),
            "universe": len(codes), "pending": len(pending), "imported": imported,
            "failures": failures[:50], "ledger": str(ledger),
        }
        write_json(_root() / f"{target}_incremental_audit.json", report)
        logger.info("30F增量 %s: 待抓%s 失败%s 缺根%s", target, len(pending),
                    len(failures), len(audit["gaps_against_daily"]))
        return {"status": status, "target": target.isoformat(), "universe": len(codes),
                "pending": len(pending), "imported": imported,
                "failures": len(failures), "missing": len(audit["gaps_against_daily"]),
                "reference_gaps": len(audit["reference_gaps"]),
                "invalid_grid": audit["invalid_grid"]}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="非ST上市池原生30分钟K线入库：审计完整才记ok，断点按股续跑")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", default=datetime.now(SHANGHAI).date().isoformat())
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--pace", type=float, default=.3)
    parser.add_argument("--code", action="append", help="只同步指定股票，可多次传入")
    parser.add_argument("--limit", type=int, default=0, help="仅供首次小批量验证；0表示整个股票池")
    parser.add_argument("--retry-all", action="store_true", help="重抓全部（含已完成），验证幂等")
    parser.add_argument("--refresh-universe", action="store_true", help="重新冻结当前上市名单")
    parser.add_argument("--incremental", action="store_true",
                        help="按最近5个交易日实际缺口补抓（调度同款入口）")
    args = parser.parse_args()
    if not 1 <= args.workers <= 6 or args.pace < 0:
        parser.error("workers 必须为1~6，pace不得为负")
    start = datetime.strptime(args.start, "%Y-%m-%d").date()
    end = datetime.strptime(args.end, "%Y-%m-%d").date()
    if start > end:
        parser.error("开始日期晚于结束日期")
    get_config()
    ensure_intraday_schema()

    if args.incremental:
        result = run_incremental(end, workers=args.workers, pace=args.pace)
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0 if result["status"] == "complete" else 1

    universe = frozen_universe(refresh=args.refresh_universe)
    members = universe["members"]
    codes = _codes_for(members, end)
    if args.code:
        codes = [c.upper() for c in args.code]
    else:
        done = set() if args.retry_all else store.completed_codes(
            SOURCE, INTERVAL, args.start, args.end)
        codes = [c for c in codes if c not in done]
    if args.limit:
        codes = codes[:args.limit]

    run_id = datetime.now(SHANGHAI).strftime("%Y%m%dT%H%M%S")
    ledger = _root() / f"{run_id}.jsonl"
    _root().mkdir(parents=True, exist_ok=True)
    logger.info("30F回补: 冻结名单%s(%s), 本轮%s, %s~%s", len(members),
                universe.get("snapshot_date"), len(codes), args.start, args.end)
    with file_lock(_root() / "sync.lock") as acquired:
        if not acquired:
            print(json.dumps({"status": "busy",
                              "hint": "另一个30F任务正在运行，可稍后重试"}))
            return 1
        with ledger.open("w", encoding="utf-8") as stream:
            failures, imported = _fetch_pool(
                codes, args.start, args.end, args.workers, args.pace, stream)
        audited = codes if args.code else _codes_for(members, end)
        audit = _final_audit(audited, args.start, args.end)
    report = {
        **audit, "start": args.start, "end": args.end,
        "universe_frozen_at": universe.get("frozen_at"),
        "universe_snapshot_date": universe.get("snapshot_date"),
        "universe": len(members), "attempted": len(codes), "imported": imported,
        "failures": failures[:100], "ledger": str(ledger),
    }
    report_path = _root() / f"{run_id}_audit.json"
    write_json(report_path, report)
    print(json.dumps({"report": str(report_path), **audit["counts"],
                      "failures": len(failures)}, ensure_ascii=False, default=str))
    return 1 if failures or audit["gaps_against_daily"] or audit["invalid_grid"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
