"""Lock both the overall and confirmation-only finalists before evaluating a panel extension."""

import argparse
from dataclasses import replace
import json
from pathlib import Path

from core.local_state import read_json, write_json
from core.paths import project_root
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_breadth_policy import _inputs
from workflows.quant.studies.v4_confirmation import (
    SEEDS,
    _events,
    _prefix_score,
    _report,
    _selection,
    _source,
)
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _digest


def _load(panel):
    clock, policies, inputs, book, tape = _inputs(panel)
    seeds = {name: book.portfolio([book.select(rule)]) for name, rule in SEEDS.items()}
    return clock, policies, inputs, seeds, tape


def _history(path):
    events, support = {}, {}
    for obs in read_json(path, strict=True):
        k = obs["family"], obs["trigger"]
        events.setdefault(obs["code"], {})[k] = obs["confirmations"]
        support[(obs["code"], *k)] = obs["original_support"]
    return events, support


def _tail(panel, clock, seeds, previous, support, cutoff):
    last = max(i for i, x in enumerate(clock) if str(x.date()) <= cutoff)
    if last == len(clock) - 1:
        raise ValueError("No new trading sessions to validate")
    seen, new_stocks = set(), {}
    for name, stocks in seeds.items():
        items = []
        for s in stocks:
            tail = []
            for sig in s.signals:
                i = clock.get_loc(s.times[sig["i"]])
                key = s.code, sig["family"], sig["leg"]
                if i <= last:
                    if support.get(key) != sig["stop"]:
                        raise ValueError("Prior seed or original support changed")
                    seen.add(key)
                if i + 4 > last:
                    tail.append(sig)
            if tail:
                items.append(replace(s, signals=tail))
        new_stocks[name] = items
    if seen != support.keys():
        raise ValueError("Extended selectors lost prior candidates")
    extra, _ = _events(panel, clock, new_stocks)
    for code, candidates in extra.items():
        for k, values in candidates.items():
            earlier = [row for row in values if row["decision"][:10] <= cutoff]
            group = previous.setdefault(code, {})
            if earlier != group.get(k, []):
                raise ValueError(
                    "Forward confirmation changed before its original cutoff"
                )
            group[k] = values
    return previous


def _run_block(panel, out, selections, old_data, cutoff, forward=False):
    clock, policies, inputs, seeds, tape = _load(panel)
    events, support = _history(old_data)
    if forward:
        events = _tail(panel, clock, seeds, events, support, cutoff)
    result = {}
    for group, (best, locked) in selections.items():
        cases = [("full", best, None, False)]
        if not forward:
            cases += [
                ("stress", best, None, True),
                ("july", locked, "2026-07-01", False),
            ]
        for key, sel, start, stress in cases:
            report = _report(
                sel, seeds, events, clock, policies, tape, start=start, stress=stress
            )
            name = f"{group}_{key}"
            if forward:
                old = read_json(out / f"{name}.json", strict=True)
                rows = json.loads(
                    json.dumps([v for v in report["equity"] if v["date"] <= cutoff])
                )
                if rows != old["equity"] or prefix_fills(
                    report, cutoff
                ) != prefix_fills(old, cutoff):
                    raise ValueError("Extension changed the earlier portfolio")
                name += "_extended"
            write_json(out / f"{name}.json", report)
            result[name] = report["metrics"]
    return result, inputs


def run(panel, extension, summary):
    original = read_json(summary, strict=True)
    decl_path = summary.parent / "declaration.json"
    declaration = read_json(decl_path, strict=True)
    old_sha = digest(panel / "manifest.json")
    if (
        digest(decl_path) != original["declaration_sha256"]
        or declaration["inputs"]["manifest"] != old_sha
        or declaration["research_sources"] != _source()
        or read_json(extension / "manifest.json", strict=True)["extension"][
            "base_manifest_sha256"
        ]
        != old_sha
    ):
        raise ValueError("Frozen inputs or implementation changed")
    only = [t for t in original["trials"] if t["confirmation"]["wait"] > 0]
    subset = min(
        only, key=lambda t: (-t["metrics"]["total_return_pct"], _digest(_selection(t)))
    )
    eligible = [t for t in only if t["prefix"]["closed"] >= 12]
    if not eligible:
        raise ValueError(
            "Insufficient closed campaigns to select a confirmation variant"
        )
    choice = min(eligible, key=_prefix_score)
    selections = {
        "overall": (original["best_full"], original["july_selection"]),
        "confirmed": (_selection(subset), _selection(choice)),
    }
    data = summary.parent / "watch_evidence.json"
    out = summary.parent / "validation"
    freeze(
        out / "declaration.json",
        dict(
            source_summary=digest(summary),
            observations=digest(data),
            code_sha256=source_hashes(
                project_root(),
                ["workflows/quant/studies/v4_confirmation_validation.py"],
            ),
            selections=selections,
            cutoff=original["last_session"],
            scope="Confirm the same-seed control and the best strictly delayed entry. Recover intact base observations, recompute any observation window reaching the new sessions, and verify all prior candidates, confirmations, fills and daily NAV.",
        ),
        source_root=project_root(),
    )
    result, base_inputs = _run_block(
        panel, out, selections, data, original["last_session"]
    )
    if (
        result["overall_full"] != original["metrics"]["best_full"]
        or result["confirmed_full"] != subset["metrics"]
        or base_inputs != declaration["inputs"]
    ):
        raise ValueError("Verified watch evidence did not reproduce its original trial")
    extra, new_inputs = _run_block(
        extension, out, selections, data, original["last_session"], True
    )
    write_json(
        out / "summary.json",
        dict(
            selections=selections,
            metrics={**result, **extra},
            base_inputs=base_inputs,
            forward_inputs=new_inputs,
            prior_fills_and_nav_verified=True,
        ),
    )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("extension", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    print(run(args.base, args.extension, args.summary))
