"""Compare predeclared auction discounts with identical reserved capital and stock signals."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace

from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from skills.quant.adaptive_tranches import AdaptiveTape
from skills.quant.v4_bid_curve import CURVES, DeclaredBidTape, declare_limits
from skills.quant.v4_opportunity_mix import Mix
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_auction_reservation import replay
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import FILES, MixAccount
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


COMBINATIONS = {
    "leaders_gap": Mix(("gap", "leaders"), "trend_bids", "round_robin"),
    "leaders_steps": Mix(("sector", "leaders", "steps"), "trend_bids", "agreement"),
}
REFERENCES = {"leaders_gap": "gap_leaders.json", "leaders_steps": "report.json"}
SOURCES = (
    *FILES,
    "workflows/quant/studies/v4_auction_reservation.py",
    "skills/quant/v4_bid_curve.py",
    "workflows/quant/studies/v4_bid_curve.py",
)
CUTOFF = "2026-06-30"


def run_report(account, chosen, curve, cap_gap=False, plan=PLAN, start=None, *, review_swing=None,
               holding_caps=None, share_budget=False):
    ctx, tape = account.ctx, account.tape
    orders = declare_limits(chosen, ctx.policies, curve, cap_gap=cap_gap)
    if start:
        clock = ctx.clock[ctx.clock.normalize() >= start]
        orders = window_series(orders, start, str(clock[-1].date()))
        ctx = replace(ctx, clock=clock)
        tape = AdaptiveTape(orders, clock)
    wrapped = DeclaredBidTape(tape, plan.base.slippage)
    return replay(SimpleNamespace(ctx=ctx, tape=wrapped), orders, plan, review_swing=review_swing,
                  holding_caps=holding_caps, share_budget=share_budget)


def _match(report, frozen, through):
    actual = json.loads(
        json.dumps([v for v in report["equity"] if v["date"] <= through])
    )
    if actual != frozen["equity"] or prefix_fills(report, through) != prefix_fills(
        frozen, through
    ):
        raise ValueError("Reserved equity or fills differ from the frozen reference")


def _curve(label):
    return next(c for c in CURVES if c.name == label)


def _choices(trials):
    eligible = [t for t in trials if t["prefix"]["closed"] >= 12]
    original = next(t for t in trials if t["curve"] == "original" and not t["cap_gap"])
    walk = (
        max(
            eligible,
            key=lambda t: t["prefix"]["return_pct"]
            - 0.35 * t["prefix"]["drawdown_pct"],
        )
        if eligible
        else original
    )
    return dict(
        original=original,
        full_best=max(trials, key=lambda t: t["metrics"]["total_return_pct"]),
        june=walk,
    )


def run(panel, controls, selection=None):
    series, ctx, inputs = load_native_study(panel)
    spec = read_json(panel / "manifest.json", strict=True)
    account = MixAccount(series, ctx, spec["members"])
    choices = {k: account.signals(v) for k, v in COMBINATIONS.items()}
    baseline = {k: digest(controls / v) for k, v in REFERENCES.items()}
    decl = dict(
        inputs=inputs,
        code_sha256=source_hashes(project_root(), SOURCES),
        curves=[asdict(c) for c in CURVES],
        combinations={k: asdict(v) for k, v in COMBINATIONS.items()},
        controls=baseline,
        plan=asdict(PLAN),
        selected_through=CUTOFF,
        stocks=len(series),
        selection="Per mix, choose prefix return minus 0.35 times drawdown among trials with 12 completed campaigns. Freeze at June close and start July with cash.",
        scope="Prior-close raw bid rounded down to fen; require slipped auction open strictly below it. Preserve original uncapped gap control and separately cap gaps using the same curve. Prior-cash and seats reserved before opening outcomes.",
    )
    if selection:
        saved = read_json(selection, strict=True)
        prior = read_json(selection.parent / "declaration.json", strict=True)
        if (
            prior["code_sha256"] != decl["code_sha256"]
            or prior["controls"] != baseline
            or spec["extension"]["base_manifest_sha256"] != prior["inputs"]["manifest"]
        ):
            raise ValueError("Extension does not match the frozen study")
        out = selection.parent / ("frozen_to_" + spec["end"])
        summary = {}
        for name, configs in saved["choices"].items():
            metrics = {}
            for label, c in configs.items():
                path = selection.parent / (name + "_" + label + ".json")
                ref = read_json(path, strict=True)
                r = run_report(
                    account,
                    choices[name],
                    _curve(c["curve"]),
                    c["cap_gap"],
                    start="2026-07-01" if label == "june" else None,
                )
                _match(r, ref, ref["equity"][-1]["date"])
                write_json(out / path.name, r)
                metrics[label] = r["metrics"]
            summary[name] = metrics
        write_json(
            out / "summary.json",
            dict(
                source_summary=digest(selection),
                panel=inputs,
                historical_curves_equity_and_fills_equal=True,
                metrics=summary,
            ),
        )
        return out
    out = panel / "bid_curves" / _digest(decl)[:16]
    freeze(out / "declaration.json", decl, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Bid curve study is already running")
        result, trials, metrics = {}, {}, {}
        for name, chosen in choices.items():
            candidates = []
            for curve in CURVES:
                for cap_gap in (False, True) if name == "leaders_gap" else (False,):
                    p = out / "trials" / f"{name}_{curve.name}_{int(cap_gap)}.json"
                    t = read_json(p, strict=True)
                    if not t:
                        r = run_report(account, chosen, curve, cap_gap)
                        if curve.name == "original" and not cap_gap:
                            ref = read_json(controls / REFERENCES[name], strict=True)
                            _match(r, ref, spec["end"])
                            if r["metrics"] != ref["metrics"]:
                                raise ValueError(
                                    "Original reserved control failed exact reproduction"
                                )
                        t = dict(
                            curve=curve.name,
                            cap_gap=cap_gap,
                            metrics=r["metrics"],
                            prefix=_prefix(r, CUTOFF, PLAN.base.initial_cash),
                        )
                        write_json(p, t)
                    candidates.append(t)
            selected = _choices(candidates)
            result[name] = {
                k: {i: v[i] for i in ("curve", "cap_gap")} for k, v in selected.items()
            }
            trials[name] = len(candidates)
            metrics[name] = {}
            for label, c in selected.items():
                r = run_report(
                    account,
                    chosen,
                    _curve(c["curve"]),
                    c["cap_gap"],
                    start="2026-07-01" if label == "june" else None,
                )
                write_json(out / (name + "_" + label + ".json"), r)
                metrics[name][label] = r["metrics"]
                if label != "original":
                    stressed = run_report(
                        account,
                        chosen,
                        _curve(c["curve"]),
                        c["cap_gap"],
                        _stress(),
                        start="2026-07-01" if label == "june" else None,
                    )
                    write_json(out / (name + "_" + label + "_stress.json"), stressed)
                    metrics[name][label + "_stress"] = stressed["metrics"]
        write_json(
            out / "summary.json",
            dict(
                choices=result,
                trials=trials,
                metrics=metrics,
                original_reserved_controls_exact=True,
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("controls", type=Path)
    parser.add_argument("--selection", type=Path)
    args = parser.parse_args()
    print(run(args.panel.resolve(), args.controls.resolve(), args.selection))
