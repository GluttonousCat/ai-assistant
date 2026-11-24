"""Attribute zero-proposal closes against the frozen v1.3 signal book."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

from core.local_state import read_json
from skills.quant.resonance_allocation import allocation
from skills.trend.resonance import benchmark_for
from workflows.market.release_screen import rated_signal
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_replay import select
from workflows.quant.studies.v4_native_search import load_native_study


def context_failures(codes, eligible, moves, industries, audit, actual):
    """Inspect concurrent vetoes, including peers and boards on market stress days."""
    totals = Counter()
    counts = defaultdict(Counter)
    for code in eligible:
        sector = industries.get(code)
        if sector and sector not in ("未分类", "未知"):
            totals[sector] += 1
            if code in moves:
                day, hour = moves[code]
                counts[sector].update(n=1, day=int(day > 0), hour=int(hour > 0))
    reasons = {}
    for code in codes:
        failures = []
        if audit["stress"]:
            failures.append("market_stress")
        sector = industries.get(code)
        count = counts[sector]
        peers = count["n"] - 1
        board = audit["boards"].get(benchmark_for(code))
        if (code not in moves or peers < max(3, .8 * (totals[sector] - 1))
                or not board or pd.isna(board["index_pct"])):
            failures.append("coverage")
        else:
            day, hour = moves[code]
            peer_day = (count["day"] - int(day > 0)) / peers
            peer_hour = (count["hour"] - int(hour > 0)) / peers
            bd, bh, idx = board["day"], board["hour"], board["index_pct"]
            if peer_day <= .5 and not (peer_hour > .5 and bh["advance"] > .5 and bh["median_pct"] > 0):
                failures.append("peers")
            recovery = peer_day >= .65 and bd["advance"] >= .70 and bh["advance"] >= .60 and bh["median_pct"] > 0
            if (bd["advance"] <= .5 or bd["median_pct"] <= 0
                    or (bh["advance"] <= .30 and bh["median_pct"] <= -.4)
                    or (idx < -.3 and bd["advance"] < .65) or (idx <= -1 and not recovery)):
                failures.append("board")
        if (not failures) != (code in actual):
            raise ValueError(f"Diagnosed context differs from replay: {code}")
        reasons[code] = failures
    return reasons


def leader_failures(stock, group, stats, prior):
    best = max(group, key=lambda sig: (sig["score"], sig["leg"]))
    if best["i"] < 20:
        return ["history"]
    proof = best["evidence"]
    sector = proof["resonance"]["sector"]
    reasons = []
    if sector not in stats.index:
        reasons.append("sector_history")
    elif stats.at[sector, "b20"] < .5:
        reasons.append("sector20")
    if proof.get("market") not in ("strong", "neutral"):
        reasons.append("market_regime")
    if not prior:
        reasons.append("prior_sentiment")
    if not reasons:
        raise ValueError(f"Unexplained missing proposal: {stock.code}")
    return reasons


def single_gate_counts(groups, stats, prior, downstream):
    """Change one input at a time and verify actual orders against the diagnosis."""
    outcomes = {"prior_sentiment": {}, "market_regime": {}, "sector20": {}}
    if groups:
        if not prior:
            outcomes["prior_sentiment"] = allocation(groups, stats, True)
        neutral_groups = [
            (stock, [{**s, "evidence": {**s["evidence"], "market": "neutral"}} for s in group])
            for stock, group in groups
        ]
        outcomes["market_regime"] = allocation(neutral_groups, stats, prior)
        outcomes["sector20"] = allocation(groups, stats.assign(b20=1.0), prior)
    for reason, orders in outcomes.items():
        if set(orders) != {c for c, blockers in downstream.items() if blockers == [reason]}:
            raise ValueError(f"Single-gate replay disagrees: {reason}")
    return {reason: len(orders) for reason, orders in outcomes.items()}


def run(panel, ref, output):
    release = ref / "hourly_participation"
    frozen = read_json(release / "results.json", strict=True)
    if (digest(panel / "manifest.json") != frozen["inputs"]["panel"]
            or digest(ref / "inputs.json") != frozen["inputs"]["reference"]
            or frozen["execution_version"] != "hourly-participation-1"):
        raise ValueError("Unexpected v1.3 input snapshot")
    for name, checksum in read_json(ref / "inputs.json", strict=True)["files"].items():
        if digest(ref / name) != checksum:
            raise ValueError(f"Changed reference input: {name}")
    bank, ctx, _ = load_native_study(panel)
    stocks = {s.code: s for s in bank}
    spec = read_json(panel / "manifest.json", strict=True)
    book = pd.read_csv(release / "signal_paths.csv")
    expected = Counter(book[["date", "code", "family", "leg"]].itertuples(index=False, name=None))
    replayed = Counter()
    rows, daily = [], {}
    # Only used to validate the shape and its evidence before context exists.
    neutral = dict(breadth=0, board_advance=0, index_change_pct=0)

    def inspect(day, events, eligible, moves, industries, contexts, audit, setups, stats, prior, best):
        date = str(day.date())
        replayed.update((date, code, sig["family"], sig["leg"]) for code, sig in best.items())
        if best:
            return
        groups = [(stocks[c], group) for c, group in setups.items()]
        failures = context_failures({c for c, _ in events if c in eligible}, eligible,
                                    moves, industries, audit, contexts)
        downstream = {c: leader_failures(stocks[c], group, stats, prior) for c, group in setups.items()}
        alternatives = single_gate_counts(groups, stats, prior, downstream)
        daily[date] = dict(stress=bool(audit["stress"]), stress_reason=audit["stress_reason"],
                           prior_sentiment_ok=prior, prior_only_candidates=alternatives["prior_sentiment"],
                           regime_only_candidates=alternatives["market_regime"],
                           sector20_only_candidates=alternatives["sector20"])
        for code, sig in events:
            if code not in eligible:
                stage, reasons = "universe", ["universe"]
            elif rated_signal(sig, neutral, minimum=float("-inf")) is None:
                stage, reasons = "shape", ["shape_or_evidence"]
            elif failures[code]:
                stage, reasons = "context", failures[code]
            elif rated_signal(sig, contexts[code]) is None:
                stage, reasons = "score", ["score"]
            else:
                stage, reasons = "allocation", downstream[code]
            rows.append((date, code, sig["family"], sig["leg"], stage, "+".join(reasons)))

    select(panel, ref, bank, ctx, spec, leadership=True, hourly_rotation=True, inspect_screen=inspect)
    if expected != replayed:
        raise ValueError("Replayed dates, codes, families or signal times differ from the release")
    frame = pd.DataFrame(rows, columns=["date", "code", "family", "leg", "stage", "blockers"])
    stages = ["universe", "shape", "context", "score", "allocation"]
    summary = frame.groupby(["date", "stage"]).size().unstack(fill_value=0)
    active = set(book.date)
    calendar = [str(d.date()) for d in ctx.clock if str(d.date()) not in active]
    if set(calendar) - {str(ctx.clock[0].date())} != set(daily):
        raise ValueError("Missing zero-proposal decision dates")
    summary = summary.reindex(index=calendar, columns=stages, fill_value=0)
    summary["raw_records"] = summary[stages].sum(axis=1)
    summary["stocks"] = frame.groupby("date").code.nunique().reindex(calendar, fill_value=0)
    summary["furthest"] = summary[stages].apply(
        lambda row: next((stage for stage in reversed(stages) if row[stage]), "no_raw"), axis=1)
    summary = summary.join(pd.DataFrame.from_dict(daily, orient="index"))
    alternatives = ["prior_only_candidates", "regime_only_candidates", "sector20_only_candidates"]
    summary[alternatives] = summary[alternatives].fillna(0).astype(int)
    output.mkdir(parents=True, exist_ok=True)
    summary.to_csv(output / "days.csv", encoding="utf-8-sig")
    frame.to_csv(output / "raw_events.csv.gz", index=False, compression="gzip")
    combos = frame.groupby(["stage", "blockers"]).agg(
        raw_records=("code", "size"), days=("date", "nunique"))
    combos["stock_days"] = frame.drop_duplicates(["date", "code", "stage", "blockers"]).groupby(
        ["stage", "blockers"]).size()
    combos.to_csv(output / "blockers.csv", encoding="utf-8-sig")
    print(dict(sessions=len(ctx.clock), candidates=sum(replayed.values()), zero_days=len(summary),
               furthest=summary.furthest.value_counts().to_dict(), raw_records=len(frame)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("panel", "reference", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    run(args.panel, args.reference, args.output)
