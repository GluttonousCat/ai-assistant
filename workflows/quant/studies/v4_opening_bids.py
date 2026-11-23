"""Replay close-declared opening bids in one cash account on the entire universe."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path

from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from skills.quant.adaptive_tranches import AdaptiveTape, simulate_adaptive
from skills.quant.v4_opening_bids import BID_MODES, OpeningBidTape
from skills.quant.v4_sector_signal import sector_research
from skills.quant.v4_signal_search import SignalBook, SignalRule
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import (
    SOURCES,
    _audit,
    _digest,
    _prefix,
    load_study,
)
from workflows.quant.studies.volume_trend_30f import PLAN


FILES = (
    *SOURCES,
    "skills/quant/v4_opening_bids.py",
    "skills/quant/v4_sector_signal.py",
    "workflows/quant/studies/v4_opening_bids.py",
)


def entry_rules():
    return [
        SignalRule(),
        SignalRule("native", "v2", "quiet_strength"),
        *(
            SignalRule("staircase", gate, "quiet_strength", daily_limit=n)
            for gate in ("v2", "v4")
            for n in (2, 5)
        ),
        *(
            SignalRule("combined", gate, rank, daily_limit=n)
            for gate in ("v2", "v4")
            for rank in ("sector_leadership", "quiet_strength", "recovery")
            for n in (2, 5)
        ),
    ]


def run(panel, selected=None):
    universe, context, inputs = load_study(panel)
    clock = context.clock
    spec = read_json(panel / "manifest.json", strict=True)
    book = SignalBook(universe, context.prior_entries)
    scores, _ = sector_research(book, spec["members"], clock.normalize())
    book.scores.update(scores)
    tape = AdaptiveTape(universe, clock)
    rules = entry_rules()
    definition = dict(
        inputs=inputs,
        code_sha256=source_hashes(project_root(), FILES),
        rules=list(map(asdict, rules)),
        modes=list(BID_MODES),
        plan=asdict(PLAN),
        scope="Opening auction only; capped probes require a slipped open strictly below the prior close's declared raw limit. Cancel on ex-date. Adds retain the original V4 rules.",
        cutoff="2026-06-30",
        selection="Maximum prefix return less 0.35 times drawdown; at least 12 closed campaigns.",
    )

    def replay(rule, mode, plan=PLAN, july=False):
        chosen = book.portfolio([book.select(rule)])
        span = clock
        shared = tape
        if july:
            start = "2026-07-01"
            chosen = window_series(chosen, start, str(clock[-1].date()))
            span = clock[clock.normalize() >= start]
            shared = AdaptiveTape(chosen, span)
        report = simulate_adaptive(
            chosen,
            span,
            context.policies,
            plan,
            tape=OpeningBidTape(shared, mode, context.policies, plan.base.slippage),
        )
        _audit(report)
        return report

    if selected:
        saved = read_json(selected, strict=True)
        declared = read_json(selected.parent / "declaration.json", strict=True)
        if (
            declared["code_sha256"] != definition["code_sha256"]
            or spec["extension"]["base_manifest_sha256"]
            != declared["inputs"]["manifest"]
        ):
            raise ValueError(
                "Frozen sources or the extended panel do not match the selected rule"
            )
        out = selected.parent / ("frozen_to_" + spec["end"])
        chosen = saved["best_full"]
        report = replay(SignalRule(**chosen["rule"]), chosen["mode"])
        base = read_json(selected.parent / "best_full.json", strict=True)
        cutoff = base["equity"][-1]["date"]
        if json.loads(
            json.dumps([v for v in report["equity"] if v["date"] <= cutoff])
        ) != base["equity"] or prefix_fills(report, cutoff) != prefix_fills(
            base, cutoff
        ):
            raise ValueError("Frozen opening bid changed previous fills or NAV")
        write_json(out / "all.json", report)
        write_json(
            out / "summary.json",
            dict(
                rule=chosen,
                prefix_matches=True,
                source_summary=digest(selected),
                metrics=report["metrics"],
            ),
        )
        return out
    out = panel / "opening_bids" / _digest(definition)[:16]
    freeze(out / "declaration.json", definition, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Opening bid replay is already running")
        trials = []
        for rule in rules:
            for mode in BID_MODES:
                p = out / "trials" / f"{rule.key}-{mode}.json"
                trial = read_json(p, strict=True)
                if not trial:
                    r = replay(rule, mode)
                    trial = dict(
                        rule=asdict(rule),
                        mode=mode,
                        metrics=r["metrics"],
                        prefix=_prefix(r, definition["cutoff"], PLAN.base.initial_cash),
                    )
                    write_json(p, trial)
                trials.append(trial)
        best = max(trials, key=lambda v: v["metrics"]["total_return_pct"])
        july = max(
            (v for v in trials if v["prefix"]["closed"] >= 12),
            key=lambda v: v["prefix"]["return_pct"]
            - 0.35 * v["prefix"]["drawdown_pct"],
        )
        rule = SignalRule(**best["rule"])
        reports = dict(
            baseline=replay(SignalRule(), "uncapped"),
            same_signal_uncapped=replay(rule, "uncapped"),
            best_full=replay(rule, best["mode"]),
            best_full_stress=replay(rule, best["mode"], _stress()),
            july_frozen=replay(SignalRule(**july["rule"]), july["mode"], july=True),
        )
        for name, report in reports.items():
            write_json(out / (name + ".json"), report)
        write_json(
            out / "summary.json",
            dict(
                trials=len(trials),
                names_scored=len(universe),
                best_full=best,
                before_july=july,
                metrics={k: v["metrics"] for k, v in reports.items()},
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.replay))
