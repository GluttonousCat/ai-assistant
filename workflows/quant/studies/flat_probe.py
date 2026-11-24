"""Replay a single conditional opening order when prior sentiment alone blocked the sector lane."""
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


def conditional(signal):
    return bool(signal["evidence"].get("flat_probe_only"))


def run(panel, reference, output, data):
    stocks, ctx, eligible = data
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    baseline = reference / "hourly_participation"
    verified = read_json(baseline / "ledger_audit.json", strict=True)
    rule = SwingExit(**read_json(baseline / "hourly_full.json", strict=True)["swing_exit"])
    regular = []
    for stock in stocks:
        signals = [s for s in stock.signals if not conditional(s)]
        if signals:
            regular.append(replace(stock, signals=signals))
    scores, paths = {}, []
    for period, start in (("full", None), ("july", "2026-07-01")):
        clock = ctx.clock if start is None else ctx.clock[ctx.clock.normalize() >= start]
        source = baseline / f"hourly_{period}.json"
        if digest(source) != verified[source.name]["report_sha256"]:
            raise ValueError("Published control changed since reconciliation")
        for arm, series in (("control", regular), ("probe", stocks)):
            local = series if start is None else window_series(series, start, str(clock[-1].date()))
            report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
            conditional_orders = {(s.code, s.times[t["i"]]): t for s in local for t in s.signals if conditional(t)}
            if len({day for _, day in conditional_orders}) != len(conditional_orders):
                raise ValueError("More than one conditional order on a decision day")
            reservations = fills = 0
            for step, day in enumerate(report["reservations"]):
                for o in day["orders"]:
                    if step and o["kind"] == "probe" and (o["code"], clock[step-1]) in conditional_orders:
                        if day["prior_positions"] or ctx.policies[clock[step-1].normalize()].risk_multiplier <= 0:
                            raise ValueError("Conditional order exceeded its flat-account mandate")
                        reservations += 1
                        fills += int(o["debit"] > 0)
            traded = [t for t in report["trades"] if t["entry_evidence"].get("flat_probe_only")]
            flat_dates = {e["date"] for e in report["equity"] if not e["positions"]}
            metrics.update(flat=len(flat_dates),
                           exposure=report["metrics"]["average_exposure_pct"], sessions=len(clock),
                           conditional_candidates=len(conditional_orders), conditional_reservations=reservations,
                           conditional_fills=fills, conditional_closed_pnl=sum(t["pnl"] for t in traded),
                           conditional_policy_pauses=sum(ctx.policies[day.normalize()].risk_multiplier <= 0
                                                         for _, day in conditional_orders))
            scores[f"{arm}_{period}"] = metrics
            if arm == "control":
                if json.loads(json.dumps(report, default=str)) != read_json(source, strict=True):
                    raise ValueError("Control ledger differs from official v1.3")
                control_flat = flat_dates
                continue
            metrics["new_invested_days"] = len(control_flat - flat_dates)
            metrics["new_flat_days"] = len(flat_dates - control_flat)
            path = output / f"probe_{period}.json"
            write_json(path, report)
            paths.append(path)
    audit(panel, paths)
    candidate = scores["probe_full"]
    target = return_target(float(candidate["net"]), float(candidate["benchmark"]))
    write_json(output / "results.json", dict(accounts=scores, target=target, strategy_version="v1.3",
               execution_version="hourly-participation-flat-probe-1",
               inputs={"panel": digest(panel / "manifest.json"), "reference": digest(reference / "inputs.json"),
                       "breadth": digest(reference / "sector_gap" / "summary.json"),
                       "control": verified["hourly_full.json"]["report_sha256"]},
               passed=target["met"] and candidate["flat"] < scores["control_full"]["flat"]))
    return scores


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "reference", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output,
        prepare(args.panel, args.reference, hourly_rotation=True, flat_probe=True))
