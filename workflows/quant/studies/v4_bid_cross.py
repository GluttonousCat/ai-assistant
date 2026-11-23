"""Cross one previously selected bid curve with two prespecified reserved signal combinations."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path

from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from skills.quant.v4_opportunity_mix import Mix
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_bid_curve import (
    CUTOFF,
    SOURCES,
    _curve,
    _match,
    run_report,
)
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import MixAccount
from workflows.quant.studies.v4_universe_search import _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


MIXES = {
    "gap_peer_steps": Mix(("gap", "peer", "steps"), "market_bid", "reversal_first"),
    "gap_leaders": Mix(("gap", "leaders"), "trend_bids", "round_robin"),
}
VARIANTS = ("original", "all_discount", "gap_uncapped")


def _orders(selected, variant):
    if variant != "gap_uncapped":
        return selected
    return [
        replace(
            stock,
            signals=[
                {**s, "evidence": {**s["evidence"], "opening_bid_mode": "uncapped"}}
                if s["evidence"]["opportunity_lane"] == "gap"
                else s
                for s in stock.signals
            ],
        )
        for stock in selected
    ]


def run(panel, reserved, previous, selection=None):
    series, ctx, inputs = load_native_study(panel)
    spec = read_json(panel / "manifest.json", strict=True)
    account = MixAccount(series, ctx, spec["members"])
    trial_paths = {
        key: reserved / "trials" / (_digest(asdict(mix))[:16] + ".json")
        for key, mix in MIXES.items()
    }
    past = read_json(previous, strict=True)
    if not all(
        v["full_best"]["curve"] == "moderate_discount" for v in past["choices"].values()
    ):
        raise ValueError("Expected the curve from the prespecified prior study")
    refs = {k: digest(path) for k, path in trial_paths.items()}
    files = (*SOURCES, "workflows/quant/studies/v4_bid_cross.py")
    decl = dict(
        inputs=inputs,
        code_sha256=source_hashes(project_root(), files),
        combinations={k: asdict(v) for k, v in MIXES.items()},
        variants=list(VARIANTS),
        curve=asdict(_curve("moderate_discount")),
        controls=refs,
        prior_curve_study=digest(previous),
        stocks=len(series),
        selection="Six nominated combinations and curves, including two original controls. Fixed before cross results. Prior study already explored 2026; July is a historical split.",
    )
    if selection:
        prior = read_json(selection.parent / "declaration.json", strict=True)
        if (
            spec["extension"]["base_manifest_sha256"] != prior["inputs"]["manifest"]
            or prior["code_sha256"] != decl["code_sha256"]
            or prior["controls"] != refs
            or prior["prior_curve_study"] != digest(previous)
        ):
            raise ValueError("Frozen bid cross or extension differs")
        out = selection.parent / ("frozen_to_" + spec["end"])
    else:
        out = panel / "bid_cross" / _digest(decl)[:16]
        freeze(out / "declaration.json", decl, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Bid cross is already running")
        metrics = {}
        for lane, mix in MIXES.items():
            chosen = account.signals(mix)
            for variant in VARIANTS:
                key = lane + "_" + variant
                curve = _curve(
                    "original" if variant == "original" else "moderate_discount"
                )
                args = (
                    account,
                    _orders(chosen, variant),
                    curve,
                    variant == "all_discount",
                )
                reports = dict(
                    full=run_report(*args),
                    july=run_report(*args, start="2026-07-01"),
                    stress=run_report(*args, plan=_stress()),
                )
                if (
                    variant == "original"
                    and not selection
                    and reports["full"]["metrics"]
                    != read_json(trial_paths[lane], strict=True)["metrics"]
                ):
                    raise ValueError(
                        "Original reserved metrics do not reproduce the selected combination"
                    )
                for label, r in reports.items():
                    name = key + "_" + label + ".json"
                    if selection:
                        ref = read_json(selection.parent / name, strict=True)
                        end = ref["equity"][-1]["date"]
                        _match(r, ref, end)
                        if (
                            json.loads(
                                json.dumps(
                                    [x for x in r["reservations"] if x["date"] <= end]
                                )
                            )
                            != ref["reservations"]
                        ):
                            raise ValueError("Original reserved cash or seats changed")
                    write_json(out / name, r)
                row = {k: v["metrics"] for k, v in reports.items()}
                row["june_prefix"] = _prefix(
                    reports["full"], CUTOFF, PLAN.base.initial_cash
                )
                metrics[key] = row
        eligible = [k for k, v in metrics.items() if v["june_prefix"]["closed"] >= 12]
        june = max(
            eligible,
            key=lambda k: metrics[k]["june_prefix"]["return_pct"]
            - 0.35 * metrics[k]["june_prefix"]["drawdown_pct"],
        )
        if selection and june != read_json(selection, strict=True)["june_choice"]:
            raise ValueError("Extension changed June's selection")
        write_json(
            out / "summary.json",
            dict(
                trials=6,
                metrics=metrics,
                june_choice=june,
                source_summary=digest(selection) if selection else None,
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reserved", type=Path)
    parser.add_argument("previous", type=Path)
    parser.add_argument("--selection", type=Path)
    args = parser.parse_args()
    print(
        run(
            args.panel.resolve(),
            args.reserved.resolve(),
            args.previous.resolve(),
            args.selection,
        )
    )
