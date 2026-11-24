"""Compare daily-wave exits and failed probes on the frozen v1.3 portfolio."""
import argparse
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.daily_wave_exit import DailyWaveExit
from skills.quant.swing_exit import SwingExit
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def with_daily_floor(stock):
    low = stock.data["adjusted_low"]
    floor = np.minimum(np.r_[np.nan, low[:-1]], low)
    return replace(stock, data={**stock.data, "daily_wave_floor": floor})


def run(panel, reference, output, stocks, ctx, eligible):
    official = reference / "hourly_participation"
    controls = reference / "pullback_confirmation"
    inputs = read_json(official / "results.json", strict=True)["inputs"]
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != inputs[key]:
            raise ValueError(f"Changed frozen input: {key}")
    receipts = read_json(controls / "ledger_audit.json", strict=True)
    published = read_json(official / "hourly_full.json", strict=True)
    selected = published["swing_exit"]
    rules = {"v1_3": SwingExit(**selected)}
    for label, wave, failed in (("wave", True, False), ("failed_probe", False, True), ("combined", True, True)):
        rules[label] = DailyWaveExit(**{**selected, "name": label}, follow_wave=wave, exit_failed_probe=failed)
    for label, resting, tail in (("tail", False, True), ("resting", True, False), ("resting_tail", True, True)):
        rules[label] = DailyWaveExit(**{**selected, "name": label, "resting": resting},
                                    follow_wave=tail, after_first_sale=tail)
    stocks = [with_daily_floor(s) for s in stocks]
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    days = ctx.clock
    periods = {"full": days, "july": days[days >= "2026-07-01"]}
    for quarter in days.to_period("Q").unique():
        periods[str(quarter)] = days[days.to_period("Q") == quarter]

    results, paths = {}, []
    for label, clock in periods.items():
        control = controls / f"v1_3_{label}.json"
        if digest(control) != receipts[control.name]["report_sha256"]:
            raise ValueError(f"Changed v1.3 ledger: {label}")
        old = read_json(control, strict=True)
        local = stocks if label == "full" else window_series(stocks, str(clock[0].date()), str(clock[-1].date()))
        results[label] = {}
        for name, rule in rules.items():
            report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
            if metrics["signals"] != old["execution_audit"]["signals"]:
                raise ValueError("Exit rule changed the available entry signals")
            path = output / f"{name}_{label}.json"
            write_json(path, report)
            if name == "v1_3" and digest(path) != digest(control):
                raise ValueError(f"Could not reproduce the control: {label}")
            paths.append(path)
            results[label][name] = metrics
            print(label, name, metrics["net"], metrics["drawdown"], flush=True)
    audit(panel, paths)
    full = results["full"]
    write_json(output / "results.json", dict(inputs=inputs, primary="combined", target_net_pct=12,
               max_drawdown_pct=3.5, accounts=results, passed={name: row["net"] >= 12 and row["drawdown"] <= 3.5
               and row["excess"] >= 5 for name, row in full.items()}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output, *prepare(args.panel, args.reference, hourly_rotation=True))
