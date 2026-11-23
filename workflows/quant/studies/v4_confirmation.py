"""Compare immediate entry to waiting for a higher 60F low and renewed demand."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import inspect
import json
from pathlib import Path

import pandas as pd

from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.adaptive_tranches import simulate_adaptive
from skills.quant.prepare import swing_frame
from skills.quant.v4_confirmation import (
    ConfirmationRule,
    closing_evidence,
    observe,
    orders,
    rules,
)
from skills.quant.v4_signal_search import SignalRule
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_breadth_policy import (
    CUTOFF,
    FILES as POLICY_FILES,
    _inputs,
    _stress,
)
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _audit, _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


logger = get_logger(__name__)
SEEDS = {
    name: SignalRule(name, "v4", "quiet_strength", daily_limit=2)
    for name in ("staircase", "native")
}
FILES = (
    *[f for f in POLICY_FILES if not f.endswith("v4_rule_replay.py")],
    "skills/quant/v4_confirmation.py",
    "skills/quant/prepare.py",
    "workflows/quant/studies/v4_confirmation.py",
)


def _source():
    return dict(
        files=source_hashes(project_root(), FILES),
        prefix_fills=_digest(inspect.getsource(prefix_fills)),
    )


def _events(panel, clock, source):
    selected = {}
    for stocks in source.values():
        for stock in stocks:
            _, signals = selected.setdefault(stock.code, (stock, {}))
            for s in stock.signals:
                signals[(s["family"], s["leg"])] = s
    result = {}
    audit = []
    spec = read_json(panel / "manifest.json", strict=True)
    for n, shard in enumerate(spec["chunks"], 1):
        keep = set(shard["codes"]) & selected.keys()
        if not keep:
            continue
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError("Raw 60F shard has changed")
        hourly = pd.read_pickle(path)["frames"]["60F"]
        for code, raw in hourly.loc[hourly.ts_code.isin(keep)].groupby(
            "ts_code", sort=False
        ):
            stock, signals = selected[code]
            frame, issue = swing_frame(raw, stock)
            if issue:
                raise ValueError(f"Unusable 60F series: {code}, {issue}")
            bars = closing_evidence(frame)
            result[code] = {}
            for k, s in signals.items():
                events, outcome = observe(s, stock, clock, bars)
                result[code][k] = events
                audit.append(
                    dict(
                        code=code,
                        family=k[0],
                        trigger=k[1],
                        original_support=s["stop"],
                        end_reason=outcome,
                        confirmations=events,
                    )
                )
        if n % 32 == 0 or n == len(spec["chunks"]):
            logger.info(
                "Confirmed hourly histories in %s/%s shards", n, len(spec["chunks"])
            )
    if selected.keys() != result.keys():
        raise ValueError("Some seed stocks have no hourly tape")
    return result, audit


def _plan(config, stress):
    plan = _stress() if stress else PLAN
    return replace(plan, add_at_r=(0.25, 0.65)) if config.early_adds else plan


def _report(sel, seeds, events, clock, policies, tape, *, start=None, stress=False):
    config = ConfirmationRule(**sel["confirmation"])
    stocks = orders(seeds[sel["seed"]], events, config)
    if start:
        stocks = window_series(stocks, start, str(clock[-1].date()))
        clock, tape = clock[clock >= start], None
    result = simulate_adaptive(
        stocks, clock, policies["pause"], _plan(config, stress), tape=tape
    )
    _audit(result)
    return result


def _selection(trial):
    return {"seed": trial["seed"], "confirmation": trial["confirmation"]}


def _prefix_score(trial):
    pre = trial["prefix"]
    return -pre["return_pct"] + 0.35 * pre["drawdown_pct"], _digest(_selection(trial))


def run(panel, prior=None):
    clock, policies, inputs, book, tape = _inputs(panel)
    seeds = {name: book.portfolio([book.select(rule)]) for name, rule in SEEDS.items()}
    events, audit = _events(panel, clock, seeds)
    if prior:
        selected = read_json(prior, strict=True)
        decl_path = prior.parent / "declaration.json"
        decl = read_json(decl_path, strict=True)
        base_id = read_json(panel / "manifest.json", strict=True)["extension"][
            "base_manifest_sha256"
        ]
        if (
            selected["declaration_sha256"] != digest(decl_path)
            or decl["inputs"]["manifest"] != base_id
            or decl["research_sources"] != _source()
        ):
            raise ValueError(
                "Extension differs from frozen selection inputs or sources"
            )
        choice = selected["best_full"]
        report = _report(choice, seeds, events, clock, policies, tape)
        target = read_json(prior.parent / "best_full.json", strict=True)
        cutoff = selected["last_session"]
        before = [r for r in report["equity"] if r["date"] <= cutoff]
        if json.loads(json.dumps(before)) != target["equity"] or prefix_fills(
            report, cutoff
        ) != prefix_fills(target, cutoff):
            raise ValueError("Forward data changed prior NAV or executions")
        out = prior.parent / f"frozen_to_{clock[-1].date()}"
        write_json(out / "all.json", report)
        write_json(
            out / "summary.json",
            dict(
                selected=choice,
                prior_summary=digest(prior),
                inputs=inputs,
                cutoff=cutoff,
                prefix_verified=True,
                metrics=report["metrics"],
            ),
        )
        return out
    grid = [dict(seed=k, confirmation=asdict(c)) for k in SEEDS for c in rules()]
    declaration = dict(
        inputs=inputs,
        seed_rules={k: asdict(v) for k, v in SEEDS.items()},
        research_sources=_source(),
        code_sha256=source_hashes(project_root(), FILES),
        grid=grid,
        execution=asdict(PLAN),
        policy="pause",
        cutoff=CUTOFF,
        semantics="Rank full universe at each seed close. Select up to 2 seeds per day per stock selector. Follow completed native 60F for 1/2/4 subsequent exchange sessions. A missing or partial bar session or a breach of original support cancels pending observation. An intact rising swing low must be confirmed by a later hourly bar. A positive demand bar closes above its MA8 and in its top 35%; compare volume to the prior ten observations at the same clock slot. Require the 15:00 close to hold the demand bar within 0.25 hourly ATR. On confirmation, place next-open order using old support or pivot minus 0.2 ATR, whichever is tighter in raised mode. Reject >4% entry risk, use <=0.35% per-name NAV risk. Earlier adds use 0.25/0.65 R versus 0.5/1 R under unchanged buy confirmations and rising fill requirements.",
        selection="As of June 30 choose highest prefix net return minus 0.35 times drawdown, subject to at least twelve completed campaigns. Start the second half from cash. The universe and 2026 stock approach were already studied.",
    )
    out = panel / "confirmation" / _digest(declaration)[:16]
    freeze(out / "declaration.json", declaration, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Identical follow-up study is already running")
        write_json(out / "watch_evidence.json", audit)
        trials = []
        for sel in grid:
            path = out / "trials" / (_digest(sel)[:16] + ".json")
            trial = read_json(path, strict=True)
            if not trial:
                report = _report(sel, seeds, events, clock, policies, tape)
                trial = dict(
                    **sel,
                    metrics=report["metrics"],
                    prefix=_prefix(report, CUTOFF, PLAN.base.initial_cash),
                )
                write_json(path, trial)
            trials.append(trial)
        best = min(
            trials,
            key=lambda t: (-t["metrics"]["total_return_pct"], _digest(_selection(t))),
        )
        eligible = [t for t in trials if t["prefix"]["closed"] >= 12]
        locked = min(eligible, key=_prefix_score) if eligible else trials[0]

        def direct(trial):
            return dict(seed=trial["seed"], confirmation=asdict(ConfirmationRule()))

        metrics = {}
        for label, sel, start, stress in (
            ("best_full", _selection(best), None, False),
            ("best_full_stress", _selection(best), None, True),
            ("matched_immediate", direct(best), None, False),
            ("july_frozen", _selection(locked), "2026-07-01", False),
            ("july_immediate", direct(locked), "2026-07-01", False),
        ):
            report = _report(
                sel, seeds, events, clock, policies, tape, start=start, stress=stress
            )
            write_json(out / f"{label}.json", report)
            metrics[label] = report["metrics"]
        original = simulate_adaptive(
            book.portfolio([book.select(SignalRule())]),
            clock,
            policies["v4"],
            PLAN,
            tape=tape,
        )
        _audit(original)
        write_json(out / "baseline.json", original)
        metrics["baseline"] = original["metrics"]
        if metrics["best_full"] != best["metrics"]:
            raise ValueError("Original winner did not reproduce")
        write_json(
            out / "summary.json",
            dict(
                names=len(book.series),
                seeds=len(audit),
                terminal_observation_reasons=Counter(x["end_reason"] for x in audit),
                last_session=str(clock[-1].date()),
                best_full=_selection(best),
                july_selection=_selection(locked),
                metrics=metrics,
                trials=trials,
                declaration_sha256=digest(out / "declaration.json"),
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--replay", type=Path)
    opts = parser.parse_args()
    print(run(opts.panel, opts.replay))
