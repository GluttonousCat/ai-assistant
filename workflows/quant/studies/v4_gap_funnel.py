"""Attribute first-probe rejection separately from later tranche attempts in a saved V4 replay."""

import argparse
from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

from core.local_state import read_json, write_json
from skills.quant import adaptive_tranches
from skills.quant.v4_signal_search import SignalBook, SignalRule
from workflows.quant.studies.v4_native_search import load_native_study, native_extension
from workflows.quant.studies.volume_trend_30f import PLAN


def analyze(folder, summary_file):
    summary = read_json(summary_file, strict=True)
    reference = read_json(summary_file.parent / "best_full.json", strict=True)
    series, ctx, _ = load_native_study(folder)
    book = SignalBook(series, ctx.prior_entries)
    book.scores.update(native_extension().prepare(book))
    rule = SignalRule(**summary["best_full"])
    if (
        rule.ranking not in ("new_gap_recovery_support", "new_gap_recovery_demand")
        or rule.gate != "v2"
    ):
        raise ValueError("Expected the native gap V2 control")
    gap = book.rows.loc[book.rows.native_pattern.eq("gap_recovery")].copy()
    prior = gap.day.isin(ctx.prior_entries)
    index_ok = gap.market.isin(("neutral", "strong"))
    selection = book.select(rule)
    selected = book.portfolio([selection])
    probes, adds = [], []
    real_buy = adaptive_tranches._fill_buy

    def recorded_buy(
        p, stock, i, when, nav, cash, room, policy, decision_time, base, audit
    ):
        stage = p.buys
        before = audit.copy()
        used = real_buy(
            p, stock, i, when, nav, cash, room, policy, decision_time, base, audit
        )
        if used:
            outcome = "filled"
        else:
            changed = [k for k, v in audit.items() if v != before.get(k, 0)]
            if len(changed) != 1:
                raise ValueError("Unable to determine the actual declined-order reason")
            outcome = changed[0]
        result = dict(
            stock=stock.code,
            leg=p.signal["leg"],
            date=when.date().isoformat(),
            stage=stage,
            outcome=outcome,
        )
        (probes if stage == 0 else adds).append(result)
        return used

    with patch.object(adaptive_tranches, "_fill_buy", recorded_buy):
        report = adaptive_tranches.simulate_adaptive(
            selected, ctx.clock, ctx.policies, PLAN
        )
    if json.loads(json.dumps(report, default=str)) != reference:
        raise ValueError(
            "Instrumented first-probe replay differs from the frozen portfolio"
        )
    audit = report["execution_audit"]
    capacity = audit.get("capacity_rejected", 0)
    no_bar = audit.get("no_next_bar", 0)
    outcomes = Counter(r["outcome"] for r in probes)
    matched = len(selection[0]) - no_bar - capacity - len(probes)
    if matched < 0 or outcomes["filled"] != audit.get("campaigns_started", 0):
        raise ValueError("Entry funnel failed reconciliation")
    result = dict(
        raw_gap_events=len(gap),
        with_prior_sentiment=int(prior.sum()),
        with_benchmark_regime_alone=int(index_ok.sum()),
        with_both=int((prior & index_ok).sum()),
        unique_gated_stock_days=len(
            gap.loc[prior & index_ok, ["code", "day"]].drop_duplicates()
        ),
        selected_stock_days=len(selection[0]),
        no_next_bar=no_bar,
        rejected_at_position_capacity=capacity,
        already_held_consumed_or_disposed=matched,
        first_probe=dict(outcomes),
        later_tranche_attempts=dict(Counter(r["outcome"] for r in adds)),
        events=probes + adds,
        identical_report=True,
    )
    target = summary_file.parent / "entry_funnel.json"
    write_json(target, result)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    print(analyze(args.folder.resolve(), args.summary))
