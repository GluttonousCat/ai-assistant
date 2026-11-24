"""Test style persistence against the published hourly strategy on the same cash account."""
import argparse
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from core.local_state import file_lock, read_json, write_json
from skills.quant.adaptive_tranches import AdaptiveTape
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_replay import select
from workflows.quant.studies.v4_bid_curve import _curve, run_report
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_native_search import load_native_study
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


PAIRS = {"technology_dividend": ("000993.SH", "000922.CSI"), "small_large": ("000852.SH", "000300.SH")}
ARMS = ("rank", "local_leaders", "confirmed_open")


def capture_history(path, end):
    from tools.market.sync_index import _client

    api = _client()
    pieces = []
    for pair in PAIRS.values():
        for code in pair:
            rows = api.index_daily(ts_code=code, start_date="20191101", end_date=end.replace("-", ""),
                                   fields="ts_code,trade_date,close")
            if rows is None or rows.empty or not rows.ts_code.eq(code).all():
                raise ValueError(f"Missing index history for {code}")
            pieces.append(rows)
    frame = pd.concat(pieces).sort_values(["trade_date", "ts_code"])
    prices, _, _ = style_series(frame.assign(trade_date=pd.to_datetime(frame.trade_date, format="%Y%m%d")))
    if prices.index[0] > pd.Timestamp("2020-01-01") or prices.index[-1] != pd.Timestamp(end):
        raise ValueError("Index history does not cover the study")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="") as file:
        frame.to_csv(file, index=False)


def style_series(history):
    prices = history.pivot(index="trade_date", columns="ts_code", values="close").sort_index()
    prices = prices[list(dict.fromkeys(code for pair in PAIRS.values() for code in pair))]
    if prices.empty or not np.isfinite(prices).all().all() or (prices <= 0).any().any():
        raise ValueError("Style indices require four positive closes on every session")
    log_prices = np.log(prices)
    spreads = pd.DataFrame({name: log_prices[a] - log_prices[b] for name, (a, b) in PAIRS.items()})
    fast, slow = spreads.diff(5), spreads.diff(20)
    direction = np.sign(slow).where((fast * slow).gt(0), 0.).where(slow.notna())
    return prices, spreads, direction


def historical_check(spreads):
    # Forecast labels are used only for this descriptive pre-2026 check.
    past = spreads.loc[:"2025-12-31"]
    fast, slow = past.diff(5), past.diff(20)
    next_move = (past.shift(-5) - past) * np.sign(fast) * 100
    rows = []
    for name in past:
        for state, mask in (("aligned", fast[name] * slow[name] > 0), ("opposed", fast[name] * slow[name] < 0)):
            x = next_move.loc[mask, name].loc["2020":].dropna()
            rows.append(dict(pair=name, state=state, observations=len(x), mean_log_spread_pp=x.mean(),
                             positive_fraction=x.gt(0).mean()))
    return rows


def stock_alignment(stocks, days, prices, spreads, direction):
    if not days.isin(prices.index).all():
        raise ValueError("Missing style observation on a portfolio session")
    close = pd.DataFrame({s.code: pd.Series(s.data["adjusted_close"], index=s.times.normalize()) for s in stocks})
    changes = np.log(close.reindex(days)).diff()
    excess = changes.sub(np.log(prices["000300.SH"]).diff().reindex(days), axis=0)
    components = []
    for name in spreads:
        corr = excess.rolling(40, min_periods=20).corr(spreads[name].diff().reindex(days)).shift()
        components.append(corr.clip(-1, 1).mul(direction.loc[days, name], axis=0))
    active = direction.loc[days].abs().sum(axis=1)
    return (components[0] + components[1]).div(active.where(active.gt(0)), axis=0)


def rotation_orders(groups, sectors, official, alignment):
    rows = []
    for stock, signals in groups:
        code = stock.code
        sig = official.get(code) or max(signals, key=lambda s: (s["score"], s["leg"]))
        e = sig["evidence"]
        name = e["resonance"]["sector"]
        if name not in sectors.index or code not in alignment or not np.isfinite(alignment[code]):
            continue
        sector = sectors.loc[name]
        rows.append(dict(code=code, signal=sig, exposure=alignment[code], r5=sector.r5, r20=sector.r20,
                         breadth=sector.b20, participation=e["resonance"]["breadth"], close=e["close_location"],
                         volume=e["effort_60f"], original=e.get("screen_score", sig["score"])))
    if not rows:
        return {arm: official for arm in ARMS}
    frame = pd.DataFrame(rows).set_index("code")
    frame["priority"] = (.40 * frame.exposure.rank(pct=True) + .20 * frame.r20.rank(pct=True)
                         + .15 * frame.r5.rank(pct=True) + .25 * frame.original.rank(pct=True))
    # Keep the current fallback when the indices disagree or the stock has no measured sensitivity.
    leader = (frame.exposure.gt(0) & frame.r5.gt(0) & frame.r20.gt(0) & frame.breadth.ge(.5)
              & frame.participation.ge(.65) & frame.close.ge(.7) & frame.volume.ge(1))
    result = {}
    for arm in ARMS:
        orders = dict(official)
        for code, row in frame.loc[leader].iterrows():
            if code not in official and arm == "rank":
                continue
            sig = row.signal
            proof = {**sig["evidence"], "screen_score": row.original, "style_alignment": row.exposure}
            if arm == "confirmed_open":
                # The matcher still verifies structural distance, session caps and tradability at the open.
                proof["opening_bid_mode"] = "uncapped"
            orders[code] = {**sig, "score": 1. + row.priority, "evidence": proof}
        result[arm] = orders
    return result


def regime_setups(groups, sectors, alignment, *, switching):
    orders = {}
    for stock, signals in groups:
        for sig in signals:
            e, i = sig["evidence"], sig["i"]
            sector = e["resonance"]["sector"]
            if i < 20 or sector not in sectors.index or e.get("half_pattern") not in ("quiet_hold", "follow_through"):
                continue
            stats = sectors.loc[sector]
            prices = stock.data["adjusted_close"]
            week = prices[i] / prices[i-5] - 1
            month = prices[i] / prices[i-20] - 1
            if switching:
                valid = (sig["family"] == "base_rebound" and month < 0 and e["resonance"]["breadth"] >= .65
                         and (e.get("spring") or e.get("native_pattern") == "gap_recovery"))
            else:
                valid = (sig["family"] == "trend_pullback" and alignment.get(stock.code, np.nan) > 0
                         and month > 0 and stats.r20 > 0 and stats.b20 >= .5 and week < stats.r5)
            if valid and (stock.code not in orders or sig["score"] > orders[stock.code]["score"]):
                orders[stock.code] = {**sig, "evidence": {**e, "screen_score": sig["score"],
                                      "opening_bid_mode": "market_bid", "style_regime": "switching" if switching else "trend"}}
    return orders


def defend(stocks, alignment):
    protected = []
    # Require two consecutive aligned market closes against this stock's observed style.
    adverse = alignment.lt(0)
    adverse &= adverse.shift(1, fill_value=False)
    for stock in stocks:
        against = adverse.loc[stock.times.normalize(), stock.code].to_numpy()
        close = stock.data["adjusted_close"]
        declining = np.r_[False, close[1:] < close[:-1]]
        pause = against & declining
        signals = [s for s in stock.signals if not pause[s["i"]]]
        if signals:
            protected.append(replace(stock, signals=signals, data={
                **stock.data, "scale_in_ready": stock.data["scale_in_ready"] & ~pause,
            }))
    return protected


def diversify(stocks, direction):
    days = defaultdict(list)
    for stock in stocks:
        for sig in stock.signals:
            days[stock.times[sig["i"]].normalize()].append((stock.code, sig))
    by_code = defaultdict(list)
    for day, orders in days.items():
        if not direction.loc[day].abs().gt(0).any():
            for code, sig in orders:
                by_code[code].append(sig)
            continue
        counts = defaultdict(int)
        tiers = []
        for code, sig in sorted(orders, key=lambda pair: (-pair[1]["score"], pair[0])):
            sector = sig["evidence"]["resonance"]["sector"]
            tiers.append((counts[sector], -sig["score"], code, sig))
            counts[sector] += 1
        for rank, (_, _, code, sig) in enumerate(sorted(tiers, key=lambda item: item[:3])):
            by_code[code].append({**sig, "score": -rank})
    return [replace(s, signals=by_code[s.code]) for s in stocks]


def run(panel, reference, history, output, *, sectors_only=False, control=None):
    spec = read_json(panel / "manifest.json", strict=True)
    refs = read_json(reference / "inputs.json", strict=True)
    if any(digest(reference / name) != sha for name, sha in refs["files"].items()):
        raise ValueError("Frozen reference mismatch")
    stocks, ctx, provenance = load_native_study(panel)
    prices, spreads, direction = style_series(pd.read_csv(history, parse_dates=["trade_date"]))
    align = None if sectors_only else stock_alignment(stocks, ctx.clock.normalize(), prices, spreads, direction)
    archive = {arm: defaultdict(list) for arm in (*ARMS, "regime_setups")}
    fast = np.sign(spreads.diff(5)).replace(0, np.nan)
    flips = (fast * fast.shift()).lt(0).rolling(20, min_periods=20).sum()

    def compare(day, groups, sectors, official):
        choices = rotation_orders(groups, sectors, official, align.loc[day])
        switching = flips.loc[day].ge(2).all()
        if switching or direction.loc[day].abs().gt(0).any():
            choices["regime_setups"] = regime_setups(groups, sectors, align.loc[day], switching=switching)
        for arm, orders in choices.items():
            for code, sig in orders.items():
                archive[arm][code].append(sig)

    base, ctx, eligible, _ = select(panel, reference, stocks, ctx, spec, leadership=True,
                                    compare_allocation=None if sectors_only else compare)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    inputs = {"control": base}
    if not sectors_only:
        for arm in archive:
            inputs[arm] = [replace(s, signals=archive[arm][s.code]) for s in stocks if s.code in archive[arm]]
        inputs["defend"] = defend(base, align)
    inputs["sector_spread"] = diversify(base, direction)
    inputs["sector_spread_15"] = inputs["sector_spread"]
    summaries, files = [], []
    for arm, series in inputs.items():
        terms = replace(plan, base=replace(plan.base, max_positions=15)) if arm == "sector_spread_15" else plan
        for group, suffix in (("combined", (".SH", ".SZ")), ("shanghai", ".SH"), ("shenzhen", ".SZ")):
            chosen = [s for s in series if s.code.endswith(suffix)]
            account = SimpleNamespace(ctx=ctx, tape=AdaptiveTape(chosen, ctx.clock))
            for period, start in (("full", None), ("july", "2026-07-01")):
                report = run_report(account, chosen, _curve("original"), plan=terms, start=start)
                for position in report["trades"] + report["open_positions"]:
                    for fill in position["fills"]:
                        if fill["side"] == "buy" and position["ts_code"] not in eligible[pd.Timestamp(fill["time"]).normalize()]:
                            raise ValueError("Buy outside dated universe")
                path = output / f"{arm}_{group}_{period}.json"
                write_json(path, report)
                if arm == "control" and control and digest(path) != digest(control / f"{group}_{period}.json"):
                    raise ValueError("Control differs from the official ledger")
                files.append(path)
                eq = pd.DataFrame(report["equity"]).set_index("date")
                bench = prices.loc[eq.index[0]:eq.index[-1], "000300.SH"]
                if not pd.DatetimeIndex(eq.index).equals(bench.index):
                    raise ValueError("Benchmark calendar mismatch")
                idx = 100 * (bench.iloc[-1] / bench.iloc[0] - 1)
                metrics = report["metrics"]
                net = metrics["total_return_pct"]
                half = eq.loc[:"2026-06-30"].equity
                summaries.append(dict(arm=arm, group=group, period=period,
                                      first_half_pct=100*(half.iloc[-1]/plan.base.initial_cash-1) if len(half) else None,
                                      net_pct=net, benchmark_pct=idx, excess_pp=net-idx, target_met=net>=8 and net-idx>=5,
                                      drawdown_pct=metrics["max_drawdown_pct"], closed=metrics["closed_trades"]))
        print(arm, "completed", flush=True)
    audit(panel, files)
    write_json(output / "results.json", dict(style_history_sha256=digest(history), inputs=provenance,
               reference=refs, history=historical_check(spreads), accounts=summaries))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("panel", "reference", "history", "output"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--sectors-only", action="store_true", help="Compare industry diversification and capacity")
    parser.add_argument("--control", type=Path, help="Require identical fills and NAV to these official reports")
    parser.add_argument("--capture-history", action="store_true", help="Create the four-index CSV before replay")
    args = parser.parse_args()
    with file_lock(args.output / "study.lock") as acquired:
        if not acquired:
            raise RuntimeError("Rotation replay is already running")
        if args.capture_history:
            capture_history(args.history, read_json(args.panel / "manifest.json", strict=True)["end"])
        run(args.panel, args.reference, args.history, args.output, sectors_only=args.sectors_only, control=args.control)
