"""Test simultaneous 60F rebound and trend setups against one V4 cash and risk budget."""

import argparse
from collections import defaultdict
from dataclasses import asdict, replace
import json
from pathlib import Path

from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.adaptive_tranches import AdaptiveTape, simulate_adaptive
from skills.quant.v4_opportunity_mix import (
    LANES,
    Mix,
    lane_orders,
    mix_grid,
    mixed_signals,
)
from skills.quant.v4_opening_bids import OpeningBidTape
from skills.quant.v4_native_gap import gap_scores
from skills.quant.v4_peer_follow import peer_priorities
from skills.quant.v4_sector_focus import sector_focus_priorities
from skills.quant.v4_sector_signal import sector_research
from skills.quant.v4_signal_search import SignalBook, SignalRule
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import (
    SOURCES,
    _audit,
    _digest,
    _periods,
    _prefix,
)
from workflows.quant.studies.volume_trend_30f import PLAN

logger = get_logger(__name__)
FILES = (
    *SOURCES,
    *(
        "skills/quant/" + n + ".py"
        for n in (
            "v4_opportunity_mix",
            "v4_native_gap",
            "v4_opening_bids",
            "v4_peer_follow",
            "v4_sector_focus",
            "v4_sector_signal",
            "online_priority",
        )
    ),
    "workflows/quant/studies/v4_breadth_policy.py",
    "workflows/quant/studies/v4_opportunity_mix.py",
)


class MixAccount:
    def __init__(self, series, ctx, members):
        old = [
            replace(
                s,
                signals=[
                    v for v in s.signals if not v["evidence"].get("native_pattern")
                ],
            )
            for s in series
        ]
        book = SignalBook(old, ctx.prior_entries)
        self.control = book.portfolio([book.select(SignalRule())])
        price, evidence = sector_research(book, members, ctx.clock.normalize())
        book.scores.update(price)
        book.scores.update(sector_focus_priorities(book.rows, evidence))
        peer, _ = peer_priorities(book, ctx.clock, members)
        book.scores.update(peer)
        self.orders = {k: lane_orders(book, v) for k, v in LANES.items() if k != "gap"}
        del book
        new = SignalBook(series, ctx.prior_entries)
        scores, _ = gap_scores(new, members, ctx.clock)
        new.scores.update(scores)
        self.orders["gap"] = lane_orders(new, LANES["gap"])
        self.ctx = ctx
        self.series = series
        self.tape = AdaptiveTape(series, ctx.clock)

    def signals(self, spec):
        return (
            self.control
            if spec is None
            else mixed_signals(self.series, self.orders, spec)
        )

    def run(self, selected, plan=PLAN, start=None, mode="per_signal"):
        span = self.ctx.clock
        tape = self.tape
        if start:
            selected = window_series(selected, start, str(span[-1].date()))
            span = span[span.normalize() >= start]
            tape = AdaptiveTape(selected, span)
        report = simulate_adaptive(
            selected,
            span,
            self.ctx.policies,
            plan,
            tape=OpeningBidTape(tape, mode, self.ctx.policies, plan.base.slippage),
        )
        _audit(report)
        return report

    def scheduled(self, choices):
        selected = defaultdict(list)
        starts = sorted(choices)
        for i, start in enumerate(starts):
            end = starts[i + 1] if i + 1 < len(starts) else None
            for stock in self.signals(choices[start]):
                for v in stock.signals:
                    date = stock.times[v["i"]].normalize()
                    if date >= start and (end is None or date < end):
                        selected[stock.code].append(v)
        return [
            replace(s, signals=selected[s.code])
            for s in self.series
            if s.code in selected
        ]


def _choose(trials, cutoff):
    eligible = [t for t in trials if t["prefix"][cutoff]["closed"] >= 12]
    if not eligible:
        return None
    return max(
        eligible,
        key=lambda t: t["prefix"][cutoff]["return_pct"]
        - 0.35 * t["prefix"][cutoff]["drawdown_pct"],
    )["mix"]


def run(panel, selection=None):
    series, ctx, inputs = load_native_study(panel)
    manifest = read_json(panel / "manifest.json", strict=True)
    members = manifest["members"]
    account = MixAccount(series, ctx, members)
    grid = mix_grid()
    dates = _periods(ctx.clock)
    declaration = dict(
        inputs=inputs,
        code_sha256=source_hashes(project_root(), FILES),
        rules={k: asdict(v) for k, v in LANES.items()},
        combinations=[asdict(v) for v in grid],
        plan=asdict(PLAN),
        definition="Simultaneous stock signals compete in one ten-position account, with one order per code and decision day. A previous close can declare a market-specific opening bid for a lane.",
        selection="Every two months after April select by prefix return less 0.35 drawdown with 12 closed trades. The July comparison starts from cash. Components were researched retrospectively on the same year.",
    )
    if selection:
        saved = read_json(selection, strict=True)
        original = read_json(selection.parent / "declaration.json", strict=True)
        ext = manifest.get("extension")
        if (
            original["code_sha256"] != declaration["code_sha256"]
            or (ext["base_manifest_sha256"] if ext else inputs["manifest"])
            != original["inputs"]["manifest"]
        ):
            raise ValueError("Frozen opportunity mix or original quote panel changed")
        source = read_json(selection.parent / "best_full.json", strict=True)
        cutoff = source["equity"][-1]["date"]
        chosen = Mix(**saved["best_full"])
        out = selection.parent / (
            f"frozen_to_{manifest['end']}" if ext else "subgroups"
        )
        main = {m["ts_code"] for m in members if m["board"] == "主板"}
        five = {m["ts_code"] for m in members if m["five_index"]}
        groups = {
            "all": series,
            "mainboard": [s for s in series if s.code in main],
            "five_indices": [s for s in series if s.code in five],
        }
        metrics = {}
        for name, sub in groups.items():
            test = account if name == "all" else MixAccount(sub, ctx, members)
            r = test.run(test.signals(chosen))
            if name == "all":
                prefix = json.loads(
                    json.dumps([day for day in r["equity"] if day["date"] <= cutoff])
                )
                if prefix != source["equity"] or prefix_fills(
                    r, cutoff
                ) != prefix_fills(source, cutoff):
                    raise ValueError(
                        "Frozen opportunity mix changed earlier NAV or trades"
                    )
            write_json(out / (name + ".json"), r)
            metrics[name] = dict(names=len(sub), **r["metrics"])
        write_json(
            out / "summary.json",
            dict(
                rule=asdict(chosen),
                prefix_matches=True,
                source_summary=digest(selection),
                metrics=metrics,
            ),
        )
        return out
    out = panel / "opportunity_mix" / _digest(declaration)[:16]
    freeze(out / "declaration.json", declaration, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Opportunity mix is already running")
        baseline = account.run(account.control, mode="uncapped")
        trials = []
        for i, spec in enumerate(grid, 1):
            filename = out / "trials" / (_digest(asdict(spec))[:16] + ".json")
            trial = read_json(filename, strict=True)
            if not trial:
                r = account.run(account.signals(spec))
                trial = dict(
                    mix=asdict(spec),
                    metrics=r["metrics"],
                    prefix={
                        d: _prefix(r, d, PLAN.base.initial_cash) for d in dates.values()
                    },
                )
                write_json(filename, trial)
            trials.append(trial)
            if i % 40 == 0:
                logger.info(
                    "Opportunity combinations %s/%s, best net %.2f%%",
                    i,
                    len(grid),
                    max(t["metrics"]["total_return_pct"] for t in trials),
                )
        best = max(trials, key=lambda t: t["metrics"]["total_return_pct"])
        winner = Mix(**best["mix"])
        chosen = account.signals(winner)
        # The baseline stage is also an uncapped, fully specified close order.
        start = ctx.clock[0].normalize()
        schedule = {
            start: None,
            **{
                d: (Mix(**m) if (m := _choose(trials, c)) else None)
                for d, c in dates.items()
            },
        }
        later = next(d for d in dates if d.month == 7)
        reports = dict(
            baseline=baseline,
            best_full=account.run(chosen),
            best_full_stress=account.run(chosen, _stress()),
            walk_forward=account.run(account.scheduled(schedule)),
            july_frozen=account.run(
                account.signals(schedule[later]), start=str(later.date())
            ),
        )
        for name, r in reports.items():
            write_json(out / (name + ".json"), r)
        write_json(
            out / "summary.json",
            dict(
                names_scored=len(series),
                trials=len(grid),
                best_full=asdict(winner),
                schedule={
                    str(k.date()): asdict(v) if v else None for k, v in schedule.items()
                },
                metrics={k: r["metrics"] for k, r in reports.items()},
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.replay))
