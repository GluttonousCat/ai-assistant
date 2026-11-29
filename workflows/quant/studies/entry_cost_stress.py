"""Replay a frozen support-priority account with doubled slippage or a fresh July balance."""
import argparse
from dataclasses import replace
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.progressive_exit import ProgressiveExit
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.hourly_drawdown import run as audit_hourly
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context
from workflows.quant.studies.support_priority import rank_orders
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit_cash
from workflows.quant.studies.volume_trend_30f import PLAN


def run(panel, ref):
    original = ref / "support_priority/support_first_20_full.json"
    if digest(original) != read_json(original.parent / "ledger_audit.json", strict=True)[original.name]["report_sha256"]:
        raise ValueError("Expected an audited reference account")
    root = ref / "entry_cost_stress"
    root.mkdir(exist_ok=True)
    baseline = read_json(original, strict=True)
    stocks, ctx, eligible = pd.read_pickle(ref / "entry_budget_study/prepared_8.pkl")
    stocks = rank_orders(stocks)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=8.)
    ctx, _ = guarded_context(ref, ref / "sector_gap", ctx)
    rule = ProgressiveExit(**baseline["swing_exit"])
    market = pd.read_pickle(panel / "context.pkl")["market"]
    paths, results = [], {}
    for label, local, policy, trial in (
        ("double_slippage", stocks, ctx, replace(plan, base=replace(plan.base, slippage=2 * plan.base.slippage))),
        ("fresh_july", window_series(stocks, "2026-07-01", str(ctx.clock[-1].date())),
         replace(ctx, clock=ctx.clock[ctx.clock >= "2026-07-01"]), plan),
    ):
        report, metrics = account(local, policy, eligible, trial, rule, market, share_budget=True)
        path = root / f"{label}_full.json"
        write_json(path, report)
        paths.append(path)
        results[label] = dict(metrics, slippage=trial.base.slippage, start=report["equity"][0]["date"])
    audit_cash(panel, paths)
    audit_hourly(panel, root)
    drawdowns = read_json(root / "hourly_drawdown.json", strict=True)
    for label, data in results.items():
        data["hourly_drawdown_pct"] = drawdowns[label + "_full.json"]["drawdown_pct"]
    write_json(root / "results.json", results)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.reference))
