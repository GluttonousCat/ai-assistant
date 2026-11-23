"""Measure concurrent hourly demand in the other traded members of each industry."""

import numpy as np
import pandas as pd

from skills.quant.v4_signal_search import SignalRule


_KINDS = ("all", "native", "retest", "reversal")


def breadth_rules():
    return [
        SignalRule(source, gate, f"cluster_{kind}_{threshold}", daily_limit=cap)
        for kind in _KINDS
        for threshold in ("moderate", "strong")
        for source in ("native", "combined")
        for gate in ("v2", "v4")
        for cap in (None, 2, 5)
    ]


def cluster_evidence(book, calendar, members):
    dates = pd.DatetimeIndex(calendar).normalize()
    labels = {m["ts_code"]: (m.get("industry") or "").strip() for m in members}
    sectors = pd.Index(
        sorted(set(labels.values()) - {"", "未分类", "未知", "其他未分类"})
    )
    sector_no = sectors.get_indexer([labels[s.code] for s in book.series])
    active = np.zeros((len(dates), len(sectors)), dtype=int)
    for stock_id, stock in enumerate(book.series):
        sector = sector_no[stock_id]
        if sector < 0:
            continue
        traded = stock.times.normalize()[stock.data["volume"] > 0]
        indices = dates.get_indexer(traded)
        if (indices < 0).any() or traded.has_duplicates:
            raise ValueError("Misaligned stock trading calendar in sector breadth")
        active[indices, sector] += 1

    frame = book.rows[["stock", "day", "family", "native_30f"]].copy()
    frame["all"] = 1
    frame["native"] = frame.native_30f.astype(int)
    frame["retest"] = frame.family.eq("trend_pullback").astype(int)
    frame["reversal"] = frame.family.eq("base_rebound").astype(int)
    fields = list(_KINDS)
    per_stock = frame.groupby(["day", "stock"])[fields].max()
    own = per_stock.reindex(pd.MultiIndex.from_frame(frame[["day", "stock"]]))
    day = dates.get_indexer(frame.day)
    sector = sector_no[frame.stock.to_numpy(dtype=int)]
    observed = (day >= 0) & (sector >= 0)
    oi = np.flatnonzero(observed)
    row, col = day[oi], sector[oi]
    event_days = dates.get_indexer(per_stock.index.get_level_values("day"))
    event_sectors = sector_no[per_stock.index.get_level_values("stock")]
    valid = (event_days >= 0) & (event_sectors >= 0)
    den = active[row, col] - 1
    market_size = active.sum(axis=1)
    evidence = pd.DataFrame(index=frame.index)
    for kind in _KINDS:
        counts = np.zeros_like(active)
        np.add.at(
            counts,
            (event_days[valid], event_sectors[valid]),
            per_stock[kind].to_numpy()[valid],
        )
        rate = pd.DataFrame(counts).div(pd.DataFrame(active).where(active > 0))
        usual = rate.shift().rolling(20, min_periods=10).mean().to_numpy()[row, col]
        others = counts[row, col] - own[kind].to_numpy()[oi]
        current = (others + 10 * usual) / (den + 10)
        outside = (counts.sum(axis=1)[row] - counts[row, col]) / np.maximum(
            market_size[row] - active[row, col], 1
        )
        for name, values in (
            ("others", others),
            ("rate", current),
            ("usual", usual),
            ("outside", outside),
        ):
            output = np.full(len(frame), np.nan)
            output[oi] = np.where(
                (den >= 6) & (market_size[row] > active[row, col]), values, np.nan
            )
            evidence[f"{kind}_{name}"] = output
    return evidence


def cluster_priorities(book, evidence):
    rows = book.rows

    def ranked(values):
        return values.groupby(rows.day).rank(pct=True)

    strength = (
        ranked(rows.rs20) + ranked(rows.close_location) + 1 - ranked(rows.compression)
    ) / 3
    scores = {}
    for kind in _KINDS:
        rate = evidence[kind + "_rate"]
        usual = evidence[kind + "_usual"]
        outside = evidence[kind + "_outside"]
        count = evidence[kind + "_others"]
        surprise = ranked(rate - usual)
        concentration = ranked(rate - outside)
        score = (strength + concentration + surprise) / 3
        suited = (
            rows.family.eq("base_rebound")
            if kind == "reversal"
            else (
                rows.family.eq("trend_pullback")
                if kind == "retest"
                else rows.day.notna()
            )
        )
        for threshold, peers, multiplier in (
            ("moderate", 2, 1.15),
            ("strong", 3, 1.60),
        ):
            present = (
                suited
                & count.ge(peers)
                & rate.ge(multiplier * usual)
                & rate.gt(outside)
            )
            scores[f"cluster_{kind}_{threshold}"] = score.where(present).to_numpy(
                dtype=float
            )
    return scores
