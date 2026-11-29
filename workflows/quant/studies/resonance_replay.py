"""Replay the live hourly resonance screen on one dated Shanghai/Shenzhen universe."""
import argparse
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.paths import project_root
from skills.quant.adaptive_tranches import AdaptiveTape
from skills.quant.resonance_allocation import REVISION, allocation, sector_returns
from skills.trend import RESONANCE_MIN_SCORE
from skills.trend.resonance import sector_context
from tools.market.backtest_data import publish_run
from tools.market.universe import risk_name, strategy_member
from workflows.market.release_screen import rated_signal
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.provenance import digest, source_hashes
from workflows.quant.studies.v4_benchmark_chart import comparison
from workflows.quant.studies.v4_bid_curve import _curve, run_report
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_portfolio_audit import run as audit_reports
from workflows.quant.studies.volume_trend_30f import PLAN


def returns_panel(panel, spec, dates, *, leadership=False):
    parts = []
    for shard in spec["chunks"]:
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError(f"Changed quote shard: {path.name}")
        frames = pd.read_pickle(path)["frames"]
        def closes(frame, hour):
            frame = frame.loc[frame.bar_end.dt.hour.eq(hour) & frame.volume.gt(0)].copy()
            frame["day"] = frame.bar_end.dt.normalize()
            frame["adjusted"] = frame.close * frame.adj_factor
            return frame.pivot(index="day", columns="ts_code", values="adjusted").reindex(dates)
        last = closes(frames["60F"], 15)
        daily = closes(frames["1D"], 15)
        previous = daily.shift()
        prior_hour = closes(frames["60F"], 14)
        day_change = (100 * (last / previous - 1)).astype(float)
        hour_change = (100 * (last / prior_hour - 1)).astype(float)
        series = [day_change.stack().rename("day_pct"), hour_change.stack().rename("hour_pct")]
        if leadership:
            for period in (5, 20):
                series.append(daily.astype(float).pct_change(period, fill_method=None).stack().rename(f"r{period}"))
        parts.append(pd.concat(series, axis=1))
    return pd.concat(parts).sort_index()


def dated(frame, first, last, day):
    return frame.loc[frame[first].le(day) & (frame[last].isna() | frame[last].ge(day))]


def select(panel, ref, stocks, ctx, spec, *, leadership=False, compare_allocation=None, hourly_rotation=False,
           flat_probe=False, entry_min_score=RESONANCE_MIN_SCORE, inspect_screen=None, weak_index_probe=False,
           max_entry_risk_pct=4.0, inspect_portfolio=None, sentiment_context=False):
    dates = ctx.clock.normalize()
    market_returns = returns_panel(panel, spec, dates, leadership=leadership)
    names = pd.read_csv(ref / "names.csv.gz", dtype=str)
    names["risk"] = names.name.map(risk_name)
    sectors = pd.read_csv(ref / "sectors.csv.gz", dtype=str)
    indices = pd.read_pickle(ref / "indices.pkl")
    index_close = indices.loc[indices.bar_end.dt.hour.eq(15)].pivot(index="bar_end", columns="ts_code", values="close")
    index_close.index = index_close.index.normalize()
    expected = dates.insert(0, index_close.index[index_close.index < dates[0]][-1])
    index_moves = 100 * (index_close.reindex(expected).pct_change(fill_method=None))
    if index_moves.loc[dates].isna().any().any():
        raise ValueError("Missing board index close")
    events = defaultdict(list)
    for stock in stocks:
        for sig in stock.signals:
            events[stock.times[sig["i"]]].append((stock.code, sig))
    by_code = {m["ts_code"]: m for m in spec["members"] if strategy_member(m)}
    selected, eligibility, counts = defaultdict(list), {}, []
    policies = ctx.policies.copy()
    stock_index = {s.code: s for s in stocks}
    for stamp in ctx.clock:
        day, key = stamp.normalize(), stamp.strftime("%Y%m%d")
        active = dated(names, "start_date", "end_date", key)
        allowed = set(active.ts_code) - set(active.loc[active.risk, "ts_code"])
        eligible = allowed.intersection(by_code)
        eligibility[day] = eligible
        if day == dates[0]:
            if events[stamp]:
                raise ValueError("Unpriced first-day signals")
            continue
        sw = dated(sectors, "in_date", "out_date", key)
        ambiguous = sw.groupby("ts_code").l2_code.nunique().gt(1)
        sw = sw[~sw.ts_code.isin(ambiguous[ambiguous].index)]
        data = market_returns.loc[day]
        measured = data[["day_pct", "hour_pct"]].dropna()
        moves = dict(zip(measured.index, measured.itertuples(index=False, name=None), strict=True))
        industries = dict(zip(sw.ts_code, sw.l2_name))
        sector, audit = sector_context([by_code[c] for c in eligible], moves,
                                       industries, index_moves.loc[day].to_dict(), hourly_rotation=hourly_rotation)
        if audit["stress"]:
            policies[day] = replace(policies[day], risk_multiplier=0.0, allow_add=False)
        best = {}
        setups = defaultdict(list)
        stats = None
        for code, sig in events[stamp]:
            rated = rated_signal(sig, sector.get(code), minimum=entry_min_score,
                                 maximum_risk_pct=max_entry_risk_pct)
            if leadership and rated:
                setups[code].append(rated)
            if rated and (code not in best or (rated["score"], rated["leg"]) > (best[code]["score"], best[code]["leg"])):
                best[code] = rated
        if leadership and setups:
            pool = data.loc[data.index.isin(eligible)]
            stats = sector_returns(pool.r20, pool.r5, industries)
            groups = [(stock_index[c], group) for c, group in setups.items()]
            best = allocation(groups, stats, day in ctx.prior_entries, flat_probe=flat_probe,
                              weak_index_probe=weak_index_probe, sentiment_context=sentiment_context)
            if compare_allocation is not None:
                compare_allocation(day, groups, stats, best)
        if inspect_screen is not None:
            inspect_screen(day, events[stamp], eligible, moves, industries, sector, audit,
                           setups, stats, day in ctx.prior_entries, best)
        if inspect_portfolio is not None:
            snapshot_breadth = dict(audit, index_returns=index_moves.loc[day].to_dict(), cutoff=str(stamp),
                                    prior_session=str(dates[dates.get_loc(day) - 1].date()))
            names_as_of = dict(zip(active.ts_code, active.name))
            inspect_portfolio(stamp, stock_index, eligible, industries, snapshot_breadth, setups, best,
                              policies[day], dict(spec, names_as_of=names_as_of))
        for code, signal in best.items():
            selected[code].append(signal)
        counts.append(dict(date=str(day.date()), universe=len(eligible), measured=audit["observed_returns"],
                           stress=audit["stress"], stress_reason=audit["stress_reason"],
                           day=audit["day"], hour=audit["hour"], sectors=audit["sectors"],
                           divergent_boards={key: stats for key, stats in audit["boards"].items() if stats["divergence"]},
                           candidates=len(best)))
    return [replace(s, signals=selected[s.code]) for s in stocks if s.code in selected], replace(ctx, policies=policies), eligibility, counts


CONTROL_BID = "moderate_discount"


def calibrate(stocks, ctx, plan):
    cutoff = "2026-06-30"
    clock = ctx.clock[ctx.clock.normalize() <= cutoff]
    training = replace(ctx, clock=clock)
    early = window_series(stocks, str(clock[0].date()), cutoff)
    trials = {k: {} for k in (CONTROL_BID, "small_discount", "deep_discount")}
    for exchange in ("SH", "SZ"):
        series = [s for s in early if s.code.endswith("." + exchange)]
        account = SimpleNamespace(ctx=training, tape=AdaptiveTape(series, clock))
        for curve in trials:
            report = run_report(account, series, _curve(curve), plan=plan)
            m = report["metrics"]
            trials[curve][exchange] = {k: m[k] for k in ("total_return_pct", "max_drawdown_pct", "closed_trades")}
    control = trials[CONTROL_BID]
    selected = CONTROL_BID
    quality = lambda rows: min(r["total_return_pct"] - .5 * r["max_drawdown_pct"] for r in rows.values())
    for name, rows in trials.items():
        if all(row["closed_trades"] >= 12 and row["total_return_pct"] >= control[market]["total_return_pct"]
               and row["max_drawdown_pct"] <= control[market]["max_drawdown_pct"] + .5 for market, row in rows.items()):
            if quality(rows) > quality(trials[selected]):
                selected = name
    return dict(through=cutoff, selected=selected, trials=trials)


def run(panel, ref, output, *, leadership=False):
    reference = read_json(ref / "inputs.json", strict=True)
    if any(digest(ref / k) != v for k,v in reference["files"].items()):
        raise ValueError("Historical classifications or board indices changed")
    spec = read_json(panel / "manifest.json", strict=True)
    stock_bank, ctx, provenance = load_native_study(panel)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    stocks, ctx, eligibility, counts = select(panel, ref, stock_bank, ctx, spec, leadership=leadership)
    del stock_bank
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    bid = dict(selected="original", allocation=REVISION) if leadership else calibrate(stocks, ctx, plan)
    write_json(output / "calibration.json", bid)
    summaries, files = {}, []
    for group, suffix in (("combined", (".SH", ".SZ")), ("shanghai", ".SH"), ("shenzhen", ".SZ")):
        series = [s for s in stocks if s.code.endswith(suffix)]
        account = SimpleNamespace(ctx=ctx, tape=AdaptiveTape(series, ctx.clock))
        for period, start in (("full", None), ("july", "2026-07-01")):
            report = run_report(account, series, _curve(bid["selected"]), plan=plan, start=start)
            for campaign in report["trades"] + report["open_positions"]:
                for fill in campaign["fills"]:
                    if fill["side"] == "buy" and campaign["ts_code"] not in eligibility[pd.Timestamp(fill["time"]).normalize()]:
                        raise ValueError(f"Ineligible buy: {campaign['ts_code']} {fill['time']}")
            curve = comparison(report, market)
            exposure = pd.Series([p["exposure"] for p in report["equity"]], index=curve.index)
            daily_return = (1 + curve.hs300 / 100).pct_change(fill_method=None).fillna(0)
            curve["exposure_matched_hs300"] = ((1 + daily_return * exposure.shift(fill_value=0)).cumprod() - 1) * 100
            last = curve.iloc[-1]
            key = f"{group}_{period}"
            summaries[key] = dict(metrics=report["metrics"], benchmark_pct=last.hs300,
                                  exposure_matched_pct=last.exposure_matched_hs300,
                                  excess_pp=last.strategy-last.hs300, start=str(curve.index[0].date()),
                                  end=str(curve.index[-1].date()))
            path = output / f"{key}.json"
            write_json(path, report)
            curve.to_csv(output / f"{key}.csv")
            summaries[key]["curve_sha256"] = digest(output / f"{key}.csv")
            files.append(path)
    audit_reports(panel, files)
    provenance["code_sha256"] = source_hashes(project_root(), [
        "skills/quant/resonance_allocation.py",
        "skills/trend/resonance.py", "workflows/market/release_screen.py", "tools/market/universe.py",
        "workflows/quant/studies/resonance_replay.py", "workflows/quant/studies/v4_auction_reservation.py",
        "skills/quant/adaptive_tranches.py", "skills/quant/v4_bid_curve.py",
    ])
    write_json(output / "summary.json", dict(accounts=summaries, daily=counts, bid=bid, panel=provenance, reference=reference))
    print({k: round(v["excess_pp"],2) for k,v in summaries.items()})


def publish_verified(output):
    get_config()
    summary = read_json(output / "summary.json", strict=True)
    if summary["bid"] != {"selected": "original", "allocation": REVISION}:
        raise ValueError("Verified auction rule differs from the active release")
    ledger = read_json(output / "ledger_audit.json", strict=True)
    suite = str(uuid5(NAMESPACE_URL, "afr/resonance/" + digest(output / "summary.json")))
    for group, label in (("combined", "沪深合并"), ("shanghai", "仅沪市"), ("shenzhen", "仅深市")):
        key = group + "_full"
        path = output / f"{key}.json"
        if digest(path) != ledger[path.name]["report_sha256"]:
            raise ValueError("Report differs from the verified ledger")
        account = summary["accounts"][key]
        report = read_json(path, strict=True)
        if digest(output / f"{key}.csv") != account["curve_sha256"]:
            raise ValueError("Benchmark curve differs from the verified summary")
        curve = pd.read_csv(output / f"{key}.csv").set_index("date")
        if (abs(curve.hs300.iloc[-1] - account["benchmark_pct"]) > 1e-9
                or abs(report["metrics"]["total_return_pct"] - account["benchmark_pct"] - account["excess_pp"]) > 1e-9):
            raise ValueError("Benchmark or excess return differs from the verified summary")
        if list(curve.index) != [day["date"] for day in report["equity"]]:
            raise ValueError("Benchmark and account dates differ")
        for point in report["equity"]:
            point["benchmarks"] = {"000300.SH": 1 + curve.loc[point["date"], "hs300"] / 100}
        h1 = curve.loc[account["start"]:account["start"][:4] + "-06-30"]
        first_half = (dict(end=h1.index[-1], net_pct=h1.strategy.iloc[-1], benchmark_pct=h1.hs300.iloc[-1])
                      if len(h1) else None)
        publish_run(dict(report, run_id=str(uuid5(NAMESPACE_URL, suite + group)), suite_id=suite,
                         strategy_id="dual_volume_release", strategy_version="v1.2", timeframe="60F",
                         execution_version=REVISION, start=account["start"], end=account["end"],
                         universe_mode=group, diagnostics=dict(group_label=label, allocation_revision=REVISION,
                         first_half=first_half, benchmark_pct=account["benchmark_pct"],
                         excess_pp=account["excess_pp"], exposure_matched_pct=account["exposure_matched_pct"],
                         input_source="冻结沪深名单；历史交易日按当日名称排除ST，申万行业按生效日匹配。")))
    return suite


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--publish", action="store_true", help="Publish the audited full-period accounts")
    parser.add_argument("--leadership", action="store_true", help="Replay the v1.2 sector and gap allocation")
    args = parser.parse_args()
    with file_lock(args.output / "replay.lock") as acquired:
        if not acquired:
            raise RuntimeError("Portfolio replay is already running")
        run(args.panel, args.reference, args.output, leadership=args.leadership or args.publish)
        if args.publish:
            print(publish_verified(args.output))
