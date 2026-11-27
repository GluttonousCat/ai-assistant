"""Measure hourly watch coverage and subsequent prices on a frozen market panel."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.trend.hourly_watch import watch_events
from skills.trend.volume_trend import hourly_trend_signals
from tools.market.trend_data import adjust_prices
from tools.market.universe import strategy_member
from workflows.quant.studies.provenance import digest


OLD = {"低位反转", "放量突破", "首次缩量回踩守稳"}
NEW = {"缩量回调再启动", "筑底后突破"}
SLOTS = ("10:30", "11:30", "14:00", "15:00")


def _stock(code, hour, daily, calendar):
    hour, hi = adjust_prices(hour)
    daily, di = adjust_prices(daily)
    if hi or di:
        return [], hi or di
    daily.index = pd.DatetimeIndex(daily.bar_end).normalize()
    # Match the live scan's prior-session cutoff and last 20 observed daily bars.
    liquid = daily.amount.rolling(20).mean().reindex(calendar).shift().ge(30_000_000)
    if not liquid.any():
        return [], "insufficient_liquidity_history"
    days = daily.reindex(calendar)
    observed = days.volume.gt(0) & days.close.notna() & days.open.notna()
    complete = observed.rolling(5).sum().shift(-5).eq(5)
    forward = (100 * (days.close.shift(-5) / days.open.shift(-1) - 1)).where(complete)
    # Limit prices are raw; recover the next session's raw open on that basis.
    raw_open = days.open * days.raw_close / days.close
    limits = pd.to_numeric(days.up_limit, errors="coerce")
    limit_open = (raw_open >= limits - 1e-6).where(limits.notna()).shift(-1)
    frame = hourly_trend_signals(hour, hour.iloc[:0], pd.DataFrame())
    times = pd.DatetimeIndex(frame.bar_end)
    slot = pd.Series(times.strftime("%H:%M"), index=times)
    ordinal = slot.groupby(times.normalize()).cumcount()
    expected = ordinal.map(dict(enumerate(SLOTS)))
    prefix = slot.eq(expected).groupby(times.normalize()).cummin()
    rows = []
    for event in watch_events(frame):
        at = pd.Timestamp(event["at"])
        day = at.normalize()
        if day not in liquid.index or not liquid.at[day] or not prefix.at[at]:
            continue
        if event["label"] not in OLD | NEW:
            raise ValueError(f"Unclassified watch label: {event['label']}")
        rows.append((code, day, event["label"], event["risk_pct"], forward.at[day], limit_open.at[day]))
    return rows, None


def _shard(spec, *, panel, calendar, hashes):
    path = panel / spec["file"]
    if digest(path) != hashes[spec["id"]]:
        raise ValueError(f"Frozen shard changed: {path.name}")
    data = pd.read_pickle(path)
    if [m["ts_code"] for m in data["members"]] != spec["codes"]:
        raise ValueError(f"Frozen membership mismatch: {path.name}")
    frames = data.pop("frames")
    hour = frames["60F"].groupby("ts_code", sort=False)
    daily = frames["1D"].groupby("ts_code", sort=False)
    del frames
    rows, issues = [], Counter()
    members = [m["ts_code"] for m in data["members"] if strategy_member(m)]
    for code in members:
        if code not in hour.indices or code not in daily.indices:
            issues["missing_bars"] += 1
            continue
        added, issue = _stock(code, hour.get_group(code), daily.get_group(code), calendar)
        rows.extend(added)
        if issue:
            issues[issue] += 1
    return rows, issues, len(members)


def _summary(events):
    daily = events.drop_duplicates(["code", "day"])
    move = pd.to_numeric(daily.forward_pct, errors="coerce").dropna()
    stop_risk = events.groupby(["code", "day"]).risk_pct.min()
    return {
        "events": len(events), "stock_days": len(daily), "stocks": daily.code.nunique(),
        "stock_days_only_above_4pct_risk": int(stop_risk.gt(4).sum()),
        "forward_observed": len(move), "forward_missing": len(daily) - len(move),
        "next_open_at_upper_limit": int(daily.loc[move.index, "limit_open"].eq(True).sum()),
        "positive": int(move.gt(1e-8).sum()), "negative": int(move.lt(-1e-8).sum()),
        "flat": int(move.abs().le(1e-8).sum()),
        "mean_pct": round(move.mean(), 4) if len(move) else None,
        "median_pct": round(move.median(), 4) if len(move) else None,
    }


def summarize(rows, calendar):
    frame = pd.DataFrame(rows, columns=["code", "day", "label", "risk_pct", "forward_pct", "limit_open"])
    frame["day"] = pd.to_datetime(frame.day)
    old = frame.label.isin(OLD)
    existing = pd.MultiIndex.from_frame(frame.loc[old, ["code", "day"]])
    incremental = ~old & ~pd.MultiIndex.from_frame(frame[["code", "day"]]).isin(existing)
    groups = {"old_hourly_watches": old, "new_labels": ~old, "incremental_stock_days": incremental}
    for label in sorted(NEW):
        groups[label] = frame.label.eq(label)
    periods = {"all": np.ones(len(frame), dtype=bool)}
    quarters = frame.day.dt.to_period("Q")
    periods.update({str(q): quarters.eq(q) for q in calendar.to_period("Q").unique()})
    return {
        period: {group: _summary(frame.loc[dates & members]) for group, members in groups.items()}
        for period, dates in periods.items()
    }


def run(panel, workers=3, chunks=None):
    manifest = read_json(panel / "manifest.json", strict=True)
    completed = read_json(panel / "complete.json", strict=True)
    if digest(panel / "manifest.json") != completed["manifest_sha256"]:
        raise ValueError("Frozen manifest changed")
    calendar = pd.DatetimeIndex(manifest["calendar"])
    specs = manifest["chunks"][:chunks]
    process = partial(_shard, panel=panel, calendar=calendar, hashes=completed["chunks"])
    rows, skipped, count = [], Counter(), 0
    with ProcessPoolExecutor(max_workers=workers) as executor:
        for found, issues, size in executor.map(process, specs):
            rows.extend(found)
            skipped.update(issues)
            count += size
    return {
        "start": manifest["start"], "end": manifest["end"], "pool": count,
        "shards": len(specs), "expected_shards": len(manifest["chunks"]), "excluded": dict(skipped),
        "manifest_sha256": completed["manifest_sha256"],
        "cohort": "Frozen surviving SH/SZ non-ST members; old means published hourly watch rules.",
        "outcome": "Adjusted D+1 open to D+5 close, requiring all five exchange sessions. "
                   "Gross event returns without fill or portfolio simulation.",
        "periods": summarize(rows, calendar),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--workers", default=3, type=int)
    parser.add_argument("--chunks", type=int, help="Limit shards for a smoke run")
    args = parser.parse_args()
    if args.workers < 1 or (args.chunks is not None and args.chunks < 1):
        parser.error("Workers and chunks must be positive")
    report = run(args.panel, args.workers, args.chunks)
    write_json(args.output, report)
    print(f"{report['pool']} stocks across {report['shards']} shards: {args.output}")


if __name__ == "__main__":
    main()
