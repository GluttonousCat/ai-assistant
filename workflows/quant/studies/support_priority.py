"""Compare next-open reservation priority within the v1.5 shape limits."""

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.progressive_exit import ProgressiveExit
from skills.quant.resonance_allocation import CAMPAIGN_WEIGHT_LIMIT, prioritize_near_support
from workflows.quant.studies.entry_budget_study import quarterly
from workflows.quant.studies.hourly_drawdown import run as audit_hourly
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.resonance_swing_exit import guarded_context
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit_cash
from workflows.quant.studies.volume_trend_30f import PLAN


def rank_orders(stocks, *, rotate_sectors=False):
    by_close = defaultdict(list)
    for stock in stocks:
        for signal in stock.signals:
            day = stock.times[signal["i"]]
            by_close[day].append((stock.code, signal))
    ranked = defaultdict(list)
    for proposals in by_close.values():
        if not rotate_sectors:
            orders = dict(proposals)
            if len(orders) != len(proposals):
                raise ValueError("Duplicate reservation for a stock at the same close")
            for code, signal in prioritize_near_support(orders).items():
                ranked[code].append(signal)
            continue
        original = sorted(proposals, key=lambda row: (-row[1]["score"], row[0]))
        tiers = []
        seen = Counter()
        for index, (code, signal) in enumerate(original):
            proof = signal["evidence"]
            sector = proof["resonance"]["sector"]
            tier = seen[sector]
            seen[sector] += 1
            tiers.append((tier, index, code, signal))
        for rank, (_, _, code, signal) in enumerate(sorted(tiers)):
            ranked[code].append(dict(signal, score=-rank))
    return [replace(stock, signals=ranked[stock.code]) for stock in stocks]


def run(panel, reference, prepared, output, *, confirm_add=False):
    stocks, ctx, eligible = pd.read_pickle(prepared)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=8.0)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    base = read_json(reference / "entry_distance_v1_5/v1_5_full.json", strict=True)
    rule = ProgressiveExit(**base["swing_exit"])
    market = pd.read_pickle(panel / "context.pkl")["market"]
    paths = []
    summary = {}
    variants = (("support_early_20", .20, False),) if confirm_add else (
        ("support_first_15", .15, False), ("support_first_20", CAMPAIGN_WEIGHT_LIMIT, False), ("sector_rotation_15", .15, True))
    for name, cap, rotate in variants:
        selected = rank_orders(stocks, rotate_sectors=rotate)
        report, metrics = account(selected, ctx, eligible, plan, replace(rule, name_cap=cap, early_add=confirm_add),
                                  market, share_budget=True)
        if metrics["signals"] != base["execution_audit"]["signals"]:
            raise ValueError("Reordering reservations changed the number of proposals")
        path = output / f"{name}_full.json"
        write_json(path, report)
        paths.append(path)
        metrics["quarters"] = quarterly(report)
        summary[name] = metrics
    audit_cash(panel, paths)
    audit_hourly(panel, output)
    hourly = read_json(output / "hourly_drawdown.json", strict=True)
    for name, metrics in summary.items():
        metrics["hourly_drawdown"] = hourly[f"{name}_full.json"]["drawdown_pct"]
    write_json(output / "results.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("panel", "reference", "prepared", "output"):
        parser.add_argument(argument, type=Path)
    parser.add_argument("--confirm-add", action="store_true")
    args = parser.parse_args()
    print(run(args.panel, args.reference, args.prepared, args.output, confirm_add=args.confirm_add))
