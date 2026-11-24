"""Replay smaller profit tranches and a structural runner against identical v1.3 entries."""
import argparse
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.progressive_exit import ProgressiveExit
from skills.quant.swing_exit import SwingExit
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.hourly_drawdown import run as hourly_audit
from workflows.quant.studies.hourly_participation import account, publish_verified
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def sale_paths(report, stocks, dates):
    bank = {s.code: s for s in stocks}
    rows = []
    for pos in report["trades"] + report["open_positions"]:
        stock = bank[pos["ts_code"]]
        for fill in pos["fills"]:
            if fill["side"] != "sell":
                continue
            at = pd.Timestamp(fill["time"])
            if (at.hour, at.minute) != (9, 30):
                raise ValueError("Forward window expects a next-open exit")
            day = at.normalize()
            i = stock.times.normalize().get_loc(day)
            step = dates.get_loc(day)
            row = dict(code=stock.code, leg=pos["leg"], time=fill["time"], reason=fill["reason"],
                       quantity=fill["quantity"], price=fill["price"])
            rows.append(row)
            data = stock.data
            for horizon, peak, end in ((5, "peak_pct", "fifth_close_pct"), (20, "peak_20d_pct", "close_20d_pct")):
                row[peak] = row[end] = None
                window = slice(i, i + horizon)
                if i+horizon > len(stock.times) or not stock.times[window].normalize().equals(dates[step:step+horizon]):
                    continue
                closes = data["swing_close"][window, 1::2] * data["scale"][window, None]
                volume = data["swing_volume"][window]
                if (np.isfinite(closes).all() and (closes > 0).all()
                        and np.isfinite(volume).all() and (volume > 0).all()):
                    gains = 100 * (closes / (fill["price"] * data["scale"][i]) - 1)
                    row[peak], row[end] = float(gains.max()), float(gains[-1, -1])
    return pd.DataFrame(rows)


def matched_changes(control, trial):
    def key(p):
        return p["ts_code"], p["family"], p["leg"], p["entry_time"]

    original = {key(p): p for p in control["trades"]}
    rows = []
    for new in trial["trades"]:
        old = original.get(key(new))
        if old is None:
            continue
        old_cost, new_cost = (sum(f["notional"] + f["fee"] for f in p["fills"] if f["side"] == "buy")
                              for p in (old, new))
        rate_effect = old_cost * (new["return_pct"] - old["return_pct"]) / 100
        size_effect = (new_cost - old_cost) * new["return_pct"] / 100
        difference = new["pnl"] - old["pnl"]
        if abs(difference - rate_effect - size_effect) > .01:
            raise ValueError("Matched campaign attribution does not reconcile")
        rows.append(dict(code=new["ts_code"], leg=new["leg"], entry=new["entry_time"], name=new["name"],
                         original_pct=old["return_pct"], trial_pct=new["return_pct"], pnl_change=difference,
                         return_effect=rate_effect, size_effect=size_effect))
    return pd.DataFrame(rows)


def allocation_usage(report):
    limited = []
    for prior, row in zip(report["equity"][:-1], report["reservations"][1:], strict=True):
        nav, cash = prior["equity"], prior["cash"]
        cap = prior["decision_policy"]["exposure_cap"]
        available = min(cash, max(0, nav * cap - (nav - cash)))
        if row["reserve"] > available + 1e-6 or row["spent"] > row["reserve"] + 1e-6:
            raise ValueError("Reservations exceeded the prior-close budget")
        if row["reserve"] > 0 and abs(row["reserve"] - available) <= 1e-6:
            limited.append(row)
    return dict(days=len(limited), reserved=sum(r["reserve"] for r in limited),
                spent=sum(r["spent"] for r in limited),
                mixed_days=sum(r["probes"] > 0 and any(o["kind"] == "add" and o["budget"] > 0 for o in r["orders"])
                               for r in limited))


def run(panel, reference, output, stocks, ctx, eligible, *, compare_allocation=False):
    official = reference / "hourly_participation"
    inputs = read_json(official / "results.json", strict=True)["inputs"]
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != inputs[key]:
            raise ValueError(f"Frozen input changed: {key}")
    controls = reference / ("progressive_exit" if compare_allocation else "daily_wave_exit")
    if output.resolve() == controls.resolve():
        raise ValueError("Use a separate output directory for the replay")
    receipts = read_json(controls / "ledger_audit.json", strict=True)
    terms = read_json(official / "hourly_full.json", strict=True)["swing_exit"]
    original = SwingExit(**terms)
    smaller = ProgressiveExit(**{**terms, "name": "smaller_trims"})
    pivot = replace(smaller, name="pivot_runner", pivot_runner=True)
    rules = {"v1_3": (original, False), "smaller_trims": (smaller, False)}
    if compare_allocation:
        rules.update(shared_budget=(original, True), shared_runner=(smaller, True), shared_pivot=(pivot, True))
    else:
        rules["pivot_runner"] = (pivot, False)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    dates = ctx.clock
    periods = {"full": dates, **{str(q): dates[dates.to_period("Q") == q] for q in dates.to_period("Q").unique()}}
    results, paths = {}, []
    for period, days in periods.items():
        control = controls / f"v1_3_{period}.json"
        if digest(control) != receipts[control.name]["report_sha256"]:
            raise ValueError(f"Control receipt mismatch: {period}")
        old = read_json(control, strict=True)
        local = stocks if period == "full" else window_series(stocks, str(days[0].date()), str(days[-1].date()))
        results[period] = {}
        for label, (rule, shared) in rules.items():
            report, metrics = account(local, replace(ctx, clock=days), eligible, plan, rule, market, share_budget=shared)
            path = output / f"{label}_{period}.json"
            write_json(path, report)
            if label == "v1_3" and digest(path) != digest(control):
                raise ValueError(f"Replayed control differs: {period}")
            if compare_allocation and label == "smaller_trims" and digest(path) != receipts[path.name]["report_sha256"]:
                raise ValueError(f"Replayed runner control differs: {period}")
            if metrics["signals"] != old["execution_audit"]["signals"]:
                raise ValueError("Exit rule changed the signal universe")
            if compare_allocation:
                metrics["budget_exhausted"] = allocation_usage(report)
            results[period][label] = metrics
            paths.append(path)
            if period == "full" and not compare_allocation:
                sale_paths(report, stocks, dates.normalize()).to_csv(
                    output / f"{label}_after_sale.csv", index=False, encoding="utf-8-sig")
                if label != "v1_3":
                    matched_changes(old, report).to_csv(output / f"{label}_matched.csv", index=False, encoding="utf-8-sig")
    audit(panel, paths)
    hourly_audit(panel, output)
    hourly = read_json(output / "hourly_drawdown.json", strict=True)
    passed = {name: bool(m["net"] >= 12 and m["excess"] >= 5 and m["drawdown"] <= 3.5
                         and hourly[f"{name}_full.json"]["drawdown_pct"] <= 3.5)
              for name, m in results["full"].items()}
    write_json(output / "results.json", dict(inputs=inputs, accounts=results, hourly=hourly, passed=passed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--compare-allocation", action="store_true",
                        help="Cross the frozen trim schedules with proportional buying budgets.")
    parser.add_argument("--publish-approved", action="store_true", help="Publish the verified interim portfolio.")
    args = parser.parse_args()
    if args.publish_approved:
        print(publish_verified(args.panel, args.reference, args.output, staged_runner=True))
    else:
        run(args.panel, args.reference, args.output, *prepare(args.panel, args.reference, hourly_rotation=True),
            compare_allocation=args.compare_allocation)
