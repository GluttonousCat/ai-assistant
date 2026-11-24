"""Compare a 72-point opening floor with the audited 77.5-point v1.3 portfolio."""
import argparse
from dataclasses import replace
import json
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.service import return_target
from skills.quant.swing_exit import SwingExit
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


CONTROL_FLOOR = 77.5
ENTRY_FLOOR = 72.


def holdings(report):
    return dict(flat=sum(e["positions"] == 0 for e in report["equity"]),
                exposure=report["metrics"]["average_exposure_pct"], fees=report["metrics"]["total_fees"])


def entries(report):
    return {(t["ts_code"], t["family"], t["leg"], t["entry_time"])
            for t in report["trades"] + report["open_positions"]}


def run(panel, reference, output, data):
    stocks, ctx, eligible = data
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    baseline = reference / "hourly_participation"
    baseline_results = read_json(baseline / "results.json", strict=True)
    inputs = baseline_results["inputs"]
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != inputs[key]:
            raise ValueError(f"Threshold replay input differs from v1.3: {key}")
    receipts = read_json(baseline / "ledger_audit.json", strict=True)
    scores, paths = {}, []
    for period, start in (("full", None), ("july", "2026-07-01")):
        source = baseline / f"hourly_{period}.json"
        if digest(source) != receipts[source.name]["report_sha256"]:
            raise ValueError("Official ledger differs from its audit receipt")
        old = read_json(source, strict=True)
        clock = ctx.clock if start is None else ctx.clock[ctx.clock.normalize() >= start]
        local = stocks if start is None else window_series(stocks, start, str(clock[-1].date()))
        rule = SwingExit(**old["swing_exit"])
        report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
        for key in ("config", "swing_exit"):
            if json.loads(json.dumps(report[key])) != old[key]:
                raise ValueError(f"{key} differs from official v1.3")
        for current, control in zip(report["equity"], old["equity"], strict=True):
            if (current["date"] != control["date"] or
                    json.loads(json.dumps(current["decision_policy"])) != control["decision_policy"]):
                raise ValueError("Trading calendar or market policy differs from v1.3")
        setups = [(s.times[t["i"]], t["evidence"]) for s in local for t in s.signals]
        if any(p.get("flat_probe_only") or not p["screen_score"] > ENTRY_FLOOR for _, p in setups):
            raise ValueError("A proposal violates the declared entry rule")
        low_scores = [p for _, p in setups if p["screen_score"] <= CONTROL_FLOOR]
        closed = [t for t in report["trades"] if t["entry_evidence"]["screen_score"] <= CONTROL_FLOOR]
        open_low = [t for t in report["open_positions"] if t["entry_evidence"]["screen_score"] <= CONTROL_FLOOR]
        scores[f"control_{period}"] = {**baseline_results["accounts"][f"hourly_{period}"], **holdings(old)}
        scores[f"entry_{period}"] = dict(metrics, **holdings(report), signal_days=len({day for day,_ in setups}),
                                        band_signals=len(low_scores), band_closed=len(closed), band_open=len(open_low),
                                        band_net_closed_pnl=sum(t["pnl"] for t in closed),
                                        new_entries=len(entries(report) - entries(old)),
                                        displaced_entries=len(entries(old) - entries(report)))
        path = output / f"entry_{period}.json"
        write_json(path, report)
        paths.append(path)
    audit(panel, paths)
    m = scores["entry_full"]
    target = return_target(float(m["net"]), float(m["benchmark"]))
    write_json(output / "results.json", dict(control_floor=CONTROL_FLOOR, entry_floor=ENTRY_FLOOR,
               accounts=scores, target=target, reduced_flat_days=m["flat"] < scores["control_full"]["flat"],
               control_sha256=receipts["hourly_full.json"]["report_sha256"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "reference", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output,
        prepare(args.panel, args.reference, hourly_rotation=True, entry_min_score=ENTRY_FLOOR))
