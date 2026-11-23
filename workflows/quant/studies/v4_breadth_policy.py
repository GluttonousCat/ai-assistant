"""Compare fixed close-of-day breadth overlays on complete, frozen V4 stock panels."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path

import pandas as pd

from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.adaptive_tranches import AdaptiveTape, simulate_adaptive
from skills.quant.v4_breadth_policy import (
    POLICIES,
    breadth_conditions,
    portfolio_policies,
)
from skills.quant.v4_signal_search import SignalBook, SignalRule
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import (
    SOURCES,
    _audit,
    _digest,
    _prefix,
    load_study,
)
from workflows.quant.studies.volume_trend_30f import PLAN


logger = get_logger(__name__)
FILES = (
    *SOURCES,
    "skills/quant/sentiment_cycle.py",
    "skills/quant/v4_breadth_policy.py",
    "workflows/quant/studies/v4_breadth_policy.py",
    "workflows/quant/studies/v4_rule_replay.py",
)
RULES = (
    SignalRule(),
    *(
        SignalRule("staircase", gate, "quiet_strength", daily_limit=2)
        for gate in ("v2", "v4")
    ),
    *(SignalRule("native", gate, "quiet_strength") for gate in ("v2", "v4")),
)
CUTOFF = "2026-06-30"


def choose_prefix(trials):
    eligible = [t for t in trials if t["prefix"]["closed"] >= 12]
    if not eligible:
        return next(
            t for t in trials if t["rule"] == asdict(RULES[0]) and t["policy"] == "v4"
        )
    return min(
        eligible,
        key=lambda t: (
            -t["prefix"]["return_pct"] + 0.35 * t["prefix"]["drawdown_pct"],
            SignalRule(**t["rule"]).key,
            t["policy"],
        ),
    )


def _spec(trial):
    return {"rule": trial["rule"], "policy": trial["policy"]}


def _inputs(panel):
    series, context, inputs = load_study(panel)
    spec = read_json(panel / "manifest.json", strict=True)
    if {m["ts_code"] for m in spec["members"]} != {s.code for s in series} | set(
        inputs["excluded"]
    ):
        raise ValueError("Frozen membership differs from the feature universe")
    raw = pd.read_pickle(panel / "context.pkl")
    conditions = breadth_conditions(
        raw["breadth"], pd.DatetimeIndex(raw["sentiment_calendar"])
    )
    policies = {
        k: portfolio_policies(context.policies, conditions, k) for k in POLICIES
    }
    return (
        context.clock,
        policies,
        inputs,
        SignalBook(series, context.prior_entries),
        AdaptiveTape(series, context.clock),
    )


def _stress():
    return replace(
        PLAN,
        base=replace(
            PLAN.base,
            commission_rate=2 * PLAN.base.commission_rate,
            minimum_commission=2 * PLAN.base.minimum_commission,
            slippage=2 * PLAN.base.slippage,
        ),
    )


def run(panel):
    clock, policies, inputs, book, tape = _inputs(panel)
    initial = PLAN.base.initial_cash
    declaration = dict(
        inputs=inputs,
        code_sha256=source_hashes(project_root(), FILES),
        execution=asdict(PLAN),
        rules=[asdict(r) for r in RULES],
        policies=list(POLICIES),
        policy_hashes={
            k: _digest([asdict(p) for p in group.values()])
            for k, group in policies.items()
        },
        selection_cutoff=CUTOFF,
        selection="Choose before July by highest prefix return minus 0.35 times prefix drawdown, with >=12 closed campaigns. July portfolios start flat.",
        semantics="Close breadth uses upside/downside 9.5% move counts and confirmed L1 coverage. A deteriorating close suppresses new positions and adds, caps exposure at 25%, and queues trims at the next executable open. On confirmation retain hard protections, enter 532 in trends or 442 on recovery. Cycle uses 7/12 and 5/8 profit windows; harvest uses 5/9 and 3.5/6. All other states use V4.",
        limitations="Fixed latest-listed universe and stock presets chosen during prior research on 2026. All full-period choices are retrospective.",
    )
    out = panel / "breadth_policy" / _digest(declaration)[:16]
    freeze(out / "declaration.json", declaration, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("A study with these inputs is running")
        trials = []
        for rule in RULES:
            stocks = book.portfolio([book.select(rule)])
            for mode in POLICIES:
                path = out / "trials" / f"{rule.key}-{mode}.json"
                trial = read_json(path, strict=True)
                if not trial:
                    report = simulate_adaptive(
                        stocks, clock, policies[mode], PLAN, tape=tape
                    )
                    _audit(report)
                    trial = dict(
                        rule=asdict(rule),
                        policy=mode,
                        names=len(stocks),
                        metrics=report["metrics"],
                        prefix=_prefix(report, CUTOFF, initial),
                    )
                    write_json(path, trial)
                trials.append(trial)
            logger.info(
                "V4 breadth portfolio: %s/%s configurations",
                len(trials),
                len(RULES) * len(POLICIES),
            )
        winner = min(
            trials,
            key=lambda t: (
                -t["metrics"]["total_return_pct"],
                SignalRule(**t["rule"]).key,
                t["policy"],
            ),
        )
        prior = choose_prefix(trials)
        results = {}
        for name, sel, mode, start, plan in (
            ("baseline", asdict(RULES[0]), "v4", None, PLAN),
            ("best_full", winner["rule"], winner["policy"], None, PLAN),
            ("matched_v4", winner["rule"], "v4", None, PLAN),
            ("best_full_stress", winner["rule"], winner["policy"], None, _stress()),
            ("july_frozen", prior["rule"], prior["policy"], "2026-07-01", PLAN),
            ("july_matched_v4", prior["rule"], "v4", "2026-07-01", PLAN),
        ):
            stocks = book.portfolio([book.select(SignalRule(**sel))])
            if start:
                subset = window_series(stocks, start, str(clock[-1].date()))
                report = simulate_adaptive(
                    subset, clock[clock >= start], policies[mode], plan
                )
            else:
                report = simulate_adaptive(
                    stocks, clock, policies[mode], plan, tape=tape
                )
            _audit(report)
            write_json(out / f"{name}.json", report)
            results[name] = report["metrics"]
        if results["best_full"] != winner["metrics"]:
            raise ValueError("Winner did not reproduce on the original tape")
        write_json(
            out / "summary.json",
            dict(
                best_full=_spec(winner),
                july_selection=_spec(prior),
                metrics=results,
                trials=trials,
                universe=len(book.series),
                candidate_events=len(book.original),
                last_session=str(clock[-1].date()),
                declaration_sha256=digest(out / "declaration.json"),
                states={
                    k: pd.Series([p.state for p in v.values()]).value_counts().to_dict()
                    for k, v in policies.items()
                },
            ),
        )
    return out


def replay(panel, summary):
    chosen = read_json(summary, strict=True)
    previous = summary.parent / "declaration.json"
    declaration = read_json(previous, strict=True)
    if chosen["declaration_sha256"] != digest(previous) or declaration[
        "code_sha256"
    ] != source_hashes(project_root(), FILES):
        raise ValueError(
            "Original research sources or selection declaration have changed"
        )
    manifest = read_json(panel / "manifest.json", strict=True)
    if (
        manifest["extension"]["base_manifest_sha256"]
        != declaration["inputs"]["manifest"]
    ):
        raise ValueError("Replay panel does not extend the frozen selection panel")
    clock, policies, inputs, book, tape = _inputs(panel)
    selected = chosen["best_full"]
    stocks = book.portfolio([book.select(SignalRule(**selected["rule"]))])
    report = simulate_adaptive(
        stocks, clock, policies[selected["policy"]], PLAN, tape=tape
    )
    _audit(report)
    base = read_json(summary.parent / "best_full.json", strict=True)
    cutoff = chosen["last_session"]
    prefix = [r for r in report["equity"] if r["date"] <= cutoff]
    if json.loads(json.dumps(prefix)) != base["equity"] or prefix_fills(
        report, cutoff
    ) != prefix_fills(base, cutoff):
        raise ValueError("Replay changed the original trades or daily NAV")
    out = summary.parent / f"frozen_to_{clock[-1].date()}"
    write_json(out / "all.json", report)
    write_json(
        out / "summary.json",
        dict(
            selected=selected,
            source_summary=digest(summary),
            inputs=inputs,
            cutoff=cutoff,
            new_sessions=sum(str(d.date()) > cutoff for d in clock),
            full_prefix_matches=True,
            metrics=report["metrics"],
        ),
    )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    print(replay(args.panel, args.replay) if args.replay else run(args.panel))
