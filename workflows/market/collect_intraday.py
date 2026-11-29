"""Collect a fixed, completed intraday prefix, separate from end-of-day state."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
import time
from threading import Event
from zoneinfo import ZoneInfo

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.observability import observed, task_progress
from storage.repositories.market import grid_times, save_closed_prefix
from storage.repositories.trend import save_adjustments
from tools.market.adjustments import fetch_adjustments
from tools.market.sina_transport import fetch_sina_history
from tools.market.trend_data import load_dashboard, scan_half_inputs, scan_universe, visible_close_snapshot
from tools.market.universe import fetch_listed_universe, strategy_member

logger = get_logger(__name__)
SLOTS = tuple(grid_times(60))
HALF_GRACE_SECONDS = 20


def session_manifest(root, day):
    """Freeze one universe and pre-session strategy source across all four slots."""
    path = root / day / "session.json"
    with file_lock(path.with_suffix(".lock")) as acquired:
        if not acquired:
            raise RuntimeError("当天盘中任务正在初始化")
        manifest = read_json(path, strict=True)
        if manifest:
            return manifest
        # Preserve the source already used by a manually collected morning run.
        for slot in SLOTS:
            existing = read_json(root / f"{day}_{slot.replace(':', '')}" / "collection.json", strict=True)
            if existing and not existing.get("limited"):
                manifest = {k: existing[k] for k in ("day", "snapshot_run_id", "universe")}
                break
        if not manifest:
            first_close = pd.Timestamp(f"{day} {SLOTS[0]}", tz="Asia/Shanghai")
            previous = visible_close_snapshot(day, first_close.to_pydatetime())
            if not previous:
                raise ValueError("首轮截止前没有已发布的盘后策略快照")
            if day == datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat():
                listed = fetch_listed_universe().set_index("ts_code").name.to_dict()
                members = [{**m, "name": listed[m["ts_code"]]} for m in scan_universe(day, listed=True)
                           if m.get("ts_code") in listed]
            else:
                members = scan_universe(day, listed=True, exact_listed=True)
            universe = [m for m in members if strategy_member(m)]
            if not universe:
                raise ValueError("沪深非ST名单与盘后行情池无交集")
            manifest = {"day": day, "snapshot_run_id": previous["run_id"], "universe": universe}
        snapshot = load_dashboard(manifest["snapshot_run_id"], False)
        if not snapshot or snapshot["metadata"].get("reconstructed"):
            raise ValueError("盘中采集需要可核验的实盘来源快照")
        daily_end = snapshot["metadata"].get("timeframes", {}).get("1D", {}).get("as_of", snapshot["as_of"])
        if pd.Timestamp(daily_end) >= pd.Timestamp(day):
            raise ValueError("盘中源快照必须早于当天日K")
        write_json(path, manifest)
        return manifest


def closed_prefix(frame, day, cutoff, now, *, period=60):
    boundary = pd.Timestamp(f"{day} {cutoff}:00")
    clock = pd.Timestamp(now)
    if clock.tzinfo:
        clock = clock.tz_convert("Asia/Shanghai").tz_localize(None)
    if boundary > clock:
        raise ValueError(f"请求的{period}F尚未收盘")
    expected = pd.DatetimeIndex([f"{day} {slot}" for slot in grid_times(period) if slot <= cutoff])
    stamps = pd.to_datetime(frame.bar_end)
    filtered = frame.loc[stamps.between(boundary.normalize(), boundary)].copy()
    if not pd.DatetimeIndex(filtered.bar_end).equals(expected):
        raise ValueError(f"今天的已完成{period}F前缀缺根或时点不符")
    return filtered


def _fetch_prefix(code, period, day, cutoff, now, factor_codes, stop=None):
    outcome = {"ts_code": code, "status": "error", "rows": 0}
    if code not in factor_codes:
        return {**outcome, "error_type": "MissingAdjustment"}
    for attempt in range(2):
        if stop is not None and stop.is_set():
            return {**outcome, "error_type": "TimeBudget"}
        try:
            raw = fetch_sina_history(code, day, day, period, limit=16 if period == 30 else 8)
            clipped = closed_prefix(raw, day, cutoff, now, period=period)
            save_closed_prefix(clipped)
            return {"ts_code": code, "status": "ok", "rows": len(clipped), "last_bar": str(clipped.bar_end.max()),
                    "discarded_later": int((raw.bar_end > pd.Timestamp(f"{day} {cutoff}")).sum())}
        except Exception as error:
            outcome["error_type"] = type(error).__name__
            if attempt == 0:
                time.sleep(1)
    return outcome


@contextmanager
def _collect_halves(members, day, cutoff, now, factor_codes, workers, *, timeout=HALF_GRACE_SECONDS):
    """Fetch native pairs alongside the hourlies without advancing the EOD checkpoint."""
    codes = [m["ts_code"] for m in members]
    boundary = pd.Timestamp(f"{day} {cutoff}")
    expected = [pd.Timestamp(f"{day} {slot}") for slot in grid_times(30) if slot <= cutoff]
    try:
        cached = scan_half_inputs(codes, day, str(boundary))
    except Exception as error:
        logger.warning("盘中30F缓存读取失败，按逐股采集重试：%s", type(error).__name__)
        cached = pd.DataFrame()
    ready = set()
    if not cached.empty:
        ready = {code for code, stamps in cached.groupby("ts_code").bar_end
                 if list(stamps) == expected and code in factor_codes}
    stop = Event()
    summary = {"complete": len(ready), "cached": len(ready), "total": len(codes), "failed": []}

    def fetch(code):
        outcome = _fetch_prefix(code, 30, day, cutoff, now, factor_codes, stop)
        stop.wait(.2)
        return outcome

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(fetch, code): code for code in codes if code not in ready}
        try:
            yield summary
            if jobs:
                wait(jobs, timeout=timeout)
        finally:
            stop.set()
            for future in jobs:
                future.cancel()
    for future, code in jobs.items():
        outcome = ({"ts_code": code, "error_type": "TimeBudget"} if future.cancelled() else future.result())
        if outcome.get("status") == "ok":
            summary["complete"] += 1
        else:
            summary["failed"].append(outcome)


@observed("intraday_collect", "盘中60F行情采集")
def collect(day, cutoff="11:30", workers=4, limit=0):
    cfg = get_config()
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    if cutoff not in SLOTS or day != str(now.date()) or pd.Timestamp(f"{day} {cutoff}") > pd.Timestamp(now).tz_localize(None):
        raise ValueError("仅采集今天已经完成的原生60F时点")
    root = Path(cfg.root_dir) / "output" / "market" / "intraday_watch"
    run_id = f"{day}_{cutoff.replace(':', '')}"
    folder = root / "samples" / f"{run_id}_{limit}" if limit else root / run_id
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock(folder / "collection.lock") as acquired:
        if not acquired:
            raise RuntimeError("已有同批盘中采集在运行")
        manifest = read_json(folder / "collection.json", strict=True)
        if manifest and (limit or not manifest.get("limited")):
            members = manifest["universe"]
        else:
            session = session_manifest(root, day)
            members = session["universe"]
            if limit:
                members = members[:limit]
            manifest = {**session, "cutoff": cutoff, "universe": members, "limited": bool(limit)}
            write_json(folder / "collection.json", manifest)
        factors = fetch_adjustments(day=day)
        if factors.empty:
            raise ValueError("今日真实因子尚不可得，未使用昨日因子填充")
        save_adjustments(factors)
        factor_codes = set(factors.ts_code)
        outcomes, pending = [], []
        for member in members:
            cached = read_json(folder / "bars" / (member["ts_code"] + ".json"), strict=True)
            if cached.get("status") == "ok":
                outcomes.append(cached)
            else:
                pending.append(member)

        def one(member):
            code = member["ts_code"]
            outcome = _fetch_prefix(code, 60, day, cutoff, now, factor_codes)
            write_json(folder / "bars" / (code + ".json"), outcome)
            time.sleep(.2)
            return outcome

        logger.info("盘中采集 %s %s: 股票池%s，缓存%s，待采集%s", day, cutoff, len(members), len(outcomes), len(pending))
        task_progress(f"采集 {day} {cutoff} 已完成60F", completed=len(outcomes), total=len(members))
        with (_collect_halves(members, day, cutoff, now, factor_codes, workers) as halves,
              ThreadPoolExecutor(max_workers=workers) as pool):
            futures = [pool.submit(one, member) for member in pending]
            for future in as_completed(futures):
                outcomes.append(future.result())
                if len(outcomes) % 100 == 0 or len(outcomes) == len(members):
                    progress = {"completed": len(outcomes), "total": len(members), "ok": sum(r["status"] == "ok" for r in outcomes), "updated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()}
                    write_json(folder / "progress.json", progress)
                    task_progress(completed=progress["completed"], total=progress["total"])
                    logger.info("盘中采集进度 %s/%s，完整%s", progress["completed"], progress["total"], progress["ok"])
        result = {"day": day, "cutoff": cutoff, "total": len(members), "complete": sum(r["status"] == "ok" for r in outcomes),
                  "rows": sum(r["rows"] for r in outcomes), "failed": [r for r in outcomes if r["status"] != "ok"],
                  "discarded_later": sum(r.get("discarded_later", 0) for r in outcomes), "native_30f": halves}
        write_json(folder / "audit.json", result)
        logger.info("盘中原生30F完整 %s/%s，复用%s", halves["complete"], halves["total"], halves["cached"])
        if result["failed"]:
            task_progress(warning=f"{len(result['failed'])} 只股票采集失败，详见本轮审计")
        return result


def main():
    parser = argparse.ArgumentParser(description="采集今天已完成的60F前缀，不推进盘后同步状态")
    parser.add_argument("--day", default=str(datetime.now(ZoneInfo("Asia/Shanghai")).date()))
    parser.add_argument("--cutoff", choices=SLOTS, default="11:30")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(collect(args.day, args.cutoff, args.workers, args.limit), default=str))


if __name__ == "__main__":
    main()
