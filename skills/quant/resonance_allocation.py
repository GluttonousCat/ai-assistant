"""Rank next-open orders separately from the public hourly watch score."""
from math import isfinite

import pandas as pd


REVISION = "sector-gap-1"
SUPPORT_PRIORITY_PCT = 4.0
CAMPAIGN_WEIGHT_LIMIT = .20


def prioritize_near_support(orders):
    """Reserve nearer supports first, retaining the existing lane order within each tier."""
    ranked = sorted(orders.items(), key=lambda pair: (
        pair[1]["evidence"]["closing_risk_pct"] > SUPPORT_PRIORITY_PCT, -pair[1]["score"], pair[0],
    ))
    return {code: dict(signal, score=-rank) for rank, (code, signal) in enumerate(ranked)}


def sector_strength(prices, industries):
    """Input columns are stocks; rows are closes at D-20, D-5 and D."""
    if len(prices) != 3:
        raise ValueError("Expected three dated close observations")
    return sector_returns(prices.iloc[2] / prices.iloc[0] - 1, prices.iloc[2] / prices.iloc[1] - 1, industries)


def sector_returns(r20, r5, industries):
    frame = pd.DataFrame({"r20": r20, "r5": r5, "sector": pd.Series(industries, dtype=object)}).dropna()
    grouped = frame.groupby("sector")
    result = grouped[["r20", "r5"]].median()
    result["b20"] = frame.r20.gt(0).groupby(frame.sector).mean()
    return result.loc[grouped.size().ge(4)]


def allocation(signals, sectors, prior_entries, *, flat_probe=False, weak_index_probe=False, sentiment_context=False):
    """Return executable setups interleaved by rank in each independent lane."""
    leaders, gaps = [], []
    for stock, group in signals:
        best = max(group, key=lambda s: (s["score"], s["leg"]))
        i = best["i"]
        if i < 20:
            continue
        prices = stock.data["adjusted_close"]
        proof = best["evidence"]
        sector = proof["resonance"]["sector"]
        if sector in sectors.index:
            stats = sectors.loc[sector]
            leaders.append(dict(code=stock.code, sig=best, sector20=stats.r20, sector5=stats.r5,
                                relative=prices[i] / prices[i-5] - 1 - stats.r5, effort=proof["effort_60f"],
                                location=proof["close_location"], eligible=stats.b20 >= .5
                                and (proof.get("market") in ("strong", "neutral")
                                     or (weak_index_probe and proof.get("market") == "weak"))))
        native = [s for s in group if s["evidence"].get("native_pattern") == "gap_recovery"]
        if native:
            sig = max(native, key=lambda s: (s["score"], s["leg"]))
            prior = prices[i-1]
            depth = 1 - prior / max(stock.data["adjusted_high"][i-20:i])
            opening_gap = stock.data["adjusted_open"][i] - prior
            if depth >= .14 and opening_gap > 0:
                held = (stock.data["adjusted_low"][i] - prior) / opening_gap
                if isfinite(held) and held >= .50:
                    quality = min(1, depth) + min(1, held) + .1 * sig["evidence"]["close_location"]
                    gaps.append((quality, stock.code, sig))
    ranked = []
    sector_allowed = sentiment_context or prior_entries
    conditional = flat_probe and not sector_allowed and not gaps
    if leaders and (sector_allowed or conditional):
        f = pd.DataFrame(leaders)
        ranks = f[["sector20", "sector5", "relative", "effort", "location"]].rank(pct=True)
        f["priority"] = (.35 * ranks.sector20 + .25 * ranks.sector5 + .25 * ranks.relative
                         + .075 * (ranks.effort + ranks.location))
        ranked = list(f.loc[f.eligible, ["priority", "code", "sig"]].dropna().itertuples(index=False, name=None))
        if weak_index_probe and gaps:
            # Keep the original bid and size for independently qualified gap entries.
            gap_codes = {code for _, code, _ in gaps}
            ranked = [item for item in ranked
                      if item[1] not in gap_codes or item[2]["evidence"].get("market") != "weak"]
        if conditional and ranked:
            ranked = [min(ranked, key=lambda item: (-item[0], item[1]))]
    orders = {}
    for lane_no, (lane, candidates) in enumerate((("sector", ranked), ("gap", gaps))):
        for position, (_, code, signal) in enumerate(sorted(candidates, key=lambda item: (-item[0], item[1]))):
            priority = -position - lane_no / 2
            if code not in orders or orders[code]["score"] < priority:
                evidence = {**signal["evidence"], "screen_score": signal["score"], "opportunity_lane": lane,
                            "opening_bid_mode": "uncapped" if lane == "gap" else "market_bid"}
                if conditional:
                    evidence["flat_probe_only"] = True
                if weak_index_probe and lane == "sector" and evidence.get("market") == "weak":
                    evidence["half_probe"] = True
                orders[code] = {**signal, "score": priority, "evidence": evidence}
    return orders
