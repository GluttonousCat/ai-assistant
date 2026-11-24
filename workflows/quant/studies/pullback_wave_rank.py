"""Replay a single wave-relative ranking adjustment within v1.3 pullback slots."""
import argparse
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.swing_exit import SwingExit
from skills.quant.v4_native_patterns import HOURS, _grid, _slot_effort
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.entry_threshold import holdings
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


SPAN = 21
FACTORS = ["contraction", "support", "restart"]


def wave(bars):
    """Bars end at the trigger. Columns are adjusted O/H/L/C and same-slot volume ratio."""
    if len(bars) != 2 * SPAN + 1 or not np.isfinite(bars).all() or bars.min() <= 0:
        return None
    op, hi, lo, cl, vol = bars.T
    recent = cl[-SPAN-1:-1]
    peak = len(cl) - 2 - np.argmax(recent[::-1])
    if peak == len(cl) - 2 or cl[-2] >= cl[peak]:
        return None
    lows = lo[peak-SPAN:peak]
    floor = peak - 1 - np.argmin(lows[::-1])
    height = cl[peak] - lo[floor]
    if height <= 0:
        return None
    up = np.median(vol[floor+1:peak+1])
    down = np.median(vol[peak+1:-1])
    retained = np.clip((lo[peak+1:].min() - lo[floor]) / height, 0, 1)
    spread = max(hi[-1], cl[-2]) - min(lo[-1], cl[-2])
    net = max(0, cl[-1] - max(op[-1], cl[-2]))
    progress = net / spread if spread > 0 else 0
    restart = min(vol[-1] / (down + vol[-1]), progress)
    return dict(contraction=up / (up + down), support=retained, restart=restart,
                pullback_hours=len(cl)-2-peak)


def observations(panel, spec, stocks, days):
    by_code = {s.code: s for s in stocks}
    rows = []
    offsets = {minute: i for i, minute in enumerate(HOURS)}
    for shard in spec["chunks"]:
        codes = pd.Index([c for c in shard["codes"] if c in by_code])
        if codes.empty:
            continue
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError(f"Quote shard changed: {path.name}")
        scale = np.full((len(days), len(codes)), np.nan)
        for j, code in enumerate(codes):
            stock = by_code[code]
            ix = days.get_indexer(stock.times.normalize())
            if (ix < 0).any():
                raise ValueError("Stock outside trading calendar")
            scale[ix, j] = stock.data["scale"]
        raw = pd.read_pickle(path)["frames"]["60F"]
        hour = _grid(raw, codes, days, HOURS, scale)
        effort = _slot_effort(np.where(hour["volume"] > 0, hour["volume"], np.nan))
        for j, code in enumerate(codes):
            stock = by_code[code]
            bars = np.column_stack([hour[k][:, j] for k in ("open", "high", "low", "close")] + [effort[:, j]])
            for sig in stock.signals:
                if sig["family"] != "trend_pullback":
                    continue
                stamp = pd.Timestamp(sig["leg"])
                day = stock.times[sig["i"]].normalize()
                if stamp.normalize() != day:
                    raise ValueError("Trigger and proposal session differ")
                end = days.get_loc(day) * 4 + offsets[60 * stamp.hour + stamp.minute]
                values = wave(bars[max(0, end-2*SPAN):end+1])
                rows.append(dict(code=code, date=str(day.date()), leg=sig["leg"], priority=sig["score"],
                                 **(values or {})))
    return pd.DataFrame(rows)


def rank_day(group):
    valid = group.dropna(subset=FACTORS).copy()
    if valid.empty:
        return valid
    valid["wave_rank"] = valid[FACTORS].rank(pct=True).mean(axis=1)
    valid["blend"] = (valid.priority.rank(pct=True) + valid.wave_rank) / 2
    ranked = valid.sort_values(["blend", "priority", "code"], ascending=[False, False, True])
    if not ranked.priority.is_unique:
        raise ValueError("Pullback priority slots must be unique per day")
    ranked["adjusted"] = sorted(ranked.priority, reverse=True)
    return ranked


def run(panel, reference, output, stocks, ctx, eligible):
    official = reference / "hourly_participation"
    inputs = read_json(official / "results.json", strict=True)["inputs"]
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != inputs[key]:
            raise ValueError(f"Frozen input changed: {key}")
    spec = read_json(panel / "manifest.json", strict=True)
    signals = observations(panel, spec, stocks, ctx.clock.normalize())
    ranked = pd.concat([rank_day(g) for _, g in signals.groupby("date")], ignore_index=True)
    priority = ranked.set_index(["code", "leg"], verify_integrity=True).adjusted.to_dict()
    candidate = [replace(s, signals=[
        dict(t, score=priority.get((s.code, t["leg"]), t["score"])) if t["family"] == "trend_pullback" else t
        for t in s.signals]) for s in stocks]
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    market = pd.read_pickle(panel / "context.pkl")["market"]
    rule = SwingExit(**read_json(official / "hourly_full.json", strict=True)["swing_exit"])
    output.mkdir(parents=True, exist_ok=True)
    calendar = ctx.clock
    periods = {"full": calendar, "july": calendar[calendar >= "2026-07-01"]}
    for q in calendar.to_period("Q").unique():
        periods[str(q)] = calendar[calendar.to_period("Q") == q]
    receipts = read_json(reference / "pullback_confirmation" / "ledger_audit.json", strict=True)
    paths, accounts = [], {}
    for label, clock in periods.items():
        source = reference / "pullback_confirmation" / f"v1_3_{label}.json"
        if digest(source) != receipts[source.name]["report_sha256"]:
            raise ValueError("Control ledger differs from audited v1.3")
        old = read_json(source, strict=True)
        local = candidate if label == "full" else window_series(candidate, str(clock[0].date()), str(clock[-1].date()))
        report, metrics = account(local, replace(ctx, clock=clock), eligible, plan, rule, market)
        if ([e["date"] for e in report["equity"]] != [e["date"] for e in old["equity"]]
                or metrics["signals"] != old["execution_audit"]["signals"]):
            raise ValueError("Ranking changed the calendar or the available proposal count")
        path = output / f"{label}.json"
        write_json(path, report)
        paths.append(path)
        accounts[label] = dict(trial={**metrics, **holdings(report)}, control=old["metrics"])
    audit(panel, paths)
    # Join forward outcomes only after the last trade decision has been audited.
    paths_book = pd.read_csv(official / "signal_paths.csv").query("family == 'trend_pullback'")
    merged = signals.merge(paths_book[["code", "date", "leg", "five_day_pct"]],
                           on=["code", "date", "leg"], validate="one_to_one", how="outer", indicator=True)
    if not merged._merge.eq("both").all():
        raise ValueError("Pullback identities differ from the official signal book")
    detail = merged.drop(columns="_merge").merge(ranked[["code", "leg", "wave_rank", "blend", "adjusted"]],
                                                on=["code", "leg"], how="left", validate="one_to_one")
    detail.to_csv(output / "proposals.csv.gz", index=False)
    spreads = []
    for date, g in detail.dropna(subset=["wave_rank"]).groupby("date"):
        ordered = g.sort_values(["wave_rank", "code"])
        count = len(ordered) // 3
        if count:
            top = ordered.tail(count).five_day_pct.mean()
            bottom = ordered.head(count).five_day_pct.mean()
            if pd.notna(top) and pd.notna(bottom):
                spreads.append(dict(date=date, top=top, bottom=bottom, spread=top-bottom))
    write_json(output / "results.json", dict(inputs=inputs, universe=len(spec["members"]), span=SPAN,
               pullbacks=len(signals), measured=len(ranked), moved=int(ranked.priority.ne(ranked.adjusted).sum()),
               accounts=accounts, daily_forward_spreads=spreads))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("panel", "reference", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output, *prepare(args.panel, args.reference, hourly_rotation=True))
