"""Replay swing exits on the official reservations and reconcile the selected account."""
import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from core.local_state import file_lock, read_json, write_json
from skills.quant.adaptive_tranches import AdaptiveTape
from skills.quant.swing_exit import BAR_END_MINUTES, SwingExit
from skills.quant.swing_followthrough import rank_matured
from skills.trend import RESONANCE_MIN_SCORE
from skills.trend.resonance import weak_market_sessions
from workflows.quant.backtests.mtf import window_series
from workflows.quant.inputs.swing_bars import attach_bars
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_replay import select
from workflows.quant.studies.v4_benchmark_chart import comparison
from workflows.quant.studies.v4_bid_curve import _curve, run_report
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


RULES = (
    SwingExit("stall", defend=True), SwingExit("higher_lows", support=True),
    SwingExit("resting", resting=True), SwingExit("resting_defend", resting=True, defend=True),
    SwingExit("runner", (.08, .14), resting=True, support=True),
    SwingExit("range", (.03, .06), resting=True, defend=True),
    SwingExit("swing_support", resting=True, defend=True, support=True),
    SwingExit("confirmed_add", defend=True, support=True, early_add=True),
    SwingExit("confirmed_add_eighth", defend=True, support=True, early_add=True, name_cap=.125),
    SwingExit("confirmed_add_fifteen", defend=True, support=True, early_add=True, name_cap=.15),
    SwingExit("hourly_exit", intraday=True, support=True),
    SwingExit("hourly_add", intraday=True, support=True, early_add=True),
    SwingExit("hourly_eighth", intraday=True, support=True, early_add=True, name_cap=.125),
    SwingExit("hourly_range", (.03, .06), intraday=True, support=True, early_add=True),
    SwingExit("confirmed_family", defend=True, support=True, early_add=True, followthrough=True),
    SwingExit("confirmed_family_eighth", defend=True, support=True, early_add=True, name_cap=.125, followthrough=True),
    SwingExit("confirmed_family_fifteen", defend=True, support=True, early_add=True, name_cap=.15, followthrough=True),
    SwingExit("support_eighth", support=True, name_cap=.125),
    SwingExit("support_fifteen", support=True, name_cap=.15),
    SwingExit("ride_support", support=True, ride=True),
    SwingExit("ride_eighth", support=True, ride=True, name_cap=.125),
    SwingExit("ride_fifteen", support=True, ride=True, name_cap=.15),
    SwingExit("failed_probe", support=True, cut_failed_probe=True),
    SwingExit("failed_probe_runner", support=True, ride=True, cut_failed_probe=True, name_cap=.125),
)
GROUPS = {"combined": (".SH", ".SZ"), "shanghai": ".SH", "shenzhen": ".SZ"}


def excursions(report, series, clock):
    book = {s.code: s for s in series}
    nav = {p["date"]: p["equity"] for p in report["equity"]}
    days = clock.normalize()
    rows = []
    for t in report["trades"] + report["open_positions"]:
        stock = book[t["ts_code"]]
        index = stock.times.normalize()
        entry = pd.Timestamp(t["entry_time"]).normalize()
        first = days.get_loc(entry)
        window = days[first:first + 5]
        if len(window) != 5 or not window.isin(index).all():
            continue
        base = t["entry_price"] * stock.data["scale"][index.get_loc(entry)]
        for threshold in (.05, .10):
            for day in window:
                i = index.get_loc(day)
                scale = stock.data["scale"][i]
                hits = np.flatnonzero(stock.data["swing_high"][i] * scale >= base * (1 + threshold))
                if not len(hits):
                    continue
                when = day + pd.Timedelta(minutes=BAR_END_MINUTES[hits[0]])
                units = available = 0.
                buys = 0
                for f in t["fills"]:
                    stamp = pd.Timestamp(f["time"])
                    if stamp >= when:
                        break
                    amount = f["quantity"] / stock.data["scale"][index.get_loc(stamp.normalize())]
                    if f["side"] == "buy":
                        buys += 1
                        units += amount
                        if stamp.normalize() < day:
                            available += amount
                    else:
                        units -= amount
                        available -= amount
                prior = days[days.get_loc(day) - 1]
                rows.append(dict(code=stock.code, entry=str(entry.date()), threshold=threshold, first_touch=str(when),
                                 held=bool(units > 1e-7), sellable=bool(available > 1e-7), buy_legs=buys,
                                 weight_at_threshold_pct=100 * max(0, units) * base * (1 + threshold) / nav[str(prior.date())]))
                break
    return rows


def prepare(panel, ref, *, hourly_rotation=False, flat_probe=False, entry_min_score=RESONANCE_MIN_SCORE,
            weak_index_probe=False, max_entry_risk_pct=4.0, inspect_portfolio=None):
    receipt = read_json(ref / "inputs.json", strict=True)
    if any(digest(ref / k) != v for k, v in receipt["files"].items()):
        raise ValueError("Historical classifications differ from the frozen research inputs")
    stocks, ctx, _ = load_native_study(panel, max_entry_risk_pct=max_entry_risk_pct)
    stocks, ctx, eligible, _ = select(panel, ref, stocks, ctx, read_json(panel / "manifest.json", strict=True),
                                      leadership=True, hourly_rotation=hourly_rotation, flat_probe=flat_probe,
                                      entry_min_score=entry_min_score, weak_index_probe=weak_index_probe,
                                      max_entry_risk_pct=max_entry_risk_pct, inspect_portfolio=inspect_portfolio)
    return attach_bars(panel, stocks), ctx, eligible


def evaluate(series, ctx, plan, rule, *, holding_caps=None, share_budget=False):
    account = SimpleNamespace(ctx=ctx, tape=AdaptiveTape(series, ctx.clock))
    if rule:
        plan = replace(plan, add_at_r=(.25, .75) if rule.early_add else plan.add_at_r,
                       base=replace(plan.base, position_weight=rule.name_cap))
    return run_report(account, series, _curve("original"), plan=plan, review_swing=rule,
                      holding_caps=holding_caps, share_budget=share_budget)


def check_buys(report, eligible):
    for position in report["trades"] + report["open_positions"]:
        for fill in position["fills"]:
            if fill["side"] == "buy" and position["ts_code"] not in eligible[pd.Timestamp(fill["time"]).normalize()]:
                raise ValueError("Buy outside point-in-time universe")


def select_for_portfolio(trials):
    max_drawdown = trials["control"]["combined"]["drawdown"] + 1
    qualified = []
    for rule in RULES:
        account = trials[rule.name]["combined"]
        if account["drawdown"] <= max_drawdown and account["closed"] >= 12:
            qualified.append(rule)
    if not qualified:
        raise ValueError("No exit trial passed the combined portfolio risk and coverage checks")
    return max(qualified, key=lambda rule: trials[rule.name]["combined"]["net"])


def run(panel, control, output, data):
    stocks, ctx, eligible = data
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    old = read_json(control / "combined_full.json", strict=True)
    write_json(output / "first_touches.json", excursions(old, stocks, ctx.clock))
    early_clock = ctx.clock[ctx.clock.normalize() <= "2026-06-30"]
    early = window_series(stocks, str(early_clock[0].date()), str(early_clock[-1].date()))
    early_ctx = replace(ctx, clock=early_clock)
    follow = rank_matured(stocks, ctx, plan, _curve("original"))
    early_follow = window_series(follow, str(early_clock[0].date()), str(early_clock[-1].date()))
    trials = {}
    for rule in (None, *RULES):
        name = rule.name if rule else "control"
        points = {}
        for group, suffix in GROUPS.items():
            source = early_follow if rule and rule.followthrough else early
            s = [v for v in source if v.code.endswith(suffix)]
            m = evaluate(s, early_ctx, plan, rule)["metrics"]
            points[group] = dict(net=m["total_return_pct"], drawdown=m["max_drawdown_pct"], closed=m["closed_trades"])
        trials[name] = points
        print(name, {k: round(v["net"], 2) for k,v in points.items()}, flush=True)
    chosen = select_for_portfolio(trials)
    write_json(output / "selection.json", dict(through=str(early_clock[-1].date()), selection_account="combined", selected=asdict(chosen),
                                               development=trials))
    paths, scores = [], {}
    for period, start in (("full", str(ctx.clock[0].date())), ("july", "2026-07-01")):
        clock = ctx.clock[ctx.clock.normalize() >= start]
        for group, suffix in GROUPS.items():
            for rule in (None, chosen):
                source = follow if rule and rule.followthrough else stocks
                sliced = source if period == "full" else window_series(source, start, str(clock[-1].date()))
                local = [s for s in sliced if s.code.endswith(suffix)]
                key = f"{group}_{period}"
                report = evaluate(local, replace(ctx, clock=clock), plan, rule)
                if rule is None:
                    if json.loads(json.dumps(report, default=str)) != read_json(control / (key + ".json"), strict=True):
                        raise ValueError(f"Control account differs from the official ledger: {key}")
                    continue
                check_buys(report, eligible)
                curve = comparison(report, market).iloc[-1]
                m = report["metrics"]
                scores[key] = dict(net=curve.strategy, excess=curve.strategy-curve.hs300,
                                   drawdown=m["max_drawdown_pct"], closed=m["closed_trades"],
                                   passed=bool(curve.strategy >= 8 and curve.strategy-curve.hs300 >= 5))
                path = output / (key + ".json")
                write_json(path, report)
                paths.append(path)
    audit(panel, paths)
    write_json(output / "results.json", dict(candidate_version="v1.3-rc1", acceptance_account="combined_full",
                                              release_ready=scores["combined_full"]["passed"],
                                              selected=asdict(chosen), accounts=scores))


def compare_full(panel, output, data):
    stocks, ctx, eligible = data
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    follow = rank_matured(stocks, ctx, plan, _curve("original"))
    selection = read_json(output / "selection.json", strict=True)
    if not selection:
        raise ValueError("Freeze development selection before inspecting full-period alternatives")
    rows, paths = [], []
    for rule in RULES:
        source = follow if rule.followthrough else stocks
        for group, suffix in GROUPS.items():
            report = evaluate([s for s in source if s.code.endswith(suffix)], ctx, plan, rule)
            check_buys(report, eligible)
            m = report["metrics"]
            last = comparison(report, market).iloc[-1]
            passed = bool(last.strategy >= 8 and last.strategy - last.hs300 >= 5)
            rows.append(dict(rule=rule.name, group=group, net=last.strategy, excess=last.strategy-last.hs300,
                             drawdown=m["max_drawdown_pct"], closed=m["closed_trades"], passed=passed))
            if passed:
                path = output / "exploratory" / f"{rule.name}_{group}.json"
                write_json(path, report)
                paths.append(path)
    if paths:
        audit(panel, paths)
    write_json(output / "full_comparison.json", dict(selection=selection["selected"], accounts=rows))


def guarded_context(reference, control, ctx):
    days = ctx.clock.normalize()
    index = pd.read_pickle(reference / "indices.pkl")
    index = index[index.bar_end.dt.hour.eq(15)].pivot(index="bar_end", columns="ts_code", values="close")
    index.index = index.index.normalize()
    index = index.reindex(days)[["000001.SH", "399001.SZ"]].astype(float)
    breadth = read_json(control / "summary.json", strict=True)["daily"]
    advance = pd.Series({pd.Timestamp(r["date"]): r["day"]["advance"] for r in breadth}).reindex(days)
    if index.isna().any().any() or advance.iloc[1:].isna().any():
        raise ValueError("Broad-market protection requires complete index and breadth history")
    paused = weak_market_sessions(index, advance)
    policies = {d: replace(p, risk_multiplier=0., allow_add=False) if paused.at[d] else p for d,p in ctx.policies.items()}
    return replace(ctx, policies=policies), paused


def market_guard(reference, control, output, panel, data):
    stocks, ctx, eligible = data
    selected = read_json(output / "selection.json", strict=True)["selected"]
    rule = SwingExit(**selected)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    days = ctx.clock.normalize()
    guarded, paused = guarded_context(reference, control, ctx)
    source = rank_matured(stocks, ctx, plan, _curve("original")) if rule.followthrough else stocks
    paths, scores = [], {}
    guard_dir = output / "market_guard"
    for period, start in (("full", str(days[0].date())), ("july", "2026-07-01")):
        clock = ctx.clock[days >= start]
        sliced = source if period == "full" else window_series(source, start, str(days[-1].date()))
        for group, suffix in GROUPS.items():
            report = evaluate([s for s in sliced if s.code.endswith(suffix)], replace(guarded, clock=clock), plan, rule)
            check_buys(report, eligible)
            curve = comparison(report, market)
            last = curve.iloc[-1]
            scores[f"{group}_{period}"] = dict(net=last.strategy, excess=last.strategy-last.hs300,
                first_half=curve.loc[:"2026-06-30"].strategy.iloc[-1] if period == "full" else None,
                drawdown=report["metrics"]["max_drawdown_pct"], passed=bool(last.strategy >= 8 and last.strategy-last.hs300 >= 5))
            path = guard_dir / f"{group}_{period}.json"
            write_json(path, report)
            paths.append(path)
    audit(panel, paths)
    extra = sum(1 for d, p in ctx.policies.items() if paused.at[d] and p.risk_multiplier > 0)
    write_json(guard_dir / "results.json", dict(selected=selected, accounts=scores, acceptance_account="combined_full",
                                               release_ready=scores["combined_full"]["passed"],
                                               pause_days=int(paused.sum()), additional_pauses=extra))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "reference", "control", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--compare-full", action="store_true", help="Report exploratory alternatives after freezing selection")
    parser.add_argument("--market-guard", action="store_true", help="Replay the selected exit with a broad-market entry pause")
    args = parser.parse_args()
    with file_lock(args.output / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Swing-exit research already running")
        data = prepare(args.panel, args.reference)
        run(args.panel, args.control, args.output, data)
        if args.compare_full:
            compare_full(args.panel, args.output, data)
        if args.market_guard:
            market_guard(args.reference, args.control, args.output, args.panel, data)
