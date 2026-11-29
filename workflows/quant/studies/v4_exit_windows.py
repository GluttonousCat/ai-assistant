"""Compare staged exits at the same initial risk and pre-auction reservations."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace

from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from skills.quant.v4_opportunity_mix import Mix
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_bid_curve import SOURCES, _curve, run_report
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import MixAccount
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


MIXES = (
    Mix(("gap", "leaders"), "trend_bids"),
    Mix(("sector", "leaders", "steps"), "trend_bids", "agreement"),
    Mix(("gap", "peer", "steps"), "market_bid", "reversal_first"),
    Mix(("sector", "gap", "peer", "steps"), "trend_bids"),
)
# Targets, break-even threshold and minimum duration before a structural exit.
WINDOWS = {
    "original": None,
    "ride": ((8, 14, 5), (5, 9, 4), 5),
    "patient": ((9, 16, 6), (6, 10, 4), 6),
    "early_lock": ((6, 10, 3), (4, 7, 2), 4),
    "quick_harvest": ((5, 9, 3), (3, 5, 2), 3),
    "range_harvest": ((8, 12, 4), (3, 6, 2.5), 4),
    "protect_runner": ((8, 15, 3), (5, 10, 2.5), 5),
    "keep_tail": ((8, 14, 4), (6, 9, 3), 4),
}


def exit_terms(ctx, name, plan, *, max_entry_risk_pct=None):
    if max_entry_risk_pct is not None:
        if not 0 < max_entry_risk_pct <= 10:
            raise ValueError("Invalid entry-distance ceiling")
        policies = {
            day: replace(policy, max_entry_risk_pct=max_entry_risk_pct)
            if policy.state == "full" and policy.max_entry_risk_pct == 4.0 else policy
            for day, policy in ctx.policies.items()
        }
        ctx = replace(ctx, policies=policies)
        plan = replace(plan, base=replace(plan.base, max_entry_risk_pct=max_entry_risk_pct))
    if name == "original":
        return ctx, plan
    trend, sideways, minimum = WINDOWS[name]
    policies = {}
    for d, p in ctx.policies.items():
        if p.state not in ("full", "balanced"):
            policies[d] = p
            continue
        first, second, protect = trend if p.regime == "trend_up" else sideways
        weights = (0.4, 0.4, 0.2) if name == "keep_tail" else p.exit_weights
        policies[d] = replace(
            p,
            take_profit_pct=(first, second),
            protect_at_pct=protect,
            exit_weights=weights,
        )
    return replace(ctx, policies=policies), replace(
        plan, base=replace(plan.base, min_trend_holding_bars=minimum)
    )


def run(panel, frozen=None):
    series, ctx, inputs = load_native_study(panel)
    manifest = read_json(panel / "manifest.json", strict=True)
    account = MixAccount(series, ctx, manifest["members"])
    signals = [account.signals(m) for m in MIXES]
    files = (*SOURCES, "workflows/quant/studies/v4_exit_windows.py")
    src = source_hashes(project_root(), files)
    rules = [
        dict(mix=i, curve=c, window=w)
        for i in range(len(MIXES))
        for c in ("original", "moderate_discount")
        for w in WINDOWS
    ]

    def evaluate(rule, plan=PLAN, start=None):
        context, configured = exit_terms(ctx, rule["window"], plan)
        return run_report(
            SimpleNamespace(ctx=context, tape=account.tape),
            signals[rule["mix"]],
            _curve(rule["curve"]),
            False,
            configured,
            start,
        )

    if frozen:
        decl = read_json(frozen.parent / "declaration.json", strict=True)
        if (
            src != decl["code_sha256"]
            or manifest["extension"]["base_manifest_sha256"]
            != decl["inputs"]["manifest"]
        ):
            raise ValueError("Original exit study or quote panel changed")
        rule = read_json(frozen, strict=True)["best_full"]
        base = read_json(frozen.parent / "best_full.json", strict=True)
        r = evaluate(rule)
        cutoff = base["equity"][-1]["date"]
        if (
            prefix_fills(r, cutoff) != prefix_fills(base, cutoff)
            or json.loads(json.dumps([d for d in r["equity"] if d["date"] <= cutoff]))
            != base["equity"]
            or [v for v in r["reservations"] if v["date"] <= cutoff]
            != base["reservations"]
        ):
            raise ValueError(
                "Prior exits, reservations or NAV changed during extension"
            )
        out = frozen.parent / ("frozen_to_" + manifest["end"])
        write_json(out / "all.json", r)
        write_json(
            out / "summary.json",
            dict(
                rule=rule,
                prefix_matches=True,
                source=digest(frozen),
                metrics=r["metrics"],
            ),
        )
        return out
    decl = dict(
        inputs=inputs,
        code_sha256=src,
        grid=rules,
        mixes=[asdict(m) for m in MIXES],
        terms=WINDOWS,
        description="Only exit settings change within each fixed entry and bid control. Initial structural distance, name risk, gross caps and prior-close cash reservations remain in force.",
        cutoff="2026-06-30",
    )
    out = panel / "exit_windows" / _digest(decl)[:16]
    freeze(out / "declaration.json", decl, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Exit window study is already running")
        trials = []
        for rule in rules:
            path = out / "trials" / (_digest(rule)[:16] + ".json")
            t = read_json(path, strict=True)
            if not t:
                r = evaluate(rule)
                t = dict(
                    rule=rule,
                    metrics=r["metrics"],
                    prefix=_prefix(r, decl["cutoff"], PLAN.base.initial_cash),
                )
                write_json(path, t)
            trials.append(t)
        chosen = max(trials, key=lambda t: t["metrics"]["total_return_pct"])["rule"]
        july = max(
            (t for t in trials if t["prefix"]["closed"] >= 12),
            key=lambda t: t["prefix"]["return_pct"]
            - 0.35 * t["prefix"]["drawdown_pct"],
        )["rule"]
        reports = dict(
            best_full=evaluate(chosen),
            best_full_stress=evaluate(chosen, _stress()),
            same_entries=evaluate({**chosen, "window": "original"}),
            july_frozen=evaluate(july, start="2026-07-01"),
        )
        for k, r in reports.items():
            write_json(out / (k + ".json"), r)
        write_json(
            out / "summary.json",
            dict(
                names_scored=len(series),
                trials=len(trials),
                best_full=chosen,
                july=july,
                metrics={k: r["metrics"] for k, r in reports.items()},
            ),
        )
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("panel", type=Path)
    p.add_argument("--frozen", type=Path)
    a = p.parse_args()
    print(run(a.panel, a.frozen))
