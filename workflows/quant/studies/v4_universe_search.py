"""Search causal 60F entry rules with one V4 cash account over the entire stock universe."""

import argparse
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant import adaptive_tranches
from skills.quant.v4_signal_search import SignalBook, SignalRule, signal_rules
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.volume_trend_30f import PLAN

logger = get_logger(__name__)
SOURCES = (
    "skills/quant/v4_signal_search.py",
    "skills/quant/adaptive_tranches.py",
    "skills/quant/adaptive_policy.py",
    "skills/quant/tranches.py",
    "skills/quant/metrics.py",
    "skills/quant/models.py",
    "workflows/quant/studies/tranches.py",
    "workflows/quant/inputs/v4_context.py",
    "workflows/quant/inputs/v4_limits.py",
    "workflows/quant/backtests/mtf.py",
    "workflows/quant/studies/v4_universe_search.py",
)


def _periods(clock):
    months = clock.to_period("M")
    starts = [clock[months == month][0].normalize() for month in months.unique()[4::2]]
    return {
        day: clock[clock.normalize() < day][-1].date().isoformat() for day in starts
    }


def _prefix(report, cutoff, initial):
    nav = np.array(
        [initial] + [v["equity"] for v in report["equity"] if v["date"] <= cutoff]
    )
    return dict(
        return_pct=100 * (nav[-1] / initial - 1),
        drawdown_pct=100 * float((1 - nav / np.maximum.accumulate(nav)).max()),
        closed=sum(
            1 for trade in report["trades"] if trade["exit_time"][:10] <= cutoff
        ),
    )


def choose_before(trials, cutoff):
    """Select only from valuations and exits observable by the preceding session."""
    eligible = []
    for trial in trials:
        prefix = trial["prefix"][cutoff]
        if prefix["closed"] >= 12:
            score = prefix["return_pct"] - 0.35 * prefix["drawdown_pct"]
            eligible.append((-score, trial["id"]))
    return min(eligible)[1] if eligible else SignalRule().key


def _digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def _audit(report):
    initial = PLAN.base.initial_cash
    metrics = report["metrics"]
    opened = sum(p["unrealized_pnl"] for p in report["open_positions"])
    if (
        abs(initial + metrics["realized_pnl"] + opened - metrics["ending_equity"])
        > 1e-5
    ):
        raise ValueError("Portfolio P&L does not reconcile to ending NAV")
    for campaign in report["trades"] + report["open_positions"]:
        for fill in campaign["fills"]:
            intraday = report.get("swing_exit", {}).get("intraday") and fill["side"] == "sell" and fill["reason"] in (
                "hour_support_exit", "half_volume_trim")
            decision, execution = fill["decision_time"], fill["time"]
            if decision >= execution or (not intraday and decision[:10] >= execution[:10]):
                raise ValueError("Same-session execution on a close signal")
            if (
                fill["observed_date"]
                and fill["observed_date"] > fill["decision_time"][:10]
            ):
                raise ValueError("Market data postdates a close decision")


def _run(series, clock, policies, plan, tape):
    return adaptive_tranches.simulate_adaptive(series, clock, policies, plan, tape=tape)


def run_search(series, context, folder, provenance, round_number=1, *, extension=None):
    sources = SOURCES
    if extension:
        rules = extension.rules
        sources = (*sources, *extension.sources)
        provenance = {**provenance, **getattr(extension, "inputs", {})}
    elif round_number == 4:
        from skills.quant.v4_online_signal import online_rules, train_priorities

        rules = online_rules()
        sources = (
            *sources,
            "skills/quant/v4_online_signal.py",
            "skills/quant/online_priority.py",
        )
    else:
        rules = signal_rules(round_number)
    root = project_root()
    clock = context.clock
    periods = _periods(clock)
    policy_digest = _digest(
        {d.date().isoformat(): asdict(context.policies[d.normalize()]) for d in clock}
    )
    declaration = dict(
        inputs=provenance,
        policy_sha256=policy_digest,
        prior_eligible=[str(d.date()) for d in sorted(context.prior_entries)],
        code_sha256=source_hashes(root, sources),
        execution=asdict(PLAN),
        calendar=[d.date().isoformat() for d in clock],
        stocks=len(series),
        selection="Warm up with V4 baseline for 4 calendar months. Every two months rank by realized prefix NAV return minus 0.35 times drawdown, requiring 12 completed campaigns. Ties use the rule id. Switch at that decision close, retain the same cash account.",
        interpretation="All fixed trials and the best full-period rule are retrospective. The schedule uses prior-session prefix NAV only; the year and fixed current universe were already studied.",
    )
    base = Path(folder) / _digest(declaration)[:16]
    freeze(base / "declaration.json", declaration, source_root=root)
    dest = base / (extension.name if extension else f"round_{round_number}")
    with file_lock(base / "search.lock") as acquired:
        if not acquired:
            raise RuntimeError("A search using the same tape is already running")
        freeze(dest / "grid.json", [asdict(r) for r in rules])
        book = SignalBook(series, context.prior_entries)
        if extension:
            book.scores.update(extension.prepare(book, dest))
        elif round_number == 4:
            scores, training = train_priorities(book, clock)
            book.scores.update(scores)
            write_json(dest / "monthly_models.json", training)
        tape = adaptive_tranches.AdaptiveTape(series, clock)
        trials = []
        for i, rule in enumerate(rules, 1):
            path = base / "trials" / (rule.key + ".json")
            trial = read_json(path, strict=True)
            if not trial:
                selection = book.select(rule)
                selected = book.portfolio([selection])
                report = _run(selected, clock, context.policies, PLAN, tape)
                trial = dict(
                    id=rule.key,
                    rule=asdict(rule),
                    metrics=report["metrics"],
                    eligible_signals=len(selection[0]),
                    stocks_with_entries=len(selected),
                    prefix={
                        end: _prefix(report, end, PLAN.base.initial_cash)
                        for end in periods.values()
                    },
                )
                write_json(path, trial)
            if trial["id"] != rule.key or trial["rule"] != asdict(rule):
                raise ValueError("Trial record does not match its frozen grid")
            trials.append(trial)
            if i % 10 == 0 or i == len(rules):
                logger.info(
                    "V4 signal grid %s/%s; best retrospective net %.2f%%",
                    i,
                    len(rules),
                    max(t["metrics"]["total_return_pct"] for t in trials),
                )
        by_key = {r.key: r for r in rules}
        winner = min(
            trials, key=lambda t: (-t["metrics"]["total_return_pct"], t["id"])
        )["id"]
        finalists = {}
        for name, gate, source in (
            ("original_pool", "v2", "native"),
            ("prior_market_gate", "v2", None),
            ("position_policy_only", "v4", None),
        ):
            group = [
                t
                for t in trials
                if t["rule"]["gate"] == gate
                and (source is None or t["rule"]["source"] == source)
            ]
            if group:
                finalists[name] = min(
                    group, key=lambda t: (-t["metrics"]["total_return_pct"], t["id"])
                )
        schedule = {clock[0].normalize(): SignalRule().key}
        schedule.update(
            {day: choose_before(trials, cutoff) for day, cutoff in periods.items()}
        )
        scheduled = []
        days = book.rows.day.to_numpy()
        starts = sorted(schedule)
        for i, day in enumerate(starts):
            indexes, scores = book.select(by_key[schedule[day]])
            mask = days[indexes] >= day.to_datetime64()
            if i + 1 < len(starts):
                mask &= days[indexes] < starts[i + 1].to_datetime64()
            scheduled.append((indexes[mask], scores))
        fixed = book.portfolio([book.select(by_key[winner])])
        forward = book.portfolio(scheduled)
        stress = replace(
            PLAN,
            base=replace(
                PLAN.base,
                commission_rate=2 * PLAN.base.commission_rate,
                minimum_commission=2 * PLAN.base.minimum_commission,
                slippage=2 * PLAN.base.slippage,
            ),
        )
        results = {
            "baseline": _run(
                book.portfolio([book.select(SignalRule())]),
                clock,
                context.policies,
                PLAN,
                tape,
            ),
            "best_full": _run(fixed, clock, context.policies, PLAN, tape),
            "best_full_stress": _run(fixed, clock, context.policies, stress, tape),
            "walk_forward": _run(forward, clock, context.policies, PLAN, tape),
        }
        original = finalists["original_pool"]["id"]
        if original != winner:
            results["best_original_pool"] = _run(
                book.portfolio([book.select(by_key[original])]),
                clock,
                context.policies,
                PLAN,
                tape,
            )
        split = pd.Timestamp("2026-07-01")
        july = next((d for d in periods if d >= split), None)
        if july is not None:
            chosen = by_key[schedule[july]]
            held = book.portfolio([book.select(chosen)])
            start, end = july.date().isoformat(), clock[-1].date().isoformat()
            held, later = (
                window_series(held, start, end),
                clock[clock.normalize() >= july],
            )
            results["july_frozen"] = adaptive_tranches.simulate_adaptive(
                held, later, context.policies, PLAN
            )
        if results["best_full"]["metrics"] != next(
            t["metrics"] for t in trials if t["id"] == winner
        ):
            raise ValueError("Selected trial failed exact portfolio replay")
        summary = dict(
            trials=len(trials),
            best_full=asdict(by_key[winner]),
            by_entry_pool={
                name: dict(id=t["id"], rule=t["rule"], metrics=t["metrics"])
                for name, t in finalists.items()
            },
            schedule={str(k.date()): asdict(by_key[v]) for k, v in schedule.items()},
            metrics={name: r["metrics"] for name, r in results.items()},
            names_scored=len(series),
            candidate_events=len(book.original),
        )
        for name, report in results.items():
            _audit(report)
            write_json(dest / (name + ".json"), report)
        write_json(dest / "summary.json", summary)
    return dest


def load_study(folder, *, max_entry_risk_pct=4.0):
    from workflows.quant.inputs.v4_context import (
        apply_execution_limits,
        load_v4_context,
    )
    from workflows.quant.inputs.v4_features import _version, load_features

    context = load_v4_context(folder)
    series, excluded = load_features(folder, max_entry_risk_pct=max_entry_risk_pct)
    series = apply_execution_limits(series, folder)
    provenance = {
        "manifest": digest(folder / "manifest.json"),
        "context": digest(folder / "context.pkl"),
        "features": digest(_version(folder, max_entry_risk_pct) / "complete.json"),
        "limits": digest(folder / "limits/manifest.json"),
        "excluded": excluded,
    }
    return series, context, provenance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--round", type=int, choices=(1, 2, 3, 4), default=1)
    args = parser.parse_args()
    folder = args.folder.resolve()
    series, context, provenance = load_study(folder)
    print(run_search(series, context, folder / "search", provenance, args.round))


if __name__ == "__main__":
    main()
