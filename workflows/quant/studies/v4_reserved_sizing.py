"""Measure confirmed range-market sizing with pre-auction cash and seat reservations."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from core.local_state import read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.v4_breadth_policy import breadth_conditions
from skills.quant.v4_opportunity_mix import Mix
from skills.quant.v4_reserved_sizing import MODES, close_sizing, leader_sessions
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_auction_reservation import replay
from workflows.quant.studies.v4_breadth_policy import CUTOFF, _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import FILES, MixAccount
from workflows.quant.studies.v4_reserved_mix import fresh
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


log = get_logger(__name__)
MIXES = {
    "trends": Mix(("sector", "leaders", "steps"), "trend_bids", "agreement"),
    "reversal_pullback": Mix(("gap", "leaders"), "trend_bids", "round_robin"),
    "combined": Mix(("sector", "gap", "leaders", "steps"), "trend_bids", "agreement"),
}
CONDITIONAL = {"original", "confirmed_85", "confirmed_full", "tiered", "either_full"}
SOURCES = (
    *FILES,
    "skills/quant/v4_breadth_policy.py",
    "skills/quant/v4_reserved_sizing.py",
    "workflows/quant/studies/v4_auction_reservation.py",
    "workflows/quant/studies/v4_reserved_mix.py",
    "workflows/quant/studies/v4_reserved_sizing.py",
)


def context(panel):
    series, ctx, inputs = load_native_study(panel)
    manifest = read_json(panel / "manifest.json", strict=True)
    if {s.code for s in series} != {m["ts_code"] for m in manifest["members"]}:
        raise ValueError("Incomplete universe")
    account = MixAccount(series, ctx, manifest["members"])
    chosen = {k: account.signals(v) for k, v in MIXES.items()}
    leaders = {k: leader_sessions(v) for k, v in chosen.items()}
    raw = pd.read_pickle(panel / "context.pkl")
    conditions = breadth_conditions(
        raw["breadth"], pd.DatetimeIndex(raw["sentiment_calendar"])
    )
    plans = {}
    for k in MIXES:
        for mode in MODES:
            policies = {
                d: close_sizing(p, conditions.at[d], d in leaders[k], mode)
                for d, p in ctx.policies.items()
            }
            plans[k, mode] = SimpleNamespace(
                ctx=replace(ctx, policies=policies), tape=account.tape
            )
    return chosen, plans, inputs, manifest


def _compare(actual, original):
    if [v["date"] for v in actual["equity"]] != [v["date"] for v in original["equity"]]:
        raise ValueError("Incompatible daily comparisons")
    rows = []
    by_date = {row["date"]: row for row in original["equity"]}
    for line in actual["equity"]:
        base = by_date[line["date"]]
        p, b = line["decision_policy"], base["decision_policy"]
        if {
            k: v for k, v in p.items() if k not in {"risk_multiplier", "entry_weights"}
        } != {
            k: v for k, v in b.items() if k not in {"risk_multiplier", "entry_weights"}
        } or not b["risk_multiplier"] <= p["risk_multiplier"] <= 1:
            raise ValueError("Invalid change to risk, exits or exposure caps")
        rows.append(
            dict(
                date=line["date"],
                base_nav=base["equity"],
                nav=line["equity"],
                base_exposure=base["exposure"],
                exposure=line["exposure"],
                plan_multiplier=p["risk_multiplier"],
                base_multiplier=b["risk_multiplier"],
                first_weight=p["entry_weights"][0],
                base_first_weight=b["entry_weights"][0],
                nav_difference=line["equity"] - base["equity"],
            )
        )
    return rows


def _spec(trial):
    return dict(mix=trial["mix"], mode=trial["mode"])


def run(panel, reference, locked):
    reference_folder = reference.parent
    original = read_json(reference_folder / "declaration.json", strict=True)
    names, plans, inputs, manifest = context(panel)
    if any(
        json.loads(json.dumps(asdict(m))) not in original["combinations"]
        for m in MIXES.values()
    ):
        raise ValueError(
            "A requested stock mix is absent from the frozen selector grid"
        )
    sources = source_hashes(project_root(), SOURCES)
    if any(sources[k] != v for k, v in original["code_sha256"].items()):
        raise ValueError("Underlying selector implementation changed")

    def evaluate(sel, stress=False, july=False):
        local = plans[sel["mix"], sel["mode"]]
        stocks = names[sel["mix"]]
        if july:
            return fresh(local, stocks, pd.Timestamp("2026-07-01"))
        return replay(local, stocks, _stress() if stress else PLAN)

    if locked:
        saved = read_json(locked, strict=True)
        stamp = read_json(locked.parent / "declaration.json", strict=True)
        if (
            stamp["code_sha256"] != sources
            or stamp["reference"] != digest(reference)
            or manifest["extension"]["base_manifest_sha256"]
            != stamp["inputs"]["manifest"]
        ):
            raise ValueError("Forward panel or source differs")
        out = locked.parent / f"frozen_to_{manifest['end']}"
        summary = {}
        for name, sel, stress in (
            ("full", saved["best_full"], False),
            ("full_stress", saved["best_full"], True),
            ("matched", dict(mix=saved["best_full"]["mix"], mode="original"), False),
            ("june_choice", saved["june_choice"], False),
        ):
            report = evaluate(sel, stress)
            prior = read_json(locked.parent / (name + ".json"), strict=True)
            last = prior["equity"][-1]["date"]
            for rows in ("equity", "reservations"):
                historical = [x for x in report[rows] if x["date"] <= last]
                if json.loads(json.dumps(historical)) != prior[rows]:
                    raise ValueError(f"Prior portfolio {rows} changed")
            if prefix_fills(report, last) != prefix_fills(prior, last):
                raise ValueError("Previously executed orders changed")
            write_json(out / (name + ".json"), report)
            summary[name] = report["metrics"]
        write_json(
            out / "summary.json",
            dict(
                locked=digest(locked),
                selected=saved["best_full"],
                inputs=inputs,
                prior_nav_fills_reservations_match=True,
                metrics=summary,
            ),
        )
        return out
    if inputs != original["inputs"]:
        raise ValueError("Original inputs changed")
    decl = dict(
        inputs=inputs,
        reference=digest(reference),
        code_sha256=sources,
        mixes={k: asdict(v) for k, v in MIXES.items()},
        modes=list(MODES),
        execution=asdict(PLAN),
        selection_cutoff=CUTOFF,
        selectable=sorted(CONDITIONAL),
        semantics="Rank identical candidates across sizing variants. Eligible close must be an existing balanced V4 range, original 0.70 risk, confirmed inputs, and no deterioration. Sector confirmation requires every preferred probe that close to independently qualify in the existing quiet-leaders lane. Market confirmation uses closed market-wide breadth. Raise only per-name planned risk multiplier and initial tranche split. Total exposure, max positions, stops, targeting, fees, trend/weak/unknown/panic sessions retain their original values. Unconditional 0.85/442 and 1.00/532 or 442 controls apply on all otherwise eligible closes.",
        selection="Best retrospective candidate is chosen among conditional policies and their original controls. June 30 selection uses prefix net return minus 0.35 times drawdown and at least 12 closed campaigns. Study choices and universe are retrospective.",
    )
    out = panel / "reserved_sizing" / _digest(decl)[:16]
    freeze(out / "declaration.json", decl, source_root=project_root())
    trials = []
    originals = {}
    for mix in MIXES:
        for mode in MODES:
            s = dict(mix=mix, mode=mode)
            r = evaluate(s)
            if mode == "original":
                originals[mix] = r
                prior = {
                    "trends": "report.json",
                    "reversal_pullback": "gap_leaders.json",
                }.get(mix)
                if prior:
                    audit = read_json(
                        reference_folder / "auction_reservation" / prior, strict=True
                    )
                    if audit and r["metrics"] != audit["metrics"]:
                        raise ValueError(
                            "Original reservation report failed to reproduce"
                        )
            diff = _compare(r, originals[mix])
            trials.append(
                dict(
                    **s,
                    metrics=r["metrics"],
                    prefix=_prefix(r, CUTOFF, PLAN.base.initial_cash),
                    raised_days=sum(
                        x["plan_multiplier"] > x["base_multiplier"] for x in diff
                    ),
                    larger_probe_days=sum(
                        x["first_weight"] > x["base_first_weight"] for x in diff
                    ),
                )
            )
        log.info("Finished %s reserved sizing controls", mix)
    eligible = [t for t in trials if t["mode"] in CONDITIONAL]
    best = min(
        eligible, key=lambda t: (-t["metrics"]["total_return_pct"], t["mix"], t["mode"])
    )
    mature = [t for t in eligible if t["prefix"]["closed"] >= 12]
    june = min(
        mature,
        key=lambda t: (
            -t["prefix"]["return_pct"] + 0.35 * t["prefix"]["drawdown_pct"],
            t["mix"],
            t["mode"],
        ),
    )
    sel, prior = _spec(best), _spec(june)
    reports = {}
    for name, s, stress, july in (
        ("full", sel, False, False),
        ("full_stress", sel, True, False),
        ("matched", dict(mix=sel["mix"], mode="original"), False, False),
        ("june_choice", prior, False, False),
        ("july_frozen", prior, False, True),
        ("july_matched", dict(mix=prior["mix"], mode="original"), False, True),
    ):
        reports[name] = evaluate(s, stress, july)
        write_json(out / (name + ".json"), reports[name])
    if reports["full"]["metrics"] != best["metrics"]:
        raise ValueError("Winning policy did not reproduce")
    write_json(
        out / "daily_vs_original.json", _compare(reports["full"], reports["matched"])
    )
    write_json(
        out / "july_daily_vs_original.json",
        _compare(reports["july_frozen"], reports["july_matched"]),
    )
    write_json(
        out / "summary.json",
        dict(
            stocks=len(manifest["members"]),
            trials=trials,
            best_full=sel,
            june_choice=prior,
            metrics={k: r["metrics"] for k, r in reports.items()},
            winner_days=Counter(
                f"{x['plan_multiplier']:.2f}/{x['first_weight']:.2f}"
                for x in _compare(reports["full"], reports["matched"])
            ),
        ),
    )
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("panel", type=Path)
    p.add_argument("reference", type=Path)
    p.add_argument("--frozen", type=Path)
    a = p.parse_args()
    print(run(a.panel, a.reference, a.frozen))
