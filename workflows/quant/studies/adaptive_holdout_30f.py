"""Replicate the frozen 60F policies on the next 96 hash-ranked mainboard names."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, write_json
from skills.quant.adaptive_policy import fixed_policy, session_policies
from skills.quant.adaptive_tranches import simulate_adaptive
from skills.quant.tranche_engine import simulate
from workflows.quant.backtests.mtf import window_series
from workflows.quant.inputs.adaptive_volume import (
    load_adaptive_inputs,
    prepare_candidates,
)
from workflows.quant.studies.adaptive_volume_30f import SOURCES, bridge_diagnostics
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.sentiment_volume_30f import (
    align_sentiment,
    filter_new_entries,
)
from workflows.quant.studies.volume_trend_30f import PLAN, snapshot


def holdout_panel(panel, original, market, clock):
    members = panel["members"]
    codes = [s["ts_code"] for s in members]
    if (
        len(codes) != 288
        or len(set(codes)) != 288
        or len(original) != 192
        or codes[:192] != original
    ):
        raise ValueError("Hash-ranked panel does not extend the frozen 192 names")
    if not pd.DatetimeIndex(panel["calendar"]).equals(clock.normalize()):
        raise ValueError("Replication tape uses different exchange sessions")
    tail = members[192:]
    selected = set(codes[192:])
    return dict(
        members=tail,
        market=market,
        calendar=panel["calendar"],
        universe_size=panel["universe_size"],
        frames={
            k: f.loc[f.ts_code.isin(selected)].copy()
            for k, f in panel["frames"].items()
        },
    )


def run(sentiment_run, *, capture_only=False):
    root = Path(get_config().root_dir)
    data = load_adaptive_inputs(sentiment_run)
    control = json.loads(
        (data.baseline / "declaration.json").read_text(encoding="utf8")
    )
    start, end = control["start"], control["end"]
    folder = root / "output" / "quant" / f"adaptive_panel_{end}_n288"
    target = folder / "holdout_193_288"
    target.mkdir(parents=True, exist_ok=True)
    inputs = target / "inputs.pkl"
    with file_lock(folder / "capture.lock") as acquired:
        if not acquired:
            raise BlockingIOError("Another replication capture is active")
        panel = snapshot(folder, end, 288)
        if panel["universe_size"] != control["universe_size"]:
            raise ValueError("Hash panel and reference universe sizes differ")
        subset = holdout_panel(panel, control["codes"], data.market, data.clock)
        if not inputs.exists():
            pending = inputs.with_suffix(".pending")
            try:
                pd.to_pickle(subset, pending)
                pending.replace(inputs)
            finally:
                pending.unlink(missing_ok=True)
        capture = dict(
            panel_sha256=digest(folder / "inputs.pkl"),
            input_sha256=digest(inputs),
            codes=[s["ts_code"] for s in subset["members"]],
            reference=data.provenance,
            bars={k: len(f) for k, f in subset["frames"].items()},
            calendar=[d.date().isoformat() for d in data.clock],
        )
        freeze(target / "inputs.json", capture)
    del panel, subset
    frozen = pd.read_pickle(inputs)
    key = sha256(
        (
            capture["input_sha256"] + data.provenance["volume_declaration_sha256"]
        ).encode()
    )
    candidates = prepare_candidates(
        frozen, target, key.hexdigest()[:16], new_panel=True
    )
    if capture_only:
        return target

    observed = align_sentiment(data.sentiment, data.calendar, "after-close")
    policies = {
        v: session_policies(data.market, observed, data.calendar, v, "after-close")
        for v in ("v3", "v4")
    }
    fixed = dict.fromkeys(data.calendar, fixed_policy())
    declaration = dict(
        code_sha256=source_hashes(
            root, (*SOURCES, "workflows/quant/studies/adaptive_holdout_30f.py")
        ),
        inputs=digest(target / "inputs.json"),
        excluded=digest(target / "excluded.json"),
        plan=asdict(PLAN),
        windows={"full": [start, end], "later": ["2026-07-01", end]},
        selection="Same hash order, disjoint ranks 193-288. All versions use the original frozen index and L1.",
        policies="V2 gates entries on prior-session L1 and index; V3/V4 inherit V2 entries and manage the book after close. All execute next open.",
        limitations="Fixed present-day membership and same calendar as development. Cross-sectional replication only.",
    )
    key = sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()[:12]
    result = target / "replays" / key
    freeze(result / "declaration.json", declaration, source_root=root)
    summary = {}
    for name, (left, right) in declaration["windows"].items():
        clock = data.clock[(data.clock >= left) & (data.clock.normalize() <= right)]
        broad = window_series(candidates["hourly_30f"], left, right)
        market = window_series(candidates["hourly_30f_market"], left, right)
        groups, _ = filter_new_entries(market, data.prior_sentiment)
        gated = groups["systemic_or_score_le7"]
        reports = {
            "v1": simulate(broad, clock, "swing_60f_v8", PLAN),
            "v2": simulate(gated, clock, "swing_60f_v8", PLAN),
            "fixed_v2_bridge": simulate_adaptive(gated, clock, fixed, PLAN),
        }
        for version, policy in policies.items():
            reports[version] = simulate_adaptive(gated, clock, policy, PLAN)
        summary[name] = {
            variant: report["metrics"] for variant, report in reports.items()
        }
        summary[name]["bridge_check"] = bridge_diagnostics(
            reports["v2"], reports["fixed_v2_bridge"]
        )
        for variant, report in reports.items():
            write_json(
                result / name / f"{variant}.json",
                dict(report, research_only=True, variant=variant),
            )
    write_json(result / "comparison.json", summary)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sentiment_run", type=Path)
    parser.add_argument("--capture-only", action="store_true")
    options = parser.parse_args()
    print(run(options.sentiment_run, capture_only=options.capture_only))
