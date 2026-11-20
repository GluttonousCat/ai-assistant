"""Acceptance audit for native 30F bars: coverage buckets, 60F merge check.

Read-only: classification combines the frozen listing snapshot, the trading
calendar, daily volume and Tushare suspensions. Empty provider responses are
never counted as suspensions; unverifiable days stay visible as pending.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from zoneinfo import ZoneInfo

from core.config import get_config
from core.local_state import write_json
from core.logger import get_logger
from storage.repositories import market as store

logger = get_logger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
SAMPLE_CODES = ("002916.SZ", "002463.SZ", "002080.SZ")


def _classify_suspensions(details: list[dict]) -> dict:
    """Split daily-row-missing days into confirmed suspensions and the rest."""
    from tools.market.constituents import full_day_suspensions

    by_day: dict[str, list[str]] = {}
    for row in details:
        by_day.setdefault(str(row["cal_date"]), []).append(row["ts_code"])
    confirmed: list[dict] = []
    pending: list[dict] = []
    for day, codes in sorted(by_day.items()):
        try:
            suspended = full_day_suspensions(date.fromisoformat(day))
        except Exception as error:  # noqa: BLE001 - classification is best effort
            logger.warning("停牌查询失败 %s: %s", day, type(error).__name__)
            suspended = None
        matched = sorted(set(codes) & suspended) if suspended is not None else []
        if matched:
            confirmed.append({"day": day, "confirmed": len(matched), "codes": matched[:20]})
        if suspended is None:
            pending.append({"day": day, "codes": len(codes), "reason": "停牌查询失败"})
        else:
            rest = sorted(set(codes) - suspended)
            if rest:
                pending.append({"day": day, "codes": len(rest),
                                "reason": "日线缺行且未确认停牌", "sample": rest[:20]})
    return {"confirmed_suspensions": confirmed, "unexplained": pending}


def coverage(start: str, end: str) -> dict:
    summary = store.interval_coverage_summary(30, start, end)
    buckets = {}
    for bucket in ("partial", "traded_zero_bars", "daily_row_missing"):
        rows = store.interval_coverage_details(30, start, end, bucket)
        buckets[bucket] = rows
        logger.info("覆盖审计 %s: %s", bucket, len(rows))
    report = {
        "start": start, "end": end, "summary": summary,
        "partial_detail": buckets["partial"],
        "traded_zero_bars_detail": buckets["traded_zero_bars"],
        "daily_row_missing_detail": buckets["daily_row_missing"],
        "daily_row_missing_classification": _classify_suspensions(buckets["daily_row_missing"]),
    }
    return report


def day_histogram(day: str) -> dict:
    """Pure bar-count histogram for one day, independent of daily reference."""
    with store.PgClient(read_only=True) as pg:
        def histogram(interval: int) -> list[dict]:
            return pg.fetch_all(
                """SELECT n,count(*) AS stocks FROM (
                     SELECT ts_code,count(*) AS n FROM stock.intraday_bar
                     WHERE interval_minutes=%s AND source='akshare-sina' AND adjustment='none'
                       AND bar_end >= %s::date AND bar_end < %s::date+1
                     GROUP BY ts_code) t GROUP BY n ORDER BY n""",
                (interval, day, day),
            )
        return {
            "day": day,
            "bars_30f": histogram(30),
            "bars_60f": histogram(60),
        }


def samples(codes: list[str], start: str, end: str) -> dict:
    """Read back stored 30F and native 60F for eyeball verification."""
    out = {}
    for code in codes:
        out[code] = {
            "30f": store.read_bars(code, start, end, period=30, limit=1000),
            "60f": store.read_bars(code, start, end, period=60, limit=1000),
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="30F覆盖审计与60F合成对账（只读）")
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", required=True)
    parser.add_argument("--day", help="单独报告某天纯K线直方图（如日线未就绪的当日）")
    parser.add_argument("--samples", nargs="*", default=list(SAMPLE_CODES))
    parser.add_argument("--sample-start", default=None)
    parser.add_argument("--sample-end", default=None)
    parser.add_argument("--skip-reconcile", action="store_true")
    args = parser.parse_args()
    get_config()
    from pathlib import Path

    root = Path(get_config().root_dir) / "output" / "market" / "intraday_30f"
    run_id = datetime.now(SHANGHAI).strftime("%Y%m%dT%H%M%S")

    report = coverage(args.start, args.end)
    if not args.skip_reconcile:
        report["merge_vs_native_60f"] = store.compare_30f_merge_60f(args.start, args.end)
    path = root / f"{run_id}_coverage.json"
    write_json(path, report)
    print(json.dumps({"coverage_report": str(path),
                      "summary": report["summary"],
                      "merge": report.get("merge_vs_native_60f", {}).get("summary")},
                     ensure_ascii=False, default=str))

    if args.day:
        histogram = day_histogram(args.day)
        (root / f"{run_id}_day_{args.day}.json").write_text(
            json.dumps(histogram, ensure_ascii=False, default=str), encoding="utf-8")
        print(json.dumps({"day_histogram": histogram}, ensure_ascii=False, default=str))

    if args.samples and args.sample_start and args.sample_end:
        data = samples(args.samples, args.sample_start, args.sample_end)
        (root / f"{run_id}_samples.json").write_text(
            json.dumps(data, ensure_ascii=False, default=str, indent=1), encoding="utf-8")
        print(json.dumps({"samples": {c: {"30f": len(v["30f"]), "60f": len(v["60f"])}
                                      for c, v in data.items()}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
