"""Measure executable hourly breakouts and replay one sector-priority hypothesis."""
import argparse
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

import pandas as pd

from core.local_state import read_json, write_json
from skills.quant.adaptive_tranches import AdaptiveTape, _Campaign, _fill_buy
from skills.quant.sector_followthrough import measure, prior_evidence
from skills.quant.swing_exit import SwingExit
from skills.quant.v4_bid_curve import DeclaredBidTape, declare_limits
from workflows.quant.backtests.mtf import window_series
from workflows.quant.studies.hourly_drawdown import run as hourly_audit
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_auction_reservation import entry_weights
from workflows.quant.studies.v4_bid_curve import _curve
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit
from workflows.quant.studies.volume_trend_30f import PLAN


def keyed(code, sig):
    return code, sig["family"], sig["leg"]


def independent_entries(stocks, ctx, eligible, base):
    orders = declare_limits(stocks, ctx.policies, _curve("original"))
    tape = DeclaredBidTape(AdaptiveTape(orders, ctx.clock), base.slippage)
    bank = {s.code: s for s in orders}
    entries, log = {}, Counter()
    for step, signals in tape.orders(orders, ctx.clock, log).items():
        day = ctx.clock[step].normalize()
        prior = ctx.clock[step-1]
        policy = ctx.policies[prior.normalize()]
        nav = base.initial_cash
        for code, sig in signals:
            if code not in eligible[day]:
                continue
            weights = entry_weights(sig, policy)
            pos = _Campaign(sig, step, weights, sig["stop"])
            cap = nav * policy.exposure_cap
            budget = min(cap, nav * base.position_weight * policy.risk_multiplier * weights[0])
            used = _fill_buy(pos, bank[code], sig["i"] + 1, day + pd.Timedelta(minutes=570),
                             nav, budget, cap, policy, prior, base, log)
            if used:
                entries[keyed(code, sig)] = (step, pos.fills[0]["price"])
    return entries


def funded_entries(path, clock):
    receipt = read_json(path.parent / "ledger_audit.json", strict=True)[path.name]
    if digest(path) != receipt["report_sha256"]:
        raise ValueError(f"Account has changed: {path.name}")
    report = read_json(path, strict=True)
    result = {}
    for p in report["trades"] + report["open_positions"]:
        fill = p["fills"][0]
        day = pd.Timestamp(fill["time"]).normalize()
        key = (p["ts_code"], p["family"], p["leg"])
        result[key] = dict(code=key[0], family=key[1], trigger=p["entry_evidence"]["trigger"],
                           sector=p["entry_evidence"]["resonance"]["sector"], entry_step=clock.get_loc(day),
                           lane=p["entry_evidence"]["opportunity_lane"], raw_fill=fill["price"])
    return result


def paths(panel, clock, rows):
    by_code = defaultdict(list)
    for row in rows:
        by_code[row["code"]].append(row)
    for shard in read_json(panel / "manifest.json", strict=True)["chunks"]:
        codes = by_code.keys() & set(shard["codes"])
        if not codes:
            continue
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError(f"Changed hourly shard: {path.name}")
        frame = pd.read_pickle(path)["frames"]["60F"]
        for code, group in frame.loc[frame.ts_code.isin(codes)].groupby("ts_code"):
            hours = group.set_index("bar_end")[["open", "close", "high", "adj_factor", "volume"]].astype(float)
            for row in by_code[code]:
                step = row["entry_step"]
                if pd.Timestamp(row["trigger"]).normalize() != clock[step-1]:
                    raise ValueError("Expected an hourly trigger on the decision date")
                outcome = measure(hours, pd.Timestamp(row["trigger"]), clock[step:step+5], row["raw_fill"])
                row.update(outcome or dict(held=None, higher=None, confirmed=None), mature_step=step+4)
    if any("confirmed" not in r for r in rows):
        raise ValueError("Missing stock in frozen hourly panel")


def reorder(stocks, evidence):
    groups = defaultdict(list)
    for stock in stocks:
        for sig in stock.signals:
            key = keyed(stock.code, sig)
            rate = evidence[key][1]
            groups[stock.times[sig["i"]], sig["evidence"]["opportunity_lane"]].append(
                (rate is not None and rate < .5, sig["score"], key))
    scores = {}
    for group in groups.values():
        slots = sorted((score for _, score, _ in group), reverse=True)
        for (_, _, key), score in zip(sorted(group, key=lambda r: (r[0], -r[1], r[2])), slots, strict=True):
            scores[key] = score
    return [replace(s, signals=[dict(sig, score=scores[keyed(s.code, sig)]) for sig in s.signals]) for s in stocks]


def run(panel, reference, output, stocks, ctx, eligible):
    official = reference / "hourly_participation"
    inputs = read_json(official / "results.json", strict=True)["inputs"]
    for key, path in (("panel", panel / "manifest.json"), ("reference", reference / "inputs.json"),
                      ("breadth", reference / "sector_gap" / "summary.json")):
        if digest(path) != inputs[key]:
            raise ValueError(f"Changed input: {key}")
    rule = SwingExit(**read_json(official / "hourly_full.json", strict=True)["swing_exit"])
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    clock = ctx.clock.normalize()
    candidates = [dict(key=keyed(s.code, sig), code=s.code, family=sig["family"], trigger=sig["evidence"]["trigger"],
                       sector=sig["evidence"]["resonance"]["sector"], lane=sig["evidence"]["opportunity_lane"],
                       step=ctx.clock.get_loc(s.times[sig["i"]])) for s in stocks for sig in s.signals]
    fills = funded_entries(official / "hourly_full.json", clock)
    entries = independent_entries(stocks, ctx, eligible, replace(plan.base, position_weight=rule.name_cap))
    samples = [dict(c, entry_step=entries[c["key"]][0], raw_fill=entries[c["key"]][1], funded=c["key"] in fills)
               for c in candidates if c["key"] in entries]
    cohorts = {"independent": samples, "official": list(fills.values())}
    sources = {"official": digest(official / "hourly_full.json")}
    for label, folder in (("rotation", "rotation_style_parallel"), ("sector_only", "rotation_opening_only")):
        ledger = reference / folder / "opening_budget_full.json"
        if ledger.exists():
            cohorts[label] = list(funded_entries(ledger, clock).values())
            sources[label] = digest(ledger)
    paths(panel, clock, [row for cohort in cohorts.values() for row in cohort])
    history = prior_evidence(samples, candidates)
    trial = reorder(stocks, history)
    output.mkdir(parents=True, exist_ok=True)
    for label, rows in cohorts.items():
        frame = pd.DataFrame(rows)
        frame["entry_date"] = clock.take(frame.entry_step).strftime("%Y-%m-%d")
        frame.to_csv(output / f"{label}.csv", index=False, encoding="utf-8-sig")
    coverage = pd.DataFrame([dict(**c, peers=history[c["key"]][0], rate=history[c["key"]][1]) for c in candidates])
    coverage.to_csv(output / "decision_evidence.csv", index=False, encoding="utf-8-sig")
    market = pd.read_pickle(panel / "context.pkl")["market"]
    dates = ctx.clock
    periods = {"full": dates, **{str(q): dates[dates.to_period("Q") == q] for q in dates.to_period("Q").unique()}}
    reports, results = [], {}
    for period, days in periods.items():
        results[period] = {}
        for label, book in (("v1_3", stocks), ("peer_rank", trial)):
            local = book if period == "full" else window_series(book, str(days[0].date()), str(days[-1].date()))
            report, metrics = account(local, replace(ctx, clock=days), eligible, plan, rule, market)
            path = output / f"{label}_{period}.json"
            write_json(path, report)
            if label == "v1_3" and digest(path) != digest(reference / "daily_wave_exit" / path.name):
                raise ValueError(f"Control ledger mismatch: {period}")
            reports.append(path)
            results[period][label] = metrics
    audit(panel, reports)
    hourly_audit(panel, output)
    write_json(output / "results.json", dict(accounts=results, inputs=inputs, cohort_sources=sources, proposals=len(candidates),
               covered=int(coverage.rate.notna().sum()), weak=int(coverage.rate.lt(.5).sum()),
               official_only=len(fills.keys() - entries.keys())))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output, *prepare(args.panel, args.reference, hourly_rotation=True))
