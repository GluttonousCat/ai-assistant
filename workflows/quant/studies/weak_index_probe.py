"""Replay stock-led entries with a half-sized first tranche in a weak HS300 regime."""
import argparse
from dataclasses import replace
import json
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.swing_exit import SwingExit
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.entry_threshold import entries, holdings
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def run(panel, reference, output, data):
    stocks, ctx, eligible = data
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    baseline = reference / "hourly_participation"
    frozen = read_json(baseline / "results.json", strict=True)
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != frozen["inputs"][key]:
            raise ValueError(f"Unexpected v1.3 input: {key}")
    receipts = read_json(baseline / "ledger_audit.json", strict=True)
    output.mkdir(parents=True, exist_ok=True)
    accounts, paths = {}, []
    for period, start in (("full", None), ("july", "2026-07-01")):
        path = baseline / f"hourly_{period}.json"
        if digest(path) != receipts[path.name]["report_sha256"]:
            raise ValueError("Official ledger differs from audit receipt")
        old = read_json(path, strict=True)
        clock = ctx.clock if start is None else ctx.clock[ctx.clock.normalize() >= start]
        local = stocks if start is None else window_series(stocks, start, str(clock[-1].date()))
        rule = SwingExit(**old["swing_exit"])
        report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
        closed = [t for t in report["trades"] if t["entry_evidence"].get("half_probe")]
        active = [t for t in report["open_positions"] if t["entry_evidence"].get("half_probe")]
        for trade in closed + active:
            day = pd.Timestamp(trade["signal_time"]).normalize()
            weights = ctx.policies[day].entry_weights
            evidence = trade["entry_evidence"]
            if (evidence["market"] != "weak" or evidence["opportunity_lane"] != "sector"
                    or tuple(trade["entry_weights"]) != (weights[0] / 2, *weights[1:])):
                raise ValueError("Unexpected entry sizing or regime")
        source = pd.DataFrame(old["equity"]).set_index("date")
        trial = pd.DataFrame(report["equity"]).set_index("date")
        if (not trial.index.equals(source.index)
                or json.loads(json.dumps(trial.decision_policy.tolist())) != source.decision_policy.tolist()):
            raise ValueError("Control and trial market policies differ")
        accounts[period] = dict(control={**frozen["accounts"][f"hourly_{period}"], **holdings(old)},
                                trial={**metrics, **holdings(report)},
                                candidate_days=len({s.times[t["i"]] for s in local for t in s.signals}),
                                half_closed=len(closed), half_open=len(active),
                                half_winners=sum(bool(t["pnl"] > 0) for t in closed),
                                half_closed_net=sum(t["pnl"] for t in closed),
                                new_entries=len(entries(report) - entries(old)),
                                displaced_entries=len(entries(old) - entries(report)))
        path = output / f"probe_{period}.json"
        write_json(path, report)
        paths.append(path)
    audit(panel, paths)
    write_json(output / "results.json", dict(accounts=accounts, first_tranche_multiplier=.5,
               inputs=frozen["inputs"], control_receipts=receipts))
    print(accounts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output,
        prepare(args.panel, args.reference, hourly_rotation=True, weak_index_probe=True))
