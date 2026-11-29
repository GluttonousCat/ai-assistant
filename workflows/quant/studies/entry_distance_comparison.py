"""Compare wider 60F setup distances with the audited v1.5 portfolio."""
import argparse
from dataclasses import replace
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.progressive_exit import ProgressiveExit
from skills.trend import family_risk_limit
from workflows.quant.inputs.v4_features import prepare as prepare_features
from workflows.quant.inputs.v4_native_events import bank_directory, prepare_native
from workflows.quant.studies.hourly_drawdown import run as audit_drawdown
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.entry_budget_study import quarterly
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.support_priority import rank_orders
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit_ledger
from workflows.quant.studies.volume_trend_30f import PLAN


def run(panel, reference, workers, prepared, *, cache_prepared=False):
    control = reference / "entry_distance_v1_5"
    prior = control / "v1_5_full.json"
    audited = read_json(control / "ledger_audit.json", strict=True)[prior.name]
    inputs = read_json(control / "results.json", strict=True)["inputs"]
    if (digest(prior) != audited["report_sha256"] or digest(panel / "manifest.json") != inputs["panel"]
            or digest(reference / "inputs.json") != inputs["reference"]
            or digest(reference / "sector_gap/summary.json") != inputs["breadth"]):
        raise ValueError("Input or control differs from the audited account")
    ceiling = 10.0
    if not prepared:
        prepare_features(panel, workers=workers, max_entry_risk_pct=ceiling)
        prepare_native(panel, workers=min(workers, 4), max_entry_risk_pct=ceiling)
    native, features = bank_directory(panel, ceiling)
    stocks, context, eligible = prepare(panel, reference, hourly_rotation=True, max_entry_risk_pct=ceiling)
    output = reference / "entry_distance_10_6"
    if cache_prepared:
        output.mkdir(parents=True, exist_ok=True)
        pending = output / "prepared_10.pending"
        pd.to_pickle((stocks, context, eligible), pending)
        pending.replace(output / "prepared_10.pkl")
    context, plan = exit_terms(context, "keep_tail", PLAN, max_entry_risk_pct=ceiling)
    context, _ = guarded_context(reference, reference / "sector_gap", context)
    base = read_json(prior, strict=True)
    rule = ProgressiveExit(**base["swing_exit"])
    report, metrics = account(stocks, context, eligible, plan, rule,
                              pd.read_pickle(panel / "context.pkl")["market"], share_budget=True)
    path = output / "wide_full.json"
    write_json(path, report)
    audit_ledger(panel, [path])
    audit_drawdown(panel, output)
    write_json(output / "results.json", dict(
        inputs=inputs, native_sha256=digest(native / "complete.json"), features_sha256=digest(features / "complete.json"),
        baseline_sha256=audited["report_sha256"], family_ceiling_pct={
            name: family_risk_limit(ceiling, name) for name in ("base_rebound", "trend_pullback")},
        metrics=metrics, quarterly_baseline_pct=quarterly(base), quarterly_wide_pct=quarterly(report),
        hourly_drawdown_pct=read_json(output / "hourly_drawdown.json", strict=True)[path.name]["drawdown_pct"]))
    return output


def allocation_comparison(panel, reference):
    folder = reference / "entry_distance_10_6"
    output = folder / "allocation"
    stocks, ctx, eligible = pd.read_pickle(folder / "prepared_10.pkl")
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=10.0)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    baseline = read_json(folder / "wide_full.json", strict=True)
    rule = ProgressiveExit(**baseline["swing_exit"])
    market = pd.read_pickle(panel / "context.pkl")["market"]
    paths, results = [], {}
    for name, signals, trial in (
        ("control", stocks, rule), ("larger_earlier", stocks, replace(rule, name_cap=.20, early_add=True)),
        ("support_first_20", rank_orders(stocks), replace(rule, name_cap=.20)),
    ):
        report, metrics = account(signals, ctx, eligible, plan, trial, market, share_budget=True)
        path = output / (name + "_full.json")
        write_json(path, report)
        if name == "control" and digest(path) != digest(folder / "wide_full.json"):
            raise ValueError("Cached wide screen does not reproduce its account")
        paths.append(path)
        results[name] = dict(metrics, quarterly=quarterly(report))
    audit_ledger(panel, paths)
    audit_drawdown(panel, output)
    for name, receipt in read_json(output / "hourly_drawdown.json", strict=True).items():
        results[name.removesuffix("_full.json")]["hourly_drawdown_pct"] = receipt["drawdown_pct"]
    write_json(output / "results.json", results)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--prepared", action="store_true")
    parser.add_argument("--cache-prepared", action="store_true", help="Retain the screened inputs for allocation comparisons")
    parser.add_argument("--compare-allocation", action="store_true", help="Replay the selected 8/5 allocation rules on the cached wide screen")
    args = parser.parse_args()
    print(allocation_comparison(args.panel, args.reference) if args.compare_allocation else
          run(args.panel, args.reference, args.workers, args.prepared, cache_prepared=args.cache_prepared))
