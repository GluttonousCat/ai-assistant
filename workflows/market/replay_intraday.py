"""Rebuild archived hourly observations from their frozen pools and causal inputs."""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from math import isfinite
from pathlib import Path
import re

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from skills.trend.base_confirmation import confirmation_today
from skills.trend.hourly_watch import watch_events
from skills.trend.intraday import observe
from skills.trend.mtf import MtfConfig, minute_context
from skills.trend.release_screen import observe_session
from skills.trend import family_risk_limit
from skills.trend.resonance import benchmark_for, sector_context
from skills.trend.volume_trend import hourly_trend_signals
from tools.kline.calendar import get_last_trading_day
from tools.market.trend_data import adjust_prices, hourly_returns, scan_inputs, scan_daily_inputs
from tools.market.universe import strategy_member
from workflows.market.collect_intraday import SLOTS
from workflows.market.rebuild_history import MAX_ENTRY_RISK_PCT, VERSION, frozen_config
from workflows.market.scan_intraday import build_report, publish_report, save_files
from workflows.quant.inputs.v4_universe import START
from workflows.quant.studies.provenance import digest


def rounds(root):
    found = {}
    for folder in sorted(root.iterdir()):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_(1030|1130|1400|1500)", folder.name):
            continue
        manifest = read_json(folder / "collection.json", strict=True)
        audit = read_json(folder / "audit.json", strict=True)
        if not audit or not manifest or manifest.get("limited"):
            continue
        day, clock = audit["day"], audit["cutoff"]
        if f"{day}_{clock.replace(':','')}" != folder.name or manifest["cutoff"] != clock or manifest["day"] != day:
            raise ValueError(f"Round identity mismatch: {folder.name}")
        members = {m["ts_code"]: m for m in manifest["universe"] if strategy_member(m)}
        failures = {record["ts_code"] for record in audit["failed"]}
        failed = set(members).intersection(failures)
        if (not members or audit["total"] != len(manifest["universe"])
                or audit["complete"] + len(failures) != audit["total"] or len(failed) > .05 * len(members)):
            raise ValueError(f"Incomplete collection: {folder.name}")
        prior = str(get_last_trading_day(day))
        found[folder.name] = (f"{day} {clock}:00", f"{prior} 15:00:00", members, failed, manifest["snapshot_run_id"])
    return found


def _observations(hour, daily, slots):
    hour = hour.sort_values("bar_end")
    daily = daily.sort_values("bar_end")
    daily_cutoff = max(previous for _, _, previous in slots)
    closed_daily = daily.loc[daily.bar_end.le(daily_cutoff)]
    _, issue = adjust_prices(closed_daily)
    times = pd.DatetimeIndex(hour.bar_end)
    average = pd.to_numeric(closed_daily.set_index("bar_end").amount, errors="coerce").rolling(20).mean()
    floor = MAX_ENTRY_RISK_PCT
    cfg = MtfConfig(fresh_reversal=True, reversal_cycle_reset=True, max_risk_pct=floor)
    result = {}
    for clock_slots in _by_anchor(hour, times, slots).values():
        # Match the live adjustment directly on the last prefix sharing this factor.
        bars, hourly_issue = adjust_prices(hour.iloc[:max(i for _, _, _, i in clock_slots) + 1])
        if issue or hourly_issue:
            config = frozen_config()
            for key, cutoff, previous, i in clock_slots:
                result[key] = observe(hour.iloc[:i + 1], daily.loc[daily.bar_end.le(previous)],
                                      cutoff, previous, config)
            continue
        features = hourly_trend_signals(bars, bars.iloc[:0], pd.DataFrame(), max_entry_risk_pct=floor)
        notices = defaultdict(list)
        for event in watch_events(features, max_entry_risk_pct=floor):
            notices[event["at"][:10]].append(event)
        context = None
        for key, cutoff, previous, i in clock_slots:
            if previous not in average.index:
                continue
            result[key] = {"status": "filtered"}
            liquidity = average.at[previous]
            if not liquidity >= 30_000_000 or i < 23:
                continue
            begin = times.searchsorted(cutoff.normalize())
            today = features.iloc[begin:i + 1]
            if today.close.ge(today.open).any():
                observed = [e for e in notices[str(cutoff.date())] if e["at"] <= cutoff.isoformat()]
                result[key] = observe_session(today, observed, cutoff, liquidity, floor)
            if today.close.gt(today.ceiling8).any():
                if context is None:
                    context = minute_context(bars, cfg)
                confirmation = confirmation_today(context.iloc[:i + 1], cfg)
                if confirmation:
                    result[key]["base_confirmation"] = confirmation
    return result


def _by_anchor(hour, times, slots):
    groups = defaultdict(list)
    for key, cutoff, previous in slots:
        if cutoff in times:
            i = times.get_loc(cutoff)
            groups[hour.adj_factor.iat[i]].append((key, cutoff, previous, i))
    return groups


def _shard(args):
    codes, targets, output = args
    get_config()
    end = str(max(t for slots in targets.values() for _, t, _ in slots))
    hourly = scan_inputs(codes, START, end)
    daily = scan_daily_inputs(codes, START, end)
    hours = dict(tuple(hourly.groupby("ts_code"))) if not hourly.empty else {}
    days = dict(tuple(daily.groupby("ts_code"))) if not daily.empty else {}
    rows = {}
    for code in codes:
        if code in hours and code in days:
            rows[code] = _observations(hours[code], days[code], targets[code])
    write_json(output, rows)
    return len(codes)


def source_hashes(root, cohort):
    return {key: {name: digest(root / key / name) for name in ("collection.json", "audit.json")}
            for key in cohort}


def prepare(root, stage, workers):
    cohort = rounds(root)
    write_json(stage / "complete.json", {"status": "preparing"})
    write_json(stage / "sources.json", source_hashes(root, cohort))
    targets = defaultdict(list)
    for key, (end, previous, members, bad, _) in cohort.items():
        for code in members.keys() - bad:
            targets[code].append((key, pd.Timestamp(end), pd.Timestamp(previous)))
    codes = sorted(targets)
    if not codes:
        raise ValueError("No complete archived round")
    stage.mkdir(parents=True, exist_ok=True)
    tasks = []
    for i in range(0, len(codes), 40):
        group = codes[i:i + 40]
        tasks.append((group, {code: targets[code] for code in group}, stage / f"stock-{i:05}.json"))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(_shard, tasks):
            pass
    write_json(stage / "complete.json", {"version": VERSION, "stocks": len(codes),
                                         "shards": [task[2].name for task in tasks]})


def _market(members, cutoff, previous, prices, sectors):
    stamp = pd.Timestamp(cutoff)
    day = stamp.strftime("%Y%m%d")
    active = sectors.loc[sectors.in_date.le(day) & (sectors.out_date.isna() | sectors.out_date.ge(day))]
    unambiguous = active.groupby("ts_code").l2_code.transform("nunique").eq(1)
    industries = active[unambiguous].set_index("ts_code").l2_name.to_dict()
    boards = {benchmark_for(code) for code in members}
    changes = {}
    for code in boards:
        close, base = float(prices.at[stamp, code]), float(prices.at[pd.Timestamp(previous), code])
        if not all(isfinite(p) and p > 0 for p in (base, close)):
            raise ValueError(f"Invalid index close for {code} at {cutoff}")
        changes[code] = (close / base - 1) * 100
    slot = SLOTS.index(cutoff[11:16])
    last = previous if not slot else f"{cutoff[:10]} {SLOTS[slot - 1]}:00"
    moves = hourly_returns(list(members), cutoff, previous[:10], last)
    context, breadth = sector_context(members.values(), moves, industries, changes, hourly_rotation=True)
    return context, {**breadth, "cutoff": cutoff, "prior_session": previous[:10], "index_returns": changes,
                     "aligned_stocks": len(context)}


def _verify(report):
    if (not report["historical_replay"] or report["strategy_version"] != VERSION
            or report["source_snapshot_run_id"] or report["followup_status"] != "source_unavailable"):
        raise ValueError("Invalid historical replay provenance")
    candidates = {code for code, state in report["scan_status"].items() if state == "candidate"}
    if (report["universe"] != len(report["scan_status"]) or len(report["data"]) != len(candidates)
            or candidates != {row["ts_code"] for row in report["data"]}
            or report["collected"] != sum(report["statuses"].values())):
        raise ValueError(f"Inconsistent member status at {report['run_id']}")
    for row in report["data"]:
        limit = family_risk_limit(MAX_ENTRY_RISK_PCT, row["pattern"])
        if (row["eligible"] or not row["score"] > report["minimum_score"]
                or not 0 < row["risk_pct"] <= limit or row["max_entry_risk_pct"] != limit):
            raise ValueError(f"Invalid candidate at {report['run_id']}: {row['ts_code']}")
    for event in report["hourly_watches"]:
        permitted = event["support"] > 0 and 0 < event["risk_pct"] <= event["max_entry_risk_pct"]
        if event["at"].replace("T", " ") > report["as_of"] or permitted != event["within_risk"]:
            raise ValueError(f"Invalid hourly watch at {report['run_id']}: {event['ts_code']}")


def rebuild(root, stage, reference):
    cohort = rounds(root)
    complete = read_json(stage / "complete.json", strict=True)
    ref = read_json(reference / "inputs.json", strict=True)
    if read_json(stage / "sources.json", strict=True) != source_hashes(root, cohort):
        raise ValueError("Archived collection audit or membership changed")
    if complete.get("version") != VERSION or any(digest(reference / f) != h for f, h in ref["files"].items()):
        raise ValueError("Frozen strategy or reference inputs changed")
    if any(not ref["start"] <= prior[:10] <= end[:10] <= ref["end"] for end, prior, *_ in cohort.values()):
        raise ValueError("Reference dates do not cover the archived rounds")
    prices = pd.read_pickle(reference / "indices.pkl").pivot(index="bar_end", columns="ts_code", values="close")
    sectors = pd.read_csv(reference / "sectors.csv.gz", dtype=str)
    stocks = {}
    for name in complete["shards"]:
        path = stage / name
        if not path.is_file() or not re.fullmatch(r"stock-\d{5}\.json", name):
            raise ValueError("Missing stock partition")
        shard = read_json(path, strict=True)
        if shard.keys() & stocks.keys():
            raise ValueError("Overlapping stock partitions")
        stocks.update(shard)
    reports = {}
    frozen_pool = set().union(*(members.keys() - bad for _, _, members, bad, _ in cohort.values()))
    if complete["stocks"] != len(frozen_pool) or not set(stocks).issubset(frozen_pool):
        raise ValueError("Archived pools changed after preparation")
    config = dict(frozen_config(), reconstructed=True)
    snapshot = {"metadata": {"start": START, "config": config}, "run_id": None, "version": VERSION}
    for key, (cutoff, prior, members, bad, source_id) in cohort.items():
        rows = [{**member, **stocks.get(code, {}).get(key, {"status": "data_missing"})}
                for code, member in members.items() if code not in bad]
        context, breadth = _market(members, cutoff, prior, prices, sectors)
        previous = [r for r in reports.values() if r["as_of"] == prior or r["as_of"][:10] == cutoff[:10]]
        audit = {"total": len(members), "complete": len(rows)}
        report = build_report(rows, snapshot, {"snapshot_run_id": source_id}, audit,
                              key, cutoff, prior, bad, context, breadth, previous)
        report.update(historical_replay=True, followup_status="source_unavailable", follow_up=[],
                      replay_reference=ref, note="历史重算。仅使用本轮已收盘的行情。当时没有已发布的本版盘后名单，缺少历史跟踪来源。")
        _verify(report)
        target = stage / "derived" / key
        target.mkdir(parents=True, exist_ok=True)
        save_files(report, target)
        reports[key] = {k: report[k] for k in ("run_id", "as_of", "scan_status", "data")}
    return list(reports)


def publish(root, stage, keys):
    root = root.resolve(strict=True)
    latest = None
    for key in keys:
        destination = (root / key).resolve(strict=True)
        if destination.parent != root or destination.name != key:
            raise ValueError("Unexpected archive directory")
        with file_lock(destination / "analysis.lock") as acquired:
            if not acquired:
                raise RuntimeError(f"Another scan is active for {key}")
            files = ["report.html", "candidates.csv", "report.json"]
            if any((destination / name).is_symlink() for name in files):
                raise ValueError("Unexpected archive link")
            old = read_json(destination / "report.json", strict=True)
            if old.get("strategy_version") not in {
                None, VERSION, "60f-resonance-v1.4", "60f-resonance-v1.3", "60f-resonance-v1.2",
                "60f-resonance-v1.1", "60f-dual-volume-v1.0", "60f-v4-dual-volume-regime-1",
            }:
                raise ValueError(f"Archive version falls outside the v1.5 reconstruction: {key}")
            if old.get("strategy_version") == VERSION and not old.get("historical_replay"):
                continue
            source = stage / "derived" / key
            report = read_json(source / "report.json", strict=True)
            _verify(report)
            for name in files:
                (source / name).replace(destination / name)
            write_json(destination / "analysis_progress.json", {
                "completed": report["collected"], "total": report["collected"], "historical_replay": True,
            })
            latest = report
    if latest:
        publish_report(latest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--publish-from", type=Path, metavar="REFERENCE",
                        help="Build and publish archived results from prepared stocks and dated reference inputs")
    args = parser.parse_args()
    root = Path(get_config().root_dir) / "output" / "market" / "intraday_watch"
    with file_lock(args.stage / "replay.lock") as acquired:
        if not acquired:
            raise RuntimeError("The preparation directory is in use")
        if args.publish_from:
            keys = rebuild(root, args.stage, args.publish_from)
            publish(root, args.stage, keys)
        else:
            prepare(root, args.stage, args.workers)


if __name__ == "__main__":
    main()
