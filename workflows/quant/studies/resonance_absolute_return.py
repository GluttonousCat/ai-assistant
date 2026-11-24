"""Compare auction execution and signal priorities using first-half data only."""
import argparse
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.adaptive_tranches import AdaptiveTape
from skills.quant.online_priority import OnlineConfig, auxiliary_outcome
from skills.quant.v4_online_signal import _fit_prior_months
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.v4_bid_curve import _curve, run_report
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.volume_trend_30f import PLAN


def walk_forward(stocks, clock):
    rows, outcomes, known, originals = [], [], [], []
    clock_at = {d: i for i, d in enumerate(clock)}
    config = OnlineConfig(label_horizon=5)
    for owner, stock in enumerate(stocks):
        closes = stock.data["adjusted_close"]
        for sig in stock.signals:
            i = sig["i"]
            if i < 20:
                continue
            e = sig["evidence"]
            peer = e["resonance"]
            fields = dict(
                month=closes[i] / closes[i-20] - 1, week=closes[i] / closes[i-5] - 1,
                turnover=np.mean(stock.data["amount"][i-20:i]), risk=e["closing_risk_pct"],
                location=e["close_location"], volume=e["effort_60f"], sector=peer["breadth"],
                board=peer["board_advance"], index=peer["index_change_pct"],
            )
            rows.append(dict(day=stock.times[i], pullback=float(sig["family"] == "trend_pullback"), **fields))
            label, maturity = auxiliary_outcome(stock, sig, clock_at, config)
            outcomes.append(label)
            known.append(maturity)
            originals.append((owner, sig))
    frame = pd.DataFrame(rows)
    design = frame.drop(columns=["day", "pullback"]).groupby(frame.day).rank(pct=True) - .5
    design["pullback"] = frame.pullback
    design["volume_response"] = design.volume * design.location
    design["pullback_leadership"] = frame.pullback * design.month
    design["participation"] = frame.board
    prediction, models = _fit_prior_months(design, pd.DatetimeIndex(frame.day), np.array(outcomes),
                                            pd.DatetimeIndex(known), config)
    signals = [[] for _ in stocks]
    for (owner, sig), forecast in zip(originals, prediction, strict=True):
        if np.isfinite(forecast) and forecast > 0:
            signals[owner].append({**sig, "score": float(forecast),
                                   "evidence": {**sig["evidence"], "screen_score": sig["score"]}})
    return [replace(stock, signals=rows) for stock, rows in zip(stocks, signals, strict=True) if rows], models


def proposals(stocks, priority):
    result = []
    for stock in stocks:
        closes = stock.data["adjusted_close"]
        signals = []
        for sig in stock.signals:
            i = sig["i"]
            proof = sig["evidence"]
            score = sig["score"]
            if priority in ("confirmed", "gap_recovery", "first_retest"):
                pattern = proof.get("native_pattern")
                if pattern not in ("gap_recovery", "first_retest") or priority not in ("confirmed", pattern):
                    continue
            elif priority != "score":
                if i < 20 or not np.isfinite(closes[i - 20 : i + 1]).all():
                    continue
                month = closes[i] / closes[i - 20] - 1
                week = closes[i] / closes[i - 5] - 1
                if priority == "pullback":
                    if sig["family"] != "trend_pullback" or month <= 0:
                        continue
                    score = 100 * (month - week)
                elif priority == "recovery":
                    if sig["family"] != "base_rebound" or month >= 0:
                        continue
                    score = -100 * month
                elif priority == "demand":
                    score = proof["close_location"] * min(3., proof["effort_60f"])
                else:
                    raise ValueError(priority)
            signals.append({**sig, "score": score, "evidence": {**proof, "screen_score": sig["score"]}})
        if signals:
            result.append(replace(stock, signals=signals))
    return result


def develop(stocks, ctx, output, learned=False, confirmed=False):
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    cutoff = "2026-06-30"
    clock = ctx.clock[ctx.clock.normalize() <= cutoff]
    models = []
    if learned:
        stocks, models = walk_forward(window_series(stocks, str(clock[0].date()), cutoff), clock)
    ctx = replace(ctx, clock=clock)
    # Truncate after computing trailing features so future rows never enter training.
    trials = []
    arms = (("forecast", "original"), ("forecast", "risk_checked")) if learned else (
        ("score", "deep_discount"), ("score", "original"), ("score", "risk_checked"),
        ("pullback", "risk_checked"), ("recovery", "risk_checked"), ("demand", "risk_checked"))
    if confirmed:
        arms = [(name, "risk_checked") for name in ("confirmed", "gap_recovery", "first_retest")]
    for priority, execution in arms:
        series = window_series(stocks if learned else proposals(stocks, priority), str(clock[0].date()), cutoff)
        if execution == "risk_checked":
            for stock in series:
                for signal in stock.signals:
                    signal["evidence"] = {**signal["evidence"], "opening_bid_mode": "uncapped"}
        curve = _curve("original" if execution == "risk_checked" else execution)
        accounts = {}
        for exchange in ("SH", "SZ", "combined"):
            local = [s for s in series if exchange == "combined" or s.code.endswith("." + exchange)]
            account = SimpleNamespace(ctx=ctx, tape=AdaptiveTape(local, clock))
            report = run_report(account, local, curve, plan=plan)
            accounts[exchange] = report["metrics"]
        trials.append(dict(priority=priority, execution=execution, accounts=accounts))
        write_json(output, dict(development_end=cutoff, trials=trials, monthly_models=models))
        print(priority, execution, {k: round(m["total_return_pct"], 2) for k, m in accounts.items()}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("output", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--learned", action="store_true")
    group.add_argument("--confirmed", action="store_true")
    args = parser.parse_args()
    from workflows.quant.studies.provenance import digest
    from workflows.quant.studies.resonance_replay import select
    from workflows.quant.studies.v4_native_search import load_native_study

    reference = read_json(args.reference / "inputs.json", strict=True)
    if any(digest(args.reference / name) != sha for name, sha in reference["files"].items()):
        raise ValueError("Reference data differs from the frozen capture")
    bank, context, _ = load_native_study(args.panel)
    stocks, context, _, _ = select(args.panel, args.reference, bank, context,
                                   read_json(args.panel / "manifest.json", strict=True))
    develop(stocks, context, args.output, args.learned, args.confirmed)
