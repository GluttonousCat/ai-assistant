"""Acceptance audit for native 30F bars: coverage buckets, 60F merge check.

Read-only: classification combines the frozen listing snapshot, the trading
calendar, daily volume and Tushare suspensions. Empty provider responses are
never counted as suspensions; unverifiable days stay visible as pending.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from core.config import get_config
from core.local_state import write_json
from core.logger import get_logger
from storage.repositories import intraday_audit
from storage.repositories.intraday_audit import day_histogram
from storage.repositories.market import read_bars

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
    summary = intraday_audit.interval_coverage_summary(30, start, end)
    buckets = {}
    for bucket in ("partial", "traded_zero_bars", "daily_row_missing"):
        rows = intraday_audit.interval_coverage_details(30, start, end, bucket)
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


def samples(codes: list[str], start: str, end: str) -> dict:
    """Read back stored 30F and native 60F for eyeball verification."""
    out = {}
    for code in codes:
        out[code] = {
            "30f": read_bars(code, start, end, period=30, limit=1000),
            "60f": read_bars(code, start, end, period=60, limit=1000),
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
    root = Path(get_config().root_dir) / "output" / "market" / "intraday_30f"
    run_id = datetime.now(SHANGHAI).strftime("%Y%m%dT%H%M%S")

    report = coverage(args.start, args.end)
    if not args.skip_reconcile:
        report["merge_vs_native_60f"] = intraday_audit.compare_30f_merge_60f(args.start, args.end)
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
