"""Compare predeclared position sizes and confirmed pyramids on the audited v1.5 universe."""
import argparse
from dataclasses import replace
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.progressive_exit import ProgressiveExit
from workflows.quant.inputs.swing_bars import attach_bars
from workflows.quant.inputs.v4_context import apply_execution_limits, load_v4_context
from workflows.quant.studies.hourly_drawdown import run as hourly_audit
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_replay import select
from workflows.quant.studies.resonance_swing_exit import guarded_context
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as ledger_audit
from workflows.quant.studies.volume_trend_30f import PLAN


def verified_bank(folder, checksum):
    paths = [p for p in folder.glob("*/complete.json") if digest(p) == checksum]
    if len(paths) != 1:
        raise ValueError(f"Expected one verified bank in {folder}")
    return paths[0].parent, read_json(paths[0], strict=True)["shards"]


def read_shard(bank, key):
    folder, shards = bank
    meta = folder / (key + ".json")
    path = meta.with_suffix(".pkl")
    if digest(meta) != shards[key] or digest(path) != read_json(meta, strict=True)["sha256"]:
        raise ValueError(f"Input bank shard changed: {key}")
    return pd.read_pickle(path)


def prepare(panel, ref, receipt, output=None, *, sentiment_context=False):
    spec = read_json(panel / "manifest.json", strict=True)
    for path, checksum in [(panel / "manifest.json", receipt["inputs"]["panel"]),
                           (panel / "limits/manifest.json", receipt["limits_sha256"]),
                           (ref / "inputs.json", receipt["inputs"]["reference"]),
                           (ref / "sector_gap/summary.json", receipt["inputs"]["breadth"])]:
        if digest(path) != checksum:
            raise ValueError(f"Reference changed: {path}")
    for filename, checksum in read_json(ref / "inputs.json", strict=True)["files"].items():
        if digest(ref / filename) != checksum:
            raise ValueError(f"Dated reference changed: {filename}")
    features = verified_bank(panel / "features", receipt["features_sha256"])
    native = verified_bank(panel / "native_events", receipt["native_sha256"])
    stocks = []
    for chunk in spec["chunks"]:
        batch = read_shard(features, chunk["id"])["stocks"]
        events = read_shard(native, chunk["id"])
        stocks.extend(replace(s, signals=[*s.signals, *events[s.code]]) for s in batch)
    stocks = apply_execution_limits(stocks, panel)
    ctx = load_v4_context(panel, sentiment_context=sentiment_context)
    stocks, ctx, eligible, _ = select(panel, ref, stocks, ctx, spec, leadership=True, hourly_rotation=True,
                                      max_entry_risk_pct=8., sentiment_context=sentiment_context)
    stocks = attach_bars(panel, stocks)
    data = stocks, ctx, eligible
    if output is not None:
        cache = output / ("prepared_8_sentiment.pkl" if sentiment_context else "prepared_8.pkl")
        pending = cache.with_suffix(".pending")
        pd.to_pickle(data, pending)
        pending.replace(cache)
    return data


def quarterly(report):
    curve = pd.Series({pd.Timestamp(r["date"]): r["equity"] for r in report["equity"]})
    nav = report["config"]["base"]["initial_cash"]
    results = {}
    for period, group in curve.groupby(curve.index.to_period("Q")):
        end = group.iloc[-1]
        results[str(period)] = 100 * (end / nav - 1)
        nav = end
    return results


def run(panel, ref):
    output = ref / "entry_budget_study"
    output.mkdir(exist_ok=True)
    official = ref / "entry_distance_v1_5"
    receipt = read_json(official / "results.json", strict=True)
    control = read_json(official / "v1_5_full.json", strict=True)
    stocks, ctx, eligible = prepare(panel, ref, receipt, output)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=8.)
    ctx, _ = guarded_context(ref, ref / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    results, paths = {}, []
    rule = ProgressiveExit(**control["swing_exit"])
    for label, trial in [
        ("control", rule), ("earlier_add", replace(rule, early_add=True)),
        ("larger_name", replace(rule, name_cap=.2)),
        ("larger_earlier", replace(rule, name_cap=.2, early_add=True)),
    ]:
        report, metrics = account(stocks, ctx, eligible, plan, trial, market, share_budget=True)
        path = output / (label + "_full.json")
        write_json(path, report)
        if label == "control":
            saved = read_json(path, strict=True)
            if any(saved[k] != control[k] for k in ("equity", "trades", "open_positions", "reservations")):
                raise ValueError("v1.5 control ledger does not reproduce")
        paths.append(path)
        results[label] = {**metrics, "quarterly": quarterly(report)}
    ledger_audit(panel, paths)
    hourly_audit(panel, output)
    hourly = read_json(output / "hourly_drawdown.json", strict=True)
    for label, result in results.items():
        result["hourly_drawdown_pct"] = hourly[label + "_full.json"]["drawdown_pct"]
    write_json(output / "results.json", results)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.reference))
