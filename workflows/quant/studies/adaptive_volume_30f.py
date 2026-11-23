"""Compare staged exposure policies on the frozen, daily-executed 60F/30F study."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path

import pandas as pd

from core.local_state import write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.adaptive_policy import fixed_policy, session_policies
from skills.quant.adaptive_tranches import simulate_adaptive
from skills.quant.tranche_engine import simulate
from workflows.quant.backtests.mtf import window_series
from workflows.quant.inputs.adaptive_volume import load_adaptive_inputs
from workflows.quant.studies.provenance import freeze, source_hashes
from workflows.quant.studies.sentiment_volume_30f import (
    align_sentiment,
    filter_new_entries,
)
from workflows.quant.studies.volume_trend_30f import PLAN

logger = get_logger(__name__)
SOURCES = (
    "skills/quant/adaptive_policy.py",
    "skills/quant/adaptive_tranches.py",
    "skills/quant/tranche_engine.py",
    "skills/quant/registry.py",
    "workflows/quant/backtests/mtf.py",
    "workflows/quant/inputs/adaptive_volume.py",
    "workflows/quant/studies/adaptive_volume_30f.py",
)


def regime_attribution(equity, initial, regimes):
    """Assign close-to-close P&L to the regime knowable at the preceding close."""
    previous_nav = initial
    previous_day = None
    groups = {}
    for row in equity:
        regime = regimes[previous_day].regime if previous_day is not None else "initial"
        group = groups.setdefault(regime, dict(days=0, pnl=0.0, exposure_sum=0.0))
        group["days"] += 1
        group["pnl"] += row["equity"] - previous_nav
        group["exposure_sum"] += row["exposure"]
        previous_day = pd.Timestamp(row["date"]).normalize()
        previous_nav = row["equity"]
    return {
        key: dict(
            days=g["days"],
            return_contribution_pp=100 * g["pnl"] / initial,
            average_exposure_pct=100 * g["exposure_sum"] / g["days"],
        )
        for key, g in groups.items()
    }


def frozen_control(stocks, clock, path):
    report = simulate(stocks, clock, "swing_60f_v8", PLAN)
    saved = json.loads(path.read_text(encoding="utf-8"))
    for key in ("equity", "trades", "open_positions", "metrics"):
        if report[key] != saved[key]:
            raise ValueError(f"Historical {key} does not reproduce: {path.name}")
    return report


def bridge_diagnostics(reference, bridge):
    def fills(report):
        return {
            (
                position["ts_code"],
                position["entry_time"],
                leg,
                f["side"],
                f["time"],
                f["reason"],
            ): f
            for position in report["trades"] + report["open_positions"]
            for leg, f in enumerate(position["fills"])
        }

    expected, actual = fills(reference), fills(bridge)
    old, new = (
        pd.DataFrame(r["equity"]).set_index("date").equity for r in (reference, bridge)
    )
    if not old.index.equals(new.index):
        raise ValueError("Bridge valuation dates differ")
    return dict(
        missing_fills=len(expected.keys() - actual.keys()),
        added_fills=len(actual.keys() - expected.keys()),
        changed_fills=sum(
            1
            for key in expected.keys() & actual.keys()
            if any(
                abs(expected[key][field] - actual[key][field]) > 1e-7
                for field in ("quantity", "price", "fee")
            )
        ),
        max_nav_difference=float((old - new).abs().max()),
    )


def setup_outcomes(trades):
    outcomes = {}
    for family in ("base_rebound", "trend_pullback"):
        subset = [trade for trade in trades if trade["family"] == family]
        outcomes[family] = dict(
            count=len(subset),
            net_pnl=sum(t["pnl"] for t in subset),
            gained_5pct=sum(1 for t in subset if t["return_pct"] >= 5),
        )
    return outcomes


def run(sentiment_run):
    data = load_adaptive_inputs(sentiment_run)
    root = project_root()
    versions = ("v3", "v4")
    aligned = {
        "prior": data.prior_sentiment,
        "after-close": align_sentiment(data.sentiment, data.calendar, "after-close"),
    }
    policies = {
        f"{version}_{timing}": session_policies(
            data.market, days, data.calendar, version, timing=timing
        )
        for timing, days in aligned.items()
        for version in versions
    }
    fixed = dict.fromkeys(data.calendar, fixed_policy())
    reduced = dict.fromkeys(
        data.calendar, replace(fixed_policy(), state="fixed_70pct", risk_multiplier=0.7)
    )
    start, end = data.provenance["start"], data.provenance["end"]
    stress = replace(
        PLAN,
        base=replace(
            PLAN.base,
            commission_rate=2 * PLAN.base.commission_rate,
            minimum_commission=2 * PLAN.base.minimum_commission,
            slippage=2 * PLAN.base.slippage,
        ),
    )
    declaration = dict(
        inputs=data.provenance,
        code_sha256=source_hashes(root, SOURCES),
        base_plan=asdict(PLAN),
        stress_plan=asdict(stress),
        primary=["v3_after-close", "v4_after-close"],
        windows={
            "full": [start, end],
            "first_half": [start, "2026-06-30"],
            "later": ["2026-07-01", end],
        },
        timing="After-close assumes finalized index and breadth before the next open. Prior uses the previous exchange session.",
        population="V3/V4 inherit V2's candidate gate using the prior index and L1. Broad-pool arms allow the daily policy to manage the ungated V1 candidates.",
        controls="Historical V1/V2 reproduce the previous trades and NAV. Fixed bridges isolate matching changes. Fixed 70% scales the single-name notional and risk budget only.",
        analysis_order="The first exploratory replay used the broad pool; inherited-gate and fixed 70% controls were added after inspecting it. Policy tiers were held fixed.",
        interpretation="Retrospective fixed-member sample. No parameter search. Positive net return and lower drawdown must generalize before deployment.",
    )
    study_id = hashlib.sha256(
        json.dumps(declaration, sort_keys=True).encode()
    ).hexdigest()[:12]
    folder = sentiment_run.parent.parent / "adaptive" / study_id
    freeze(folder / "declaration.json", declaration, source_root=root)
    ledger = {
        name: {d.date().isoformat(): asdict(lookup[d]) for d in data.clock.normalize()}
        for name, lookup in policies.items()
    }
    write_json(folder / "policies.json", ledger)
    summary = {}
    for window, (left, right) in declaration["windows"].items():
        clock = data.clock[(data.clock >= left) & (data.clock.normalize() <= right)]
        stocks = window_series(data.candidates["hourly_30f"], left, right)
        eligible = window_series(data.candidates["hourly_30f_market"], left, right)
        batches, _ = filter_new_entries(eligible, data.prior_sentiment)
        gated = batches["systemic_or_score_le7"]
        reports = {
            "v1": frozen_control(
                stocks, clock, sentiment_run / window / "hourly_30f__control.json"
            ),
            "v2": frozen_control(
                gated,
                clock,
                sentiment_run
                / window
                / "hourly_30f_market__systemic_or_score_le7.json",
            ),
            "fixed_v1_bridge": simulate_adaptive(stocks, clock, fixed, PLAN),
            "fixed_v2_bridge": simulate_adaptive(gated, clock, fixed, PLAN),
            "fixed_70pct_on_v2": simulate_adaptive(gated, clock, reduced, PLAN),
        }
        for name, daily in policies.items():
            reports[name] = simulate_adaptive(gated, clock, daily, PLAN)
            reports[f"{name}_broad_pool"] = simulate_adaptive(
                stocks, clock, daily, PLAN
            )
        if window == "full":
            for name in declaration["primary"]:
                reports[f"{name}_stress"] = simulate_adaptive(
                    gated, clock, policies[name], stress
                )
            reports["fixed_v2_bridge_stress"] = simulate_adaptive(
                gated, clock, fixed, stress
            )
        outcomes = {}
        for name, report in reports.items():
            trades = report["trades"]
            outcomes[name] = {
                **report["metrics"],
                "closed_campaigns_by_setup": setup_outcomes(trades),
                "worst_campaign_pct": min(
                    (t["return_pct"] for t in trades), default=None
                ),
                "exit_reasons": dict(Counter(t["reason"] for t in trades)),
                "market_regimes": regime_attribution(
                    report["equity"], PLAN.base.initial_cash, policies["v4_after-close"]
                ),
            }
            write_json(
                folder / window / f"{name}.json",
                dict(report, variant=name, research_only=True),
            )
        for name in ("v1", "v2"):
            bridge = f"fixed_{name}_bridge"
            outcomes[bridge]["matching"] = bridge_diagnostics(
                reports[name], reports[bridge]
            )
        summary[window] = outcomes
        logger.info("Adaptive replay completed %s %s", study_id, window)
    write_json(folder / "comparison.json", summary)
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sentiment_run", type=Path, help="Completed frozen prior-session L1 run"
    )
    args = parser.parse_args()
    print(run(args.sentiment_run.resolve()))


if __name__ == "__main__":
    main()
