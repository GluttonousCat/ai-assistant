"""Confirmed 60F setups ranked with previously published trade-size and float data."""

import numpy as np
import pandas as pd

from skills.quant.v4_signal_search import SignalRule


def flow_evidence(book, clock, records):
    days = pd.DatetimeIndex(clock).normalize()
    codes = [s.code for s in book.series]
    mapping = days.get_indexer(book.rows.day)
    owners = book.rows.stock.to_numpy(dtype=int)
    if (mapping < 0).any() or not records.index.is_unique:
        raise ValueError("Misaligned stock flow dates")

    def panel(column):
        return records[column].unstack().reindex(index=days, columns=codes)

    amount = pd.DataFrame(np.nan, index=days, columns=codes)
    for j, stock in enumerate(book.series):
        ids = days.get_indexer(stock.times.normalize())
        if (ids < 0).any():
            raise ValueError("Unknown stock date in trade-size panel")
        amount.iloc[ids, j] = stock.data["amount"] / 10000
    amount = amount.where(amount > 0)
    big = (
        panel("buy_lg_amount")
        + panel("buy_elg_amount")
        - panel("sell_lg_amount")
        - panel("sell_elg_amount")
    )
    reported = panel("net_mf_amount")
    turnover = panel("turnover_rate_f").combine_first(panel("turnover_rate"))
    float_size = panel("circ_mv").where(lambda v: v > 0)

    def ratio(flow, n):
        return flow.rolling(n).sum() / amount.where(flow.notna()).rolling(n).sum()

    def gather(value, rank=True):
        # Trading-day D signals may only see data published through D-1.
        known = value.shift(1)
        if rank:
            known = known.rank(axis=1, pct=True)
        return known.to_numpy()[mapping, owners]

    f5, f15 = ratio(big, 5), ratio(big, 15)
    return pd.DataFrame(
        dict(
            big5=gather(f5),
            trend=gather(f5 - f15),
            net=gather(ratio(reported, 5)),
            flow=gather(f5, False),
            size=gather(float_size),
            turn=gather(turnover.rolling(10).mean()),
            drying=gather(
                turnover.rolling(3).mean()
                / turnover.rolling(15).mean().where(lambda v: v > 0)
            ),
        ),
        index=book.rows.index,
    )


def flow_priorities(book, clock, records):
    h = flow_evidence(book, clock, records)
    f = book.rows
    strength = f.rs20.groupby(f.day).rank(pct=True)
    short = f.rs5.groupby(f.day).rank(pct=True)
    demand = f.close_location.groupby(f.day).rank(pct=True)
    support = 1 - f.closing_risk_pct.sub(2.4).abs().groupby(f.day).rank(pct=True)
    quiet = 1 - f.compression.groupby(f.day).rank(pct=True)
    liquid = h.turn.between(0.10, 0.90)
    mid = h["size"].between(0.15, 0.75)
    inflow = 0.35 * h.big5 + 0.25 * h.trend + 0.20 * strength + 0.20 * demand
    rotation = 0.30 * h.trend + 0.25 * strength + 0.25 * short + 0.20 * demand
    absorption = 0.30 * (1 - h.big5) + 0.25 * demand + 0.25 * short + 0.20 * support
    retest = 0.25 * h.big5 + 0.25 * quiet + 0.25 * (1 - h.drying) + 0.25 * strength
    attention = (
        0.25 * h.turn + 0.25 * strength + 0.20 * quiet + 0.15 * support + 0.15 * h.trend
    )
    return {
        "flow_inflow": inflow.where(liquid).to_numpy(),
        "flow_rotation": rotation.where(h.trend.ge(0.65) & liquid).to_numpy(),
        "flow_absorption": absorption.where(
            h.big5.le(0.40) & h.trend.ge(0.40) & liquid
        ).to_numpy(),
        "flow_retest": retest.where(h.flow.gt(0) & h.drying.le(0.65)).to_numpy(),
        "flow_liquid_float": attention.where(mid & liquid).to_numpy(),
        "flow_small_float": attention.where(
            h["size"].le(0.30) & h.turn.between(0.30, 0.90)
        ).to_numpy(),
        "flow_large_float": inflow.where(h["size"].ge(0.7) & h.net.ge(0.5)).to_numpy(),
        "flow_split": absorption.where(f.family.eq("base_rebound"), retest)
        .where(liquid)
        .to_numpy(),
    }


def flow_rules():
    return [
        SignalRule(source, gate, "flow_" + name, daily_limit=cap)
        for name in (
            "inflow",
            "rotation",
            "absorption",
            "retest",
            "liquid_float",
            "small_float",
            "large_float",
            "split",
        )
        for gate in ("v2", "v4")
        for source in ("native", "combined")
        for cap in (None, 2, 5)
    ]
