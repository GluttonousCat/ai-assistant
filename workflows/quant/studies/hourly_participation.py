"""Replay one hourly sector confirmation change against the frozen combined account."""
import argparse
from collections import Counter, defaultdict
from dataclasses import replace
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pandas as pd

from core.config import get_config
from core.local_state import read_json, write_json
from skills.quant.service import return_target
from skills.quant.swing_exit import SwingExit
from skills.quant.v4_bid_curve import declare_limits
from skills.trend import family_risk_limit
from skills.trend.resonance import EXECUTION, RELEASE
from tools.market.backtest_data import publish_run
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import check_buys, evaluate, guarded_context, prepare
from workflows.quant.studies.v4_benchmark_chart import comparison
from workflows.quant.studies.v4_bid_curve import _curve
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def signal_book(stocks, clock):
    """Separate executable portfolio returns from the gross path of each proposal."""
    sessions = {stamp: i for i, stamp in enumerate(clock)}
    rows = []
    for s in stocks:
        for sig in s.signals:
            i = sig["i"]
            stamp = s.times[i]
            if stamp not in sessions:
                continue
            proof = sig["evidence"]
            row = dict(code=s.code, family=sig["family"], leg=sig["leg"], date=stamp.date(), session=sessions[stamp],
                       sector=proof["resonance"]["sector"], five_day_pct=None)
            end = sessions[stamp] + 5
            if (end < len(clock) and i + 5 < len(s.times)
                    and s.times[i+1:i+6].equals(clock[end-4:end+1])):
                price = s.data["adjusted_open"][i+1]
                if price > 0:
                    row["five_day_pct"] = 100 * (s.data["adjusted_close"][i+5] / price - 1)
            rows.append(row)
    return pd.DataFrame(rows).set_index(["code", "family", "leg"], verify_integrity=True)


def path_stats(frame):
    r = frame.five_day_pct.dropna()
    if r.empty:
        return dict(signals=len(frame), measured=0)
    daily = r.groupby(frame.date).mean()
    independent = []
    for _, group in frame.dropna(subset=["five_day_pct"]).sort_values("session").groupby(level="code"):
        next_session = 0
        for event in group.itertuples():
            if event.session >= next_session:
                independent.append(event.five_day_pct)
                next_session = event.session + 5
    return dict(signals=len(frame), measured=len(r), stock_count=frame.index.get_level_values("code").nunique(),
                dates=len(daily), mean_pct=r.mean(), median_pct=r.median(), rising_pct=100*r.gt(0).mean(),
                equal_date_mean_pct=daily.mean(), nonoverlapping_count=len(independent),
                nonoverlapping_mean_pct=sum(independent) / len(independent))


def account(stocks, ctx, eligible, plan, rule, market, *, share_budget=False):
    report = evaluate(stocks, ctx, plan, rule, share_budget=share_budget)
    check_buys(report, eligible)
    last = comparison(report, market).iloc[-1]
    return report, dict(net=last.strategy, benchmark=last.hs300, excess=last.strategy-last.hs300,
                        drawdown=report["metrics"]["max_drawdown_pct"], closed=len(report["trades"]),
                        open=len(report["open_positions"]), probes=sum(r["probes"] for r in report["reservations"]),
                        signals=report["execution_audit"]["signals"])


def reserved_probes(report, stocks, ctx, plan):
    proposals = {}
    clock = ctx.clock
    for stock in declare_limits(stocks, ctx.policies, _curve("original")):
        for s in stock.signals:
            step = clock.get_loc(stock.times[s["i"]]) + 1
            proposals[step, stock.code] = stock, s
    rows = []
    for step, day in enumerate(report["reservations"]):
        for order in day["orders"]:
            if order["kind"] != "probe":
                continue
            stock, sig = proposals[step, order["code"]]
            data, i = stock.data, sig["i"] + 1
            limit = sig["evidence"].get("declared_auction_limit")
            risk = None
            if i >= len(stock.times) or stock.times[i] != clock[step]:
                reason = "次日无行情"
            else:
                price = data["open"][i] * (1 + plan.base.slippage)
                risk = 100 * (1 - sig["stop"] / (price * data["scale"][i]))
                ceiling = min(plan.base.max_entry_risk_pct, ctx.policies[clock[step-1].normalize()].max_entry_risk_pct)
                if ceiling > 4:
                    ceiling = min(ceiling, family_risk_limit(plan.base.max_entry_risk_pct, sig["family"]))
                if limit is not None and data["scale"][i-1] != data["scale"][i]:
                    reason = "除权撤单"
                elif limit is not None and price >= limit - 1e-8:
                    reason = "超出竞价上限或触及上限"
                elif not data["volume"][i] > 0 or not 0 < data["down_limit"][i] < data["up_limit"][i]:
                    reason = "行情或涨跌停数据不足"
                elif price >= data["up_limit"][i] - 1e-8 or data["open"][i] < data["down_limit"][i] - 1e-8:
                    reason = "涨跌停约束"
                elif risk <= 0:
                    reason = "开盘已失守支撑"
                elif risk > ceiling + 1e-10:
                    reason = "开盘至支撑距离超限"
                elif order["debit"] == 0:
                    reason = "资金、风险预算或最小交易数量"
                else:
                    reason = "成交"
            if (reason == "成交") != (order["debit"] > 0):
                raise ValueError("Probe attribution contradicts the cash ledger")
            rows.append(dict(date=day["date"], code=stock.code, name=stock.name, family=sig["family"],
                             signal=sig["leg"], budget=order["budget"], debit=order["debit"], limit=limit,
                             opening_risk_pct=risk, outcome=reason))
    return pd.DataFrame(rows)


def reservation_counts(report, stocks, ctx):
    """Attribute unreserved signals in the same priority order as the auction planner."""
    by_day = defaultdict(list)
    for stock in stocks:
        for s in stock.signals:
            by_day[ctx.clock.get_loc(stock.times[s["i"]]) + 1].append((stock.code, s))
    positions = report["trades"] + report["open_positions"]
    counts = Counter()
    for step, day in enumerate(report["reservations"]):
        if not step:
            continue
        held = {p["ts_code"] for p in positions if p["entry_time"][:10] < day["date"] <= p.get("exit_time", "9999")[:10]}
        used = {(p["ts_code"], p["family"], p["leg"]) for p in positions if p["entry_time"][:10] < day["date"]}
        remaining = report["config"]["base"]["max_positions"] - len(held)
        prior = report["equity"][step-1]
        policy = ctx.policies[ctx.clock[step-1].normalize()]
        room = min(prior["cash"], prior["equity"] * policy.exposure_cap - (prior["equity"] - prior["cash"]))
        room -= sum(o["budget"] for o in day["orders"] if o["kind"] == "add")
        booked = {o["code"]: o["budget"] for o in day["orders"] if o["kind"] == "probe"}
        for code, sig in sorted(by_day[step], key=lambda p: (-p[1]["score"], p[0])):
            if policy.risk_multiplier <= 0:
                counts["市场暂停"] += 1
            elif remaining <= 0:
                counts["预留席位已满"] += 1
            elif room <= 1e-8 and code not in booked:
                counts["可用仓位或现金已分配"] += 1
            elif code in held or (code, sig["family"], sig["leg"]) in used:
                counts["已有持仓或已交易同一信号"] += 1
            else:
                room -= booked.pop(code)
                held.add(code)
                remaining -= 1
                counts["预留首仓"] += 1
        if booked:
            raise ValueError("Reservation attribution left unmatched orders")
    counts["样本末日无次日"] = len(by_day[len(ctx.clock)])
    if sum(counts.values()) != report["execution_audit"]["signals"]:
        raise ValueError("Incomplete proposal attribution")
    return dict(counts)


def run(panel, reference, output, baseline, candidate):
    market = pd.read_pickle(panel / "context.pkl")["market"]
    root = reference / "v1_3_candidate" / "market_guard"
    rule = SwingExit(**read_json(root / "results.json", strict=True)["selected"])
    summaries, paths, books = {}, [], {}
    for name, (stocks, ctx, eligible) in (("baseline", baseline), ("hourly", candidate)):
        ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
        ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
        books[name] = signal_book(stocks, ctx.clock)
        for period, start in (("full", None), ("july", "2026-07-01")):
            clock = ctx.clock if start is None else ctx.clock[ctx.clock.normalize() >= start]
            local = stocks if start is None else window_series(stocks, start, str(clock[-1].date()))
            report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
            if name == "baseline":
                prior = read_json(root / f"combined_{period}.json", strict=True)
                if json.loads(json.dumps(report, default=str)) != prior:
                    raise ValueError(f"Frozen {period} control ledger differs")
            else:
                path = output / f"hourly_{period}.json"
                write_json(path, report)
                paths.append(path)
                if period == "full":
                    write_json(output / "reservation_counts.json", reservation_counts(report, stocks, ctx))
                    probes = reserved_probes(report, stocks, ctx, plan)
                    prices = books[name].five_day_pct.rename_axis(["code", "family", "signal"])
                    probes.join(prices, on=["code", "family", "signal"], validate="one_to_one").to_csv(
                        output / "reserved_probes.csv", index=False, encoding="utf-8-sig")
            summaries[f"{name}_{period}"] = metrics
    audit(panel, paths)
    old, new = books["baseline"], books["hourly"]
    added = new.loc[~new.index.isin(old.index)]
    removed = old.loc[~old.index.isin(new.index)]
    new.assign(new_signal=~new.index.isin(old.index)).to_csv(output / "signal_paths.csv", encoding="utf-8-sig")
    net = summaries["hourly_full"]
    write_json(output / "results.json", dict(inputs={"panel": digest(panel / "manifest.json"),
               "reference": digest(reference / "inputs.json"), "control": digest(root / "combined_full.json"),
               "breadth": digest(reference / "sector_gap" / "summary.json")},
               strategy_version="v1.3", execution_version="hourly-participation-1",
               accounts=summaries, baseline=path_stats(old), added=path_stats(added),
               displaced=path_stats(removed), periods={str(k): path_stats(f) for k,f in
               added.groupby(pd.to_datetime(added.date).dt.to_period("Q"))},
               passed=bool(net["net"] >= 8 and net["excess"] >= 5)))


def publish_verified(panel, reference, output, *, staged_runner=False):
    get_config()
    path = output / ("shared_runner_full.json" if staged_runner else "hourly_full.json")
    ledger = read_json(output / "ledger_audit.json", strict=True)[path.name]
    results = read_json(output / "results.json", strict=True)
    manifest = read_json(panel / "manifest.json", strict=True)
    diagnostics = {}
    release, execution = ("v1.4", "proportional-runner-1") if staged_runner else ("v1.3", "hourly-participation-1")
    if (release, execution) != (RELEASE, EXECUTION):
        raise ValueError("Archived accounts cannot publish into the active release")
    if staged_runner:
        if ledger["report_sha256"] != "3c6fe41fa077ce9ffede54dadaa09f3ef10d5cb6b6d4f150eabdbde7f8f67e4a":
            raise ValueError("This portfolio is not the approved interim release")
        from workflows.quant.studies.hourly_drawdown import run as audit_hourly
        audit_hourly(panel, output)
        hourly = read_json(output / "hourly_drawdown.json", strict=True)[path.name]["drawdown_pct"]
        if hourly > 3.5:
            raise ValueError("Hourly drawdown exceeds the interim risk limit")
        diagnostics.update(interim_release=True, hourly_drawdown_pct=hourly)
    elif results.get("strategy_version") != release or results.get("execution_version") != execution:
        raise ValueError("Portfolio version differs from the active release")
    if (digest(reference / "sector_gap" / "summary.json") != results["inputs"]["breadth"]
            or digest(path) != ledger["report_sha256"] or digest(panel / "manifest.json") != results["inputs"]["panel"]
            or digest(panel / "context.pkl") != manifest["context"]["sha256"]):
        raise ValueError("Portfolio or benchmark changed after reconciliation")
    report = read_json(path, strict=True)
    curve = comparison(report, pd.read_pickle(panel / "context.pkl")["market"])
    last = curve.iloc[-1]
    if (abs(last.strategy - ledger["verified_net_pct"]) > 1e-8
            or not return_target(last.strategy, last.hs300)["met"]):
        raise ValueError("Combined portfolio missed its release targets")
    for point, h in zip(report["equity"], curve.hs300, strict=True):
        point["benchmarks"] = {"000300.SH": 1 + h / 100}
    days = read_json(reference / "sector_gap" / "summary.json", strict=True)["daily"]
    recent = {d["date"]: d["day"]["advance"] for d in days[-10:]}
    if list(recent) != list(curve.index[-10:].strftime("%Y-%m-%d")):
        raise ValueError("Market protection observations must end on the audited account date")
    suite = str(uuid5(NAMESPACE_URL, execution + ledger["report_sha256"]))
    run_id = str(uuid5(NAMESPACE_URL, suite + "/combined"))
    publish_run(dict(report, run_id=run_id, suite_id=suite, timeframe="60F", strategy_id="dual_volume_release",
                     strategy_version=release, execution_version=execution, universe_mode="combined",
                     start=report["equity"][0]["date"], end=report["equity"][-1]["date"], guard_seed=recent,
                     diagnostics=dict(**diagnostics, group_label="沪深合并", allocation_revision=execution, benchmark_pct=last.hs300,
                     excess_pp=last.strategy-last.hs300, proposals=report["execution_audit"]["signals"],
                     reservations=sum(d["probes"] for d in report["reservations"]),
                     input_source="按当日有效行业及名称筛选。2026 年固定名单样本内回放。")))
    return run_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--publish-verified", action="store_true")
    args = parser.parse_args()
    if args.publish_verified:
        print(publish_verified(args.panel, args.reference, args.output))
    else:
        run(args.panel, args.reference, args.output, prepare(args.panel, args.reference),
            prepare(args.panel, args.reference, hourly_rotation=True))
