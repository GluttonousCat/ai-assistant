"""Replay a fixed alternative to the official v1.6 sentiment gate on its verified input banks."""

import argparse
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.progressive_exit import ProgressiveExit
from workflows.quant.studies.entry_budget_study import prepare, quarterly
from workflows.quant.studies.hourly_drawdown import run as audit_hourly
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.resonance_swing_exit import guarded_context
from workflows.quant.studies.support_priority import rank_orders
from workflows.quant.studies.support_release import audited_account
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit_cash
from workflows.quant.studies.volume_trend_30f import PLAN


def run(panel, reference):
    output = reference / "sentiment_context"
    baseline, prior_ledger, prior_hourly = audited_account(reference / "support_priority/support_first_20_full.json")
    receipt = read_json(reference / "entry_distance_v1_5/results.json", strict=True)
    stocks, ctx, eligible = prepare(panel, reference, receipt, sentiment_context=True)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=8.0)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    rule = ProgressiveExit(**baseline["swing_exit"])
    report, metrics = account(rank_orders(stocks), ctx, eligible, plan, rule, market, share_budget=True)
    path = output / "candidate_full.json"
    write_json(path, report)
    report = read_json(path, strict=True)
    if (report["config"] != baseline["config"] or report["swing_exit"] != baseline["swing_exit"]
            or [r["date"] for r in report["equity"]] != [r["date"] for r in baseline["equity"]]):
        raise ValueError("Candidate has different execution settings or portfolio sessions")
    audit_cash(panel, [path])
    audit_hourly(panel, output)
    _, ledger, hourly = audited_account(path)
    results = dict(inputs=receipt["inputs"], features_sha256=receipt["features_sha256"],
                   native_sha256=receipt["native_sha256"], calendar_sessions=ledger["sessions"],
                   baseline=dict(net=prior_ledger["verified_net_pct"], hourly_drawdown=prior_hourly,
                                 closed=len(baseline["trades"]), quarters=quarterly(baseline),
                                 report_sha256=prior_ledger["report_sha256"]),
                   candidate=dict(metrics, net=ledger["verified_net_pct"], hourly_drawdown=hourly,
                                  quarters=quarterly(report), report_sha256=ledger["report_sha256"]))
    write_json(output / "results.json", results)
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.reference))
