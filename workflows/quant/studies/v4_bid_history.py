"""Rank prior-close auction reservations by past fill conditions; keep V4 risk limits."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import pandas as pd

from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from skills.quant.v4_bid_history import (
    BidFilter,
    bid_filters,
    estimate_orders,
    prioritize,
)
from skills.quant.v4_opportunity_mix import Mix
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.v4_breadth_policy import _stress
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_opportunity_mix import MixAccount
from workflows.quant.studies.v4_reserved_mix import SOURCES, fresh, replay
from workflows.quant.studies.v4_rule_replay import prefix_fills
from workflows.quant.studies.v4_universe_search import _digest, _prefix
from workflows.quant.studies.volume_trend_30f import PLAN


MIXES = (
    Mix(("gap", "leaders"), "trend_bids"),
    Mix(("sector", "leaders", "steps"), "trend_bids", "agreement"),
    Mix(("sector", "gap", "leaders", "steps"), "trend_bids", "agreement"),
    Mix(("sector", "gap", "peer", "leaders", "steps"), "trend_bids", "agreement"),
)


def run(panel, frozen=None):
    series, ctx, inputs = load_native_study(panel)
    manifest = read_json(panel / "manifest.json", strict=True)
    account = MixAccount(series, ctx, manifest["members"])
    files = (
        *SOURCES,
        "skills/quant/v4_bid_history.py",
        "workflows/quant/studies/v4_bid_history.py",
    )
    hashes = source_hashes(project_root(), files)
    orders = {}

    def select(spec):
        ix = spec["mix"]
        if ix not in orders:
            seeds = account.signals(MIXES[ix])
            orders[ix] = seeds, estimate_orders(seeds, ctx, PLAN.base.slippage)
        seeds, stats = orders[ix]
        return prioritize(seeds, stats, BidFilter(**spec["rule"]))

    if frozen:
        decl = read_json(frozen.parent / "declaration.json", strict=True)
        if (
            hashes != decl["code_sha256"]
            or manifest["extension"]["base_manifest_sha256"]
            != decl["inputs"]["manifest"]
        ):
            raise ValueError("Frozen bid history study changed")
        saved = read_json(frozen, strict=True)
        base = read_json(frozen.parent / "best_full.json", strict=True)
        r = replay(account, select(saved["best_full"]))
        end = base["equity"][-1]["date"]
        if (
            prefix_fills(r, end) != prefix_fills(base, end)
            or json.loads(json.dumps([d for d in r["equity"] if d["date"] <= end]))
            != base["equity"]
        ):
            raise ValueError(
                "Earlier NAV or fills changed when extending the bid history"
            )
        out = frozen.parent / ("frozen_to_" + manifest["end"])
        write_json(out / "all.json", r)
        write_json(
            out / "summary.json",
            dict(prefix_matches=True, source=digest(frozen), metrics=r["metrics"]),
        )
        return out
    rules = bid_filters()
    decl = dict(
        inputs=inputs,
        code_sha256=hashes,
        mixes=[asdict(m) for m in MIXES],
        rules=[asdict(r) for r in rules],
        definition="Last 60 fully observed stock auctions through the signal close; condition past four-session forward returns only when mature. Shrink fill probability and expected move before ranking the reserved orders.",
        split="June 30; highest prefix net return minus 0.35 drawdown, minimum 12 closed campaigns.",
    )
    out = panel / "bid_history" / _digest(decl)[:16]
    freeze(out / "declaration.json", decl, source_root=project_root())
    with file_lock(out / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Bid-history study is already running")
        trials = []
        for ix in range(len(MIXES)):
            for rule in rules:
                spec = dict(mix=ix, rule=asdict(rule))
                file = out / "trials" / (_digest(spec)[:16] + ".json")
                t = read_json(file, strict=True)
                if not t:
                    r = replay(account, select(spec))
                    t = dict(
                        spec=spec,
                        metrics=r["metrics"],
                        prefix=_prefix(r, "2026-06-30", PLAN.base.initial_cash),
                    )
                    write_json(file, t)
                trials.append(t)
        best = max(trials, key=lambda t: t["metrics"]["total_return_pct"])
        july = max(
            (t for t in trials if t["prefix"]["closed"] >= 12),
            key=lambda t: t["prefix"]["return_pct"]
            - 0.35 * t["prefix"]["drawdown_pct"],
        )
        signals = select(best["spec"])
        reports = dict(
            best_full=replay(account, signals),
            best_full_stress=replay(account, signals, _stress()),
            same_mix=replay(account, account.signals(MIXES[best["spec"]["mix"]])),
            july_frozen=fresh(
                account, select(july["spec"]), pd.Timestamp("2026-07-01")
            ),
        )
        for name, r in reports.items():
            write_json(out / (name + ".json"), r)
        write_json(
            out / "summary.json",
            dict(
                best_full=best["spec"],
                july=july["spec"],
                names_scored=len(series),
                trials=len(trials),
                metrics={k: v["metrics"] for k, v in reports.items()},
            ),
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--frozen", type=Path)
    a = parser.parse_args()
    print(run(a.panel, a.frozen))
