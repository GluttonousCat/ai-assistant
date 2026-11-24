"""Attribute one signal-body exit and one trailing profit decision to actual campaigns."""
import argparse
from dataclasses import replace
import json
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.swing_exit import BAR_END_MINUTES, HourlyStructureExit, SwingExit
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def structure_bars(stock, frame):
    days = stock.times.normalize()
    ends = pd.DatetimeIndex((days.values[:, None] + np.array(BAR_END_MINUTES[1::2], dtype="timedelta64[m]")).ravel())
    bars = frame.set_index("bar_end").reindex(ends)
    scale = stock.data["scale"][:, None]
    adjusted = {k: bars[k].where(bars.volume.gt(0)).to_numpy(float).reshape(-1, 4) * scale
                for k in ("close", "open", "low")}
    floors = pd.Series(np.where(adjusted["close"] > adjusted["open"], adjusted["open"], np.nan).ravel(), index=ends)
    signals = []
    for s in stock.signals:
        trigger = pd.Timestamp(s["evidence"]["trigger"])
        if trigger > stock.times[s["i"]]:
            raise ValueError("Signal body occurs after its decision")
        signals.append({**s, "body_floor": floors.get(trigger, np.nan)})
    return replace(stock, signals=signals, data={**stock.data, "hour_low": adjusted["low"], "hour_close": adjusted["close"]})


def add_structure(panel, stocks):
    book = {s.code: s for s in stocks}
    output = {}
    for batch in read_json(panel / "manifest.json", strict=True)["chunks"]:
        codes = book.keys() & set(batch["codes"])
        if not codes:
            continue
        path = panel / batch["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError("Changed hourly quote shard")
        hour = pd.read_pickle(path)["frames"]["60F"]
        for code, f in hour[hour.ts_code.isin(codes)].groupby("ts_code"):
            output[code] = structure_bars(book[code], f)
    return [output[s.code] for s in stocks]


def trade_key(t):
    return t["ts_code"], t["family"], t["leg"], t["entry_time"]


def buy_fills(t):
    return [(f["time"], f["quantity"], f["price"], f["fee"]) for f in t.get("fills", []) if f["side"] == "buy"]


def outcomes(control, reports):
    rows = []
    for name, r in reports.items():
        matched = {trade_key(t): t for t in r["trades"] + r["open_positions"]}
        for old in control["trades"]:
            other = matched.get(trade_key(old), {})
            rows.append(dict(rule=name, code=old["ts_code"], name=old["name"], family=old["family"],
                             entry=old["entry_time"], old_exit=old["exit_time"], old_pnl=old["pnl"],
                             new_exit=other.get("exit_time"), new_pnl=other.get("pnl"),
                             reason=other.get("reason"), matched=bool(other),
                             same_buys=buy_fills(old) == buy_fills(other)))
    return pd.DataFrame(rows)


def run(panel, reference, output, data):
    stocks, ctx, eligible = data
    market = pd.read_pickle(panel / "context.pkl")["market"]
    root = reference / "v1_3_candidate" / "market_guard"
    selected = read_json(root / "results.json", strict=True)["selected"]
    control = read_json(root / "combined_full.json", strict=True)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    base, _ = account(stocks, ctx, eligible, plan, SwingExit(**selected), market)
    if json.loads(json.dumps(base, default=str)) != control:
        raise ValueError("Frozen account differs")
    stocks = add_structure(panel, stocks)
    reports, metrics, paths = {}, {}, []
    for name, cut, hold in (("cut", True, False), ("hold", False, True), ("both", True, True)):
        rule = HourlyStructureExit(**{**selected, "name": name}, cut_broken_body=cut, hold_rising_pair=hold)
        reports[name], metrics[name] = account(stocks, ctx, eligible, plan, rule, market)
        path = output / f"{name}.json"
        write_json(path, reports[name])
        paths.append(path)
    audit(panel, paths)
    outcomes(control, reports).to_csv(output / "campaigns.csv", index=False, encoding="utf-8-sig")
    write_json(output / "results.json", metrics)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output, prepare(args.panel, args.reference))
