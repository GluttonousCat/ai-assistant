"""Replay the frozen opportunity combinations with seats and cash reserved before the auction."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace

from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.adaptive_tranches import AdaptiveTape
from skills.quant.v4_opportunity_mix import Mix, mix_grid
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_auction_reservation import replay
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import FILES, MixAccount, _choose
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _digest, _periods, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN

logger = get_logger(__name__)
SOURCES = (
    *FILES,
    "workflows/quant/studies/v4_auction_reservation.py",
    "workflows/quant/studies/v4_reserved_mix.py",
)


def fresh(account, selected, start):
    clock = account.ctx.clock
    date = str(start.date())
    signals = window_series(selected, date, str(clock[-1].date()))
    span = clock[clock.normalize() >= start]
    local = SimpleNamespace(
        ctx=SimpleNamespace(clock=span, policies=account.ctx.policies),
        tape=AdaptiveTape(signals, span),
    )
    return replay(local, signals)


def run(panel, reference, frozen=None):
    series, ctx, inputs = load_native_study(panel)
    original = read_json(reference.parent / "declaration.json", strict=True)
    grid = mix_grid()
    if [json.loads(json.dumps(asdict(x))) for x in grid] != original["combinations"]:
        raise ValueError("The reserved grid differs from the original combinations")
    manifest = read_json(panel / "manifest.json", strict=True)
    src = source_hashes(project_root(), SOURCES)
    if any(src[path] != value for path, value in original["code_sha256"].items()):
        raise ValueError("Source of a component differs from the original selection")
    account = MixAccount(series, ctx, manifest["members"])
    if frozen:
        stamp = read_json(frozen.parent / "declaration.json", strict=True)
        if (
            stamp["code_sha256"] != src
            or stamp["reference"] != digest(reference)
            or manifest.get("extension", {}).get("base_manifest_sha256")
            != stamp["inputs"]["manifest"]
        ):
            raise ValueError("The extension must continue the frozen reserved study")
        chosen = Mix(**read_json(frozen, strict=True)["best_full"])
        result = replay(account, account.signals(chosen))
        base = read_json(frozen.parent / "best_full.json", strict=True)
        cutoff = base["equity"][-1]["date"]
        for key in ("equity", "reservations"):
            if (
                json.loads(
                    json.dumps(
                        [entry for entry in result[key] if entry["date"] <= cutoff]
                    )
                )
                != base[key]
            ):
                raise ValueError(
                    "Extension changed the prior reservation or NAV history"
                )
        if prefix_fills(result, cutoff) != prefix_fills(base, cutoff):
            raise ValueError("Extension changed a previous fill")
        out = frozen.parent / ("frozen_to_" + manifest["end"])
        write_json(out / "all.json", result)
        write_json(
            out / "summary.json",
            dict(
                rule=asdict(chosen),
                inputs=inputs,
                source_summary=digest(frozen),
                prefix_matches=True,
                metrics=result["metrics"],
            ),
        )
        return out
    if inputs != original["inputs"]:
        raise ValueError("The research panel must match the original portfolio grid")
    dates = _periods(ctx.clock)
    definition = dict(
        inputs=inputs,
        reference=digest(reference),
        code_sha256=src,
        plan=asdict(PLAN),
        algorithm="Reserve prior-close cash per order and vacant slots, without replacement or auction sale proceeds. Buy lots follow the V4 open-price sizing convention.",
        combinations=original["combinations"],
        selection=original["selection"],
    )
    out = panel / "reserved_mix" / _digest(definition)[:16]
    freeze(out / "declaration.json", definition, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("This reserved account research is already running")
        trials = []
        for n, spec in enumerate(grid, 1):
            rule = asdict(spec)
            path = out / "trials" / (_digest(rule)[:16] + ".json")
            trial = read_json(path, strict=True)
            if not trial:
                result = replay(account, account.signals(spec))
                trial = dict(
                    mix=rule,
                    metrics=result["metrics"],
                    prefix={
                        date: _prefix(result, date, PLAN.base.initial_cash)
                        for date in dates.values()
                    },
                )
                write_json(path, trial)
            if _digest(trial["mix"]) != _digest(rule):
                raise ValueError("Reserved trial and its grid entry differ")
            trials.append(trial)
            if n % 40 == 0 or n == len(grid):
                logger.info(
                    "Reserved opportunity accounts %s/%s, best net %.2f%%",
                    n,
                    len(grid),
                    max(t["metrics"]["total_return_pct"] for t in trials),
                )
        winner = max(trials, key=lambda t: t["metrics"]["total_return_pct"])
        selected = account.signals(Mix(**winner["mix"]))
        schedule = {
            ctx.clock[0].normalize(): None,
            **{
                d: Mix(**v) if (v := _choose(trials, c)) else None
                for d, c in dates.items()
            },
        }
        july = next(d for d in dates if d.month == 7)
        results = dict(
            baseline=replay(account, account.control),
            best_full=replay(account, selected),
            best_full_stress=replay(account, selected, _stress()),
            walk_forward=replay(account, account.scheduled(schedule)),
            july_frozen=fresh(account, account.signals(schedule[july]), july),
        )
        if results["best_full"]["metrics"] != winner["metrics"]:
            raise ValueError("Reserved winner differs under exact replay")
        for name, result in results.items():
            write_json(out / (name + ".json"), result)
        write_json(
            out / "summary.json",
            dict(
                names_scored=len(series),
                trials=len(trials),
                best_full=winner["mix"],
                schedule={
                    str(day.date()): asdict(v) if v else None
                    for day, v in schedule.items()
                },
                metrics={name: r["metrics"] for name, r in results.items()},
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--frozen", type=Path)
    args = parser.parse_args()
    print(run(args.panel, args.reference, args.frozen))
