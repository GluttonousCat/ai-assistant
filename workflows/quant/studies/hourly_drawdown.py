"""Mark audited daily accounts at the four A-share hourly closes."""
import argparse
from collections import deque
from math import isfinite
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.swing_exit import BAR_END_MINUTES
from workflows.quant.studies.provenance import digest


def mark_account(report, quotes, scale):
    fills = deque(sorted(
        ((pd.Timestamp(f["time"]), p["ts_code"], f) for p in report["trades"] + report["open_positions"]
         for f in p["fills"]), key=lambda row: row[0]))
    cash = peak = report["config"]["base"]["initial_cash"]
    units, marks = {}, {}
    drawdown = stale = observations = 0
    peak_at = "initial"
    worst = (None, None)
    for end in report["equity"]:
        day = pd.Timestamp(end["date"])
        for minute in BAR_END_MINUTES[1::2]:
            stamp = day + pd.Timedelta(minutes=minute)
            while fills and fills[0][0] <= stamp:
                at, code, f = fills.popleft()
                factor = scale[code, at.normalize()]
                direction = 1 if f["side"] == "buy" else -1
                units[code] = units.get(code, 0.) + direction * f["quantity"] / factor
                cash -= direction * f["notional"] + f["fee"]
                marks[code] = f["price"] * factor
                if abs(units[code]) < 1e-7:
                    del units[code]
            for code in units:
                price = quotes.get((code, stamp))
                observations += 1
                if price is None:
                    stale += 1
                else:
                    marks[code] = price
            nav = cash + sum(qty * marks[code] for code, qty in units.items())
            if nav > peak:
                peak, peak_at = nav, stamp.isoformat()
            loss = 100 * (1 - nav / peak)
            if loss > drawdown:
                drawdown, worst = loss, (peak_at, stamp.isoformat())
        if abs(nav - end["equity"]) > .01 or abs(cash - end["cash"]) > .01:
            raise ValueError(f"Hourly portfolio disagrees with closing ledger on {day.date()}")
    if fills:
        raise ValueError("Fills outside the portfolio calendar")
    return dict(drawdown_pct=drawdown, peak=worst[0], trough=worst[1],
                stale_position_marks=stale, position_marks=observations)


def run(panel, folder):
    receipts = read_json(folder / "ledger_audit.json", strict=True)
    reports = {}
    for name, receipt in receipts.items():
        if name.endswith("_full.json"):
            path = folder / name
            if digest(path) != receipt["report_sha256"]:
                raise ValueError(f"Changed ledger: {name}")
            reports[name] = read_json(path, strict=True)
    if not reports:
        raise ValueError("No audited full-period accounts")
    needed = {p["ts_code"] for r in reports.values() for p in r["trades"] + r["open_positions"]}
    quotes, scale = {}, {}
    for shard in read_json(panel / "manifest.json", strict=True)["chunks"]:
        codes = needed.intersection(shard["codes"])
        if not codes:
            continue
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError(f"Changed quote shard: {path.name}")
        frames = pd.read_pickle(path)["frames"]
        daily = frames["1D"].loc[lambda f: f.ts_code.isin(codes)].sort_values("bar_end")
        for code, group in daily.groupby("ts_code"):
            first = float(group.iloc[0].adj_factor)
            for row in group.itertuples():
                day = pd.Timestamp(row.bar_end).normalize()
                factor = float(row.adj_factor) / first
                scale[code, day] = factor
                quotes[code, day + pd.Timedelta(hours=15)] = float(row.close) * factor
        hour = frames["60F"]
        for row in hour.loc[hour.ts_code.isin(codes) & hour.bar_end.dt.hour.ne(15)].itertuples():
            factor = scale.get((row.ts_code, row.bar_end.normalize()))
            if factor and row.volume > 0 and isfinite(row.close) and row.close > 0:
                quotes[row.ts_code, row.bar_end] = float(row.close) * factor
    result = {name: mark_account(report, quotes, scale) for name, report in reports.items()}
    write_json(folder / "hourly_drawdown.json", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    run(args.panel, args.folder)
