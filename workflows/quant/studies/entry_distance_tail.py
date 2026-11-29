"""Extend an audited v1.5 cash account across sessions with no executable reservations."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path

import pandas as pd

from core.config import get_config
from core.local_state import read_json, write_json
from skills.quant.adaptive_policy import SessionPolicy
from skills.quant.adaptive_tranches import AdaptiveTape
from skills.quant.metrics import summarize
from skills.quant.models import BacktestConfig
from skills.quant.prepare import MarketSeries, _normalized
from skills.quant.tranches import TrancheConfig
from skills.quant.v4_bid_curve import DeclaredBidTape
from workflows.market.rebuild_history import EXECUTION, VERSION
from tools.market.backtest_data import benchmarks, quotes
from tools.market.trend_data import load_dashboard, tracking_calendar, visible_close_snapshot
from workflows.quant.studies.hourly_drawdown import run as audit_drawdown
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.v4_auction_reservation import planned
from workflows.quant.studies.v4_benchmark_chart import comparison
from workflows.quant.studies.v4_portfolio_audit import run as audit_ledger


def close_screen(folder, day, source_receipt=None):
    path = folder / (day + ".json.gz")
    if source_receipt and source_receipt.get("published_run_id"):
        source = {"published_run_id": source_receipt["published_run_id"]}
        snapshot = load_dashboard(source["published_run_id"])
    elif path.is_file():
        with gzip.open(path, "rt", encoding="utf8") as stream:
            snapshot = json.load(stream)
        source = {"screen_sha256": digest(path)}
    else:
        tomorrow = str((pd.Timestamp(day) + pd.Timedelta(days=1)).date())
        run = visible_close_snapshot(tomorrow, datetime.now(timezone.utc))
        if not run or run["as_of"][:10] != day or run["version"] != VERSION:
            raise ValueError(f"No published {VERSION} close for {day}")
        snapshot = load_dashboard(run["run_id"])
        source = {"published_run_id": run["run_id"]}
    meta = snapshot["metadata"]
    cutoff = day + " 15:00:00"
    rows = [row for row in snapshot["data"] if row.get("setup_watch")]
    if (snapshot["as_of"] != cutoff or meta["strategy_version"] != VERSION
            or meta["config"]["allocation_revision"] != EXECUTION or meta["market_breadth"]["cutoff"] != cutoff
            or meta["market_policy"]["observed_date"] != day or len(rows) != meta["opportunity_watch"]
            or meta["eligible"] != sum(bool(row["eligible"]) for row in rows)):
        raise ValueError(f"Inconsistent end-of-day evidence on {day}")
    allocated = [r for r in rows if r["evidence"].get("opportunity_lane")]
    if len({r["ts_code"] for r in allocated}) != len(allocated) or any(
            r["eligible"] and not r["evidence"].get("opportunity_lane") for r in rows):
        raise ValueError(f"Inconsistent allocation on {day}")
    if source_receipt is not None and source_receipt != dict(
            source, watch=len(rows), allocated=len(allocated), eligible=meta["eligible"]):
        raise ValueError(f"Session evidence changed on {day}")
    return meta, allocated, source


def proposal_tape(screens, dates):
    by_code = defaultdict(list)
    for day in dates:
        for row in screens[day][1]:
            by_code[row["ts_code"]].append((day, row))
    if not by_code:
        return []
    frames = quotes(sorted(by_code), dates[0], dates[-1], "1D")
    groups = {code: part for code, part in frames.groupby("ts_code")}
    stocks = []
    for code, rows in by_code.items():
        frame, data, issue = _normalized(groups.get(code, pd.DataFrame()))
        if issue:
            raise ValueError(f"Missing auction history for {code}: {issue}")
        times = pd.DatetimeIndex(frame.bar_end)
        signals = []
        for day, row in rows:
            i = times.get_loc(pd.Timestamp(day + " 15:00:00"))
            signals.append(dict(i=i, preferred=True, family=row["pattern"], leg=row["trend60"]["origin"],
                                evidence=row["evidence"]))
        stocks.append(MarketSeries(code, code, pd.NaT, times, data, signals))
    return stocks


def extend_cash(report, screens, dates, stocks):
    last = report["equity"][-1]
    cash = last["cash"]
    if (report["open_positions"] or last["positions"] or last["exposure"] or cash != last["equity"]
            or last["date"] != dates[0] or last["decision_policy"] != screens[dates[0]][0]["market_policy"]):
        raise ValueError("A cash-only extension requires an audited flat account and matching source policy")
    config = {**report["config"], "base": BacktestConfig(**report["config"]["base"])}
    plan = TrancheConfig(**config)
    clock = pd.DatetimeIndex(dates) + pd.Timedelta(hours=15)
    tape_audit = Counter()
    tape = DeclaredBidTape(AdaptiveTape(stocks, clock), plan.base.slippage)
    tape.orders(stocks, clock, tape_audit)
    # These terminal proposals were already recorded without a next bar in the original report.
    terminal = len(screens[dates[0]][1])
    audit = Counter(report["execution_audit"])
    if audit["no_next_bar"] < terminal or audit["signals"] < terminal:
        raise ValueError("The terminal signals do not agree with the original execution log")
    audit.subtract(dict(signals=terminal, no_next_bar=terminal))
    audit.update(tape_audit)
    report["execution_audit"] = dict(+audit)
    for prior, day in zip(dates[:-1], dates[1:], strict=True):
        meta, allocated, _ = screens[prior]
        policy = SessionPolicy(**meta["market_policy"])
        requests = [(r["ts_code"], dict(family=r["pattern"], leg=r["trend60"]["origin"],
                                        score=-r["opportunity_rank"])) for r in allocated]
        if meta["eligible"] or planned(requests, {}, set(), plan, policy, cash, cash, share_budget=True):
            raise ValueError(f"{prior} requires an actual auction replay on {day}")
        report["reservations"].append(dict(date=day, prior_cash=cash, prior_positions=0, orders=[],
                                           reserve=0., spent=0., probes=0))
        report["equity"].append(dict(date=day, equity=cash, cash=cash, positions=0, exposure=0.,
                                     decision_policy=screens[day][0]["market_policy"]))
    report["metrics"].update(summarize(report["equity"], report["trades"], plan.base.initial_cash, 0))


def extend_verified(report_path, screen_folder, end, *, panel=None):
    base = report_path.parent
    report = read_json(report_path, strict=True)
    before = read_json(base / "ledger_audit.json", strict=True)[report_path.name]
    first = report["equity"][-1]["date"]
    if (digest(report_path) != before["report_sha256"] or report["execution_version"] != EXECUTION
            or report["strategy_version"] != "v1.5" or end <= first):
        raise ValueError("Invalid v1.5 source ledger or extension date")
    return extend_verified_cash(report_path, report, before, screen_folder, end, panel=panel)


def extend_verified_cash(report_path, report, before, screen_folder, end, *, panel, source_sessions=None):
    base = report_path.parent
    first = report["equity"][-1]["date"]
    dates = tracking_calendar(first, end)
    if dates[:1] != [first] or dates[-1:] != [end] or end <= first:
        raise ValueError("Incomplete forward exchange calendar")
    if source_sessions is not None and set(source_sessions) != set(dates):
        raise ValueError("Archived screen receipts do not cover the extension")
    panel = panel or base.parent.parent / ("v4_universe_" + first)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    tail = pd.DataFrame(benchmarks(first, end))
    tail = tail[tail.ts_code.eq("000300.SH")].sort_values("trade_date")
    if list(tail.trade_date.astype(str)) != dates or (
            float(market.loc[market.trade_date.astype(str).eq(first), "close"].item()) != float(tail.iloc[0].close)):
        raise ValueError("CSI 300 closes are incomplete or not continuous with the frozen panel")
    market = pd.concat([market, tail.iloc[1:]], ignore_index=True)
    seed_dates = ([r["date"] for r in report["equity"][:-1]] + dates)[-10:]
    screens = {day: close_screen(screen_folder, day, (source_sessions or {}).get(day))
               for day in dict.fromkeys(seed_dates + dates)}
    extend_cash(report, screens, dates, proposal_tape(screens, dates))
    curve = comparison(report, market)
    for row, value in zip(report["equity"], curve.hs300, strict=True):
        row["benchmarks"] = {"000300.SH": 1 + value / 100}
    output = base / ("tail_to_" + end)
    target = output / report_path.name
    write_json(target, report)
    audit_ledger(panel, [target])
    audit_drawdown(panel, output)
    ledger = read_json(output / "ledger_audit.json", strict=True)[target.name]
    dd = read_json(output / "hourly_drawdown.json", strict=True)[target.name]["drawdown_pct"]
    if (ledger["fills"] != before["fills"] or ledger["ending_nav"] != before["ending_nav"]
            or ledger["entry_risk_by_family"] != before["entry_risk_by_family"]):
        raise ValueError("Unexpected change in audited fills, holdings or cash")
    write_json(output / "results.json", dict(
        base_report_sha256=before["report_sha256"], report_sha256=ledger["report_sha256"],
        verified_net_pct=ledger["verified_net_pct"], benchmark_pct=curve.hs300.iloc[-1],
        hourly_drawdown_pct=dd, guard_seed={k: screens[k][0]["market_breadth"]["day"]["advance"] for k in seed_dates},
        source_sessions={d: {**screens[d][2], "watch": screens[d][0]["opportunity_watch"],
                             "allocated": len(screens[d][1]), "eligible": screens[d][0]["eligible"]} for d in dates},
        csi300_closes=dict(zip(dates, tail.close.astype(float), strict=True)),
    ))
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("screens", type=Path)
    parser.add_argument("--end", required=True)
    parser.add_argument("--panel", type=Path)
    args = parser.parse_args()
    get_config()
    print(extend_verified(args.report, args.screens, args.end, panel=args.panel))
