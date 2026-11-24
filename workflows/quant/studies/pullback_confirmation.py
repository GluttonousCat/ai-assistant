"""Compare one causal hourly pullback rule across the frozen stock universe."""
import argparse
from collections import Counter, defaultdict
from dataclasses import replace
import json
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.resonance_allocation import allocation
from skills.quant.swing_exit import SwingExit
from skills.quant.v4_native_patterns import HOURS, _grid, _slot_effort
from workflows.quant.backtests.mtf import window_series
from workflows.quant.inputs.swing_bars import attach_bars
from workflows.quant.studies.entry_threshold import holdings
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_replay import select
from workflows.quant.studies.resonance_swing_exit import guarded_context
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def checks(bars):
    """Rows are five completed hours and the trigger, columns O/H/L/C and same-slot effort."""
    if len(bars) != 6 or not np.isfinite(bars).all() or bars.min() <= 0:
        return "missing"
    op, hi, lo, cl, effort = bars.T
    eps = 1e-8 * cl[-1]
    preceding = cl[1:5]
    anchor = 1 + np.flatnonzero(preceding >= preceding.max() - eps)[-1]
    if (anchor == 4 or cl[anchor] <= max(op[anchor], cl[anchor-1]) + eps
            or cl[4] >= cl[anchor] - eps):
        return "no_pullback"
    test_effort = np.median(effort[anchor+1:5])
    if test_effort >= 1 or test_effort >= effort[anchor]:
        return "volume_not_contracting"
    if lo[anchor+1:].min() < lo[anchor] - eps:
        return "support_broken"
    if (effort[5] <= 1 or cl[5] <= max(op[5], hi[4]) + eps
            or cl[5] < (lo[5] + hi[5]) / 2 - eps):
        return "no_price_progress"
    return "confirmed"


def confirmations(panel, spec, bank, days):
    result = {}
    stocks = {s.code: s for s in bank}
    slots = {minute: i for i, minute in enumerate(HOURS)}
    date_index = {d: i for i, d in enumerate(days)}
    for shard in spec["chunks"]:
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError(f"Changed quote shard: {path.name}")
        codes = pd.Index([c for c in shard["codes"] if c in stocks])
        if codes.empty:
            continue
        scale = np.full((len(days), len(codes)), np.nan)
        for j, code in enumerate(codes):
            s = stocks[code]
            rows = days.get_indexer(s.times.normalize())
            if (rows < 0).any():
                raise ValueError("Stock dates absent from trading calendar")
            scale[rows, j] = s.data["scale"]
        raw = pd.read_pickle(path)["frames"]["60F"]
        hour = _grid(raw, codes, days, HOURS, scale)
        effort = _slot_effort(np.where(hour["volume"] > 0, hour["volume"], np.nan))
        for j, code in enumerate(codes):
            bars = np.column_stack([hour[k][:, j] for k in ("open", "high", "low", "close")] + [effort[:, j]])
            for leg in {t["leg"] for t in stocks[code].signals if t["family"] == "trend_pullback"}:
                stamp = pd.Timestamp(leg)
                i = 4 * date_index[stamp.normalize()] + slots[stamp.hour * 60 + stamp.minute]
                result[code, leg] = checks(bars[max(0, i-5):i+1])
    return result


def control_pullbacks(trades, evidence):
    rows = [{"reason": evidence[t["ts_code"], t["leg"]], "net_pnl": t["pnl"]}
            for t in trades if t["family"] == "trend_pullback"]
    frame = pd.DataFrame(rows)
    return frame.groupby("reason").net_pnl.agg(trades="size", net_pnl="sum").to_dict("index")


def run(panel, reference, output, bank, ctx):
    output.mkdir(parents=True, exist_ok=True)
    official = reference / "hourly_participation"
    frozen = read_json(official / "results.json", strict=True)
    inputs = frozen["inputs"]
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != inputs[key]:
            raise ValueError(f"Changed v1.3 input: {key}")
    for name, checksum in read_json(reference / "inputs.json", strict=True)["files"].items():
        if digest(reference / name) != checksum:
            raise ValueError(f"Changed historical reference: {name}")
    spec = read_json(panel / "manifest.json", strict=True)
    evidence = confirmations(panel, spec, bank, ctx.clock.normalize())
    print("Classified hourly pullbacks", dict(Counter(evidence.values())), flush=True)
    books = {name: defaultdict(list) for name in ("v1_3", "half_probe", "volume", "volume_half_probe")}
    counted = Counter()
    def compare(day, groups, stats, control):
        candidates = []
        for stock, signals in groups:
            kept = []
            for s in signals:
                if s["family"] == "trend_pullback":
                    reason = evidence[stock.code, s["leg"]]
                    counted[reason] += 1
                    if reason != "confirmed":
                        continue
                kept.append(s)
            if kept:
                candidates.append((stock, kept))
        prior = day in ctx.prior_entries
        for name, orders in (("v1_3", control), ("half_probe", allocation(groups, stats, prior, weak_index_probe=True)),
                             ("volume", allocation(candidates, stats, prior)),
                             ("volume_half_probe", allocation(candidates, stats, prior, weak_index_probe=True))):
            for code, s in orders.items():
                books[name][code].append(s)
    _, ctx, eligible, _ = select(panel, reference, bank, ctx, spec, leadership=True, hourly_rotation=True,
                                 compare_allocation=compare)
    used = set().union(*(b.keys() for b in books.values()))
    stocks = attach_bars(panel, [replace(s, signals=[]) for s in bank if s.code in used])
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    old = read_json(official / "hourly_full.json", strict=True)
    rule = SwingExit(**old["swing_exit"])
    periods = {"full": ctx.clock}
    for quarter in ctx.clock.to_period("Q").unique():
        periods[str(quarter)] = ctx.clock[ctx.clock.to_period("Q") == quarter]
    periods["july"] = ctx.clock[ctx.clock >= "2026-07-01"]
    paths, results = [], {}
    for arm, book in books.items():
        series = [replace(s, signals=book[s.code]) for s in stocks if s.code in book]
        for period, clock in periods.items():
            local = series if period == "full" else window_series(series, str(clock[0].date()), str(clock[-1].date()))
            report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
            if arm in ("v1_3", "half_probe") and period in ("full", "july"):
                folder, prefix = (official, "hourly") if arm == "v1_3" else (reference / "weak_index_probe", "probe")
                path = folder / f"{prefix}_{period}.json"
                receipt = read_json(folder / "ledger_audit.json", strict=True)[path.name]
                if digest(path) != receipt["report_sha256"] or json.loads(json.dumps(report, default=str)) != read_json(path, strict=True):
                    raise ValueError(f"Control ledger differs: {arm} {period}")
            key = f"{arm}_{period}"
            path = output / f"{key}.json"
            write_json(path, report)
            paths.append(path)
            results[key] = dict(metrics, **holdings(report), start=str(clock[0].date()), end=str(clock[-1].date()),
                                pullback_closed=sum(t["family"] == "trend_pullback" for t in report["trades"]))
        print(arm, results[f"{arm}_full"]["net"], flush=True)
    audit(panel, paths)
    write_json(output / "results.json", dict(accounts=results, inputs=inputs, bank_stocks=len(bank),
               panel_stocks=len(spec["members"]), raw_pullbacks=dict(Counter(evidence.values())),
               rated_pullbacks=dict(counted), control_pullbacks=control_pullbacks(old["trades"], evidence)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    bank, ctx, _ = load_native_study(args.panel)
    run(args.panel, args.reference, args.output, bank, ctx)
