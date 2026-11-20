"""Paired L1 entry-gate research on a verified frozen 60F/30F replay."""

import argparse
from collections import Counter
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pandas as pd

from core.config import get_config
from core.logger import get_logger
from skills.quant.tranche_engine import simulate
from tools.market.backtest_data import input_dates
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.mainboard_60f import write_json
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.volume_trend_30f import PLAN, START, assemble

logger = get_logger(__name__)
ARMS = ("hourly_30f", "hourly_30f_market")
POLICIES = ("control", "known_only", "systemic_only", "systemic_or_score_le7")


def align_sentiment(scored, calendar, timing):
    from skills.quant.sentiment_cycle import previous_session_sentiment

    reference = pd.Series(calendar, index=calendar)
    if timing == "prior":
        days = previous_session_sentiment(scored, calendar).set_index("trade_date")
        expected = reference.shift()
    elif timing == "after-close":
        fields = ["sentiment_score", "sentiment_state", "risk_off"]
        days = (
            scored.set_index("trade_date")[fields]
            .reindex(calendar)
            .rename_axis("trade_date")
        )
        days["sentiment_date"] = calendar
        expected = reference
    else:
        raise ValueError("Unknown sentiment timing")
    mapped = pd.to_datetime(days.sentiment_date)
    if not mapped.equals(expected.reindex(days.index)):
        raise ValueError("L1 mapped to a stale or non-causal session")
    return days


def filter_new_entries(stocks, daily):
    by_policy = {key: [] for key in POLICIES}
    audit = Counter()
    for stock in stocks:
        plans = {key: [] for key in POLICIES}
        for signal in stock.signals:
            day = stock.times[signal["i"]].normalize()
            row = daily.loc[day]
            plans["control"].append(signal)
            if pd.isna(row.risk_off) or pd.isna(row.sentiment_score):
                audit["unknown"] += 1
                continue
            if pd.isna(row.sentiment_date) or pd.Timestamp(row.sentiment_date) > day:
                raise ValueError("L1 must be available before the next opening session")
            signal = {
                **signal,
                "evidence": dict(
                    signal["evidence"],
                    sentiment_date=pd.Timestamp(row.sentiment_date).date().isoformat(),
                    sentiment_score=float(row.sentiment_score),
                    risk_off=bool(row.risk_off),
                ),
            }
            plans["known_only"].append(signal)
            if row.risk_off:
                audit["blocked_systemic"] += 1
                continue
            plans["systemic_only"].append(signal)
            if row.sentiment_score <= 7:
                audit["additional_score_le7"] += 1
                continue
            plans["systemic_or_score_le7"].append(signal)
            audit["admitted"] += 1
        for policy in POLICIES:
            by_policy[policy].append(replace(stock, signals=plans[policy]))
    return by_policy, dict(audit)


def run(root, baseline, inputs, capture, calendar, timing, declared, candidates, clock):
    from skills.quant.sentiment_cycle import sentiment_cycle

    sources = [
        "skills/quant/sentiment_cycle.py",
        "workflows/quant/studies/sentiment_volume_30f.py",
        "storage/repositories/backtest.py",
        "storage/repositories/market_breadth.py",
        "tools/market/backtest_data.py",
    ]
    capture_hash = digest(capture)
    hashes = source_hashes(root, sources)
    version = hashlib.sha256(
        json.dumps(
            [
                hashes,
                capture_hash,
                digest(baseline / "declaration.json"),
                calendar.tolist(),
                timing,
            ],
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()[:12]
    folder = inputs.parent / "sentiment" / version
    freeze(
        folder / "declaration.json",
        dict(
            version=version,
            baseline=baseline.name,
            baseline_declaration=digest(baseline / "declaration.json"),
            breadth_file=capture.name,
            breadth_sha256=capture_hash,
            code_sha256=hashes,
            stock_quote_sha256=declared["input_sha256"],
            arms=ARMS,
            policies=POLICIES,
            calendar=[d.date().isoformat() for d in calendar],
            timing=timing,
            availability="Prior exchange close observable intraday"
            if timing == "prior"
            else "Final same-session data and turnover assumed available after close, before the following open; forbidden intraday.",
            policies_description="A uses the upstream systemic hard stop. B additionally withholds local probes at scores <=7.",
            unknown="Unknown sentiment excluded from all gated policies and separately compared to known-only.",
        ),
        source_root=root,
    )
    scored = sentiment_cycle(pd.read_pickle(capture))
    scored.to_csv(
        folder / "sentiment_inputs_scored.csv", index=False, date_format="%Y-%m-%d"
    )
    days = align_sentiment(scored, calendar, timing)
    days.to_csv(folder / "sentiment_days.csv", date_format="%Y-%m-%d")
    end = declared["end"]
    summary = {}
    for window, start, stop in [
        ("full", START, end),
        ("first_half", START, "2026-06-30"),
        ("later", "2026-07-01", end),
    ]:
        dest = folder / window
        dest.mkdir(exist_ok=True)
        timeline = clock[
            (clock >= start) & (clock < pd.Timestamp(stop) + pd.Timedelta(days=1))
        ]
        summary[window] = {}
        for arm in ARMS:
            batches, audit = filter_new_entries(
                window_series(candidates[arm], start, stop), days
            )
            outcomes = {}
            for name, series in batches.items():
                report = simulate(series, timeline, "swing_60f_v8", PLAN)
                if name == "control":
                    frozen = json.loads(
                        (baseline / window / f"{arm}.json").read_text(encoding="utf8")
                    )
                    if (
                        report["trades"] != frozen["trades"]
                        or report["equity"] != frozen["equity"]
                    ):
                        raise AssertionError(
                            "Trades or equity differ from the original ungated control"
                        )
                report.update(
                    research_only=True,
                    strategy_version=f"l1-volume-{version}",
                    stock_arm=arm,
                    sentiment_timing=timing,
                    sentiment_policy=name,
                    start=start,
                    end=stop,
                )
                write_json(dest / f"{arm}__{name}.json", report)
                outcomes[name] = {
                    **report["metrics"],
                    "plans": sum(len(s.signals) for s in series),
                }
            summary[window][arm] = dict(audit=audit, outcomes=outcomes)
    write_json(folder / "comparison.json", summary)
    logger.info("L1 volume replay %s", folder)


def main():
    from tools.market.backtest_data import market_breadth_inputs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "baseline", type=Path, help="Completed volume_trend_30f replay directory"
    )
    parser.add_argument(
        "--timing", choices=("prior", "after-close", "both"), default="prior"
    )
    args = parser.parse_args()
    root = Path(get_config().root_dir)
    baseline = args.baseline.resolve()
    inputs = baseline.parent.parent / "inputs.pkl"
    declared = json.loads((baseline / "declaration.json").read_text(encoding="utf8"))
    if (
        digest(inputs) != declared["input_sha256"]
        or source_hashes(root, declared["code_sha256"]) != declared["code_sha256"]
    ):
        raise ValueError("Frozen quotes or source no longer match the control replay")
    end = declared["end"]
    # Include December for exact prior-session alignment on the first January signal.
    start = "2025-12-01"
    calendar, _, _ = input_dates(start, end)
    source = digest(root / "storage/repositories/market_breadth.py")[:12]
    capture = inputs.parent / f"l1_breadth_{start}_{end}_{source}.pkl"
    if not capture.exists():
        raw = market_breadth_inputs(start, end)
        temp = capture.with_suffix(f".{uuid4().hex}.pending.pkl")
        try:
            pd.to_pickle(raw, temp)
            try:
                # Publish exactly once even when two research jobs start together.
                capture.hardlink_to(temp)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    payload = pd.read_pickle(inputs)
    candidates, excluded = assemble(payload)
    if excluded != json.loads((baseline / "excluded.json").read_text(encoding="utf8")):
        raise AssertionError("Stock exclusions differ from the frozen study")
    clock = pd.DatetimeIndex(payload["calendar"]) + pd.Timedelta(hours=15)
    for timing in ("prior", "after-close") if args.timing == "both" else (args.timing,):
        run(
            root,
            baseline,
            inputs,
            capture,
            pd.DatetimeIndex(calendar),
            timing,
            declared,
            candidates,
            clock,
        )


if __name__ == "__main__":
    main()
