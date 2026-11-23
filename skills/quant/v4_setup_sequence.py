"""Rank hourly turns using only earlier, already observed setups in the same stock."""

import numpy as np
import pandas as pd

from skills.quant.v4_signal_search import SignalRule


def sequence_evidence(book, clock):
    days = pd.DatetimeIndex(clock).normalize()
    dates = days.get_indexer(book.rows.day)
    if (dates < 0).any():
        raise ValueError("Unaligned setup date")
    out = np.full((len(dates), 7), np.nan)
    for owner, indexes in book.rows.groupby("stock", sort=False).indices.items():
        stock = book.series[owner]
        prices = stock.data["adjusted_close"]
        lows = stock.data["adjusted_low"]
        highs = stock.data["adjusted_high"]
        previous = None
        last_turn = last_retest = -1000
        for day, group in (
            book.rows.iloc[indexes]
            .sort_values(["day", "trigger"])
            .groupby("day", sort=False)
        ):
            for idx in group.index:
                signal = book.original[idx]
                i = signal["i"]
                step = dates[idx]
                if i < 10:
                    continue
                evidence = signal["evidence"]
                r0, r1 = evidence["risk_pct"], evidence["closing_risk_pct"]
                if r0 is not None and r1 is not None and 0 < r1 < 100:
                    out[idx, 0] = 100 * ((1 - r0 / 100) / (1 - r1 / 100) - 1)
                out[idx, 1] = 999 if previous is None else step - previous[0]
                out[idx, 2] = float(
                    1 <= step - last_turn <= 20 and last_retest <= last_turn
                )
                if previous is not None:
                    _, j, floor = previous
                    out[idx, 3] = 100 * (signal["stop"] / floor - 1)
                    out[idx, 4] = 100 * (lows[j + 1 : i + 1].min() / floor - 1)
                    out[idx, 5] = 100 * (highs[j : i + 1].max() / prices[j] - 1)
                    out[idx, 6] = 100 * (prices[i] / prices[j] - 1)
            # A later hour on the same date cannot become its own previous setup.
            for idx in group.index:
                s = book.original[idx]
                if s["family"] == "trend_pullback":
                    last_retest = dates[idx]
                else:
                    last_turn = dates[idx]
                previous = dates[idx], s["i"], s["stop"]
    return pd.DataFrame(
        out,
        columns=(
            "follow",
            "age",
            "first_retest",
            "higher_floor",
            "floor_held",
            "excursion",
            "net",
        ),
    )


def sequence_priorities(book, clock):
    f = book.rows
    seq = sequence_evidence(book, clock)
    same_day = f.day
    pulse = seq.follow.groupby(same_day).rank(pct=True)
    quiet = 1 - f.compression.groupby(same_day).rank(pct=True)
    strength = f.rs20.groupby(same_day).rank(pct=True)
    demand = f.close_location.groupby(same_day).rank(pct=True)
    release = f.effort_60f.groupby(same_day).rank(pct=True)
    near = 1 - f.closing_risk_pct.sub(2.0).abs().groupby(same_day).rank(pct=True)
    turn = f.family.eq("base_rebound")
    orderly = seq.age.between(1, 16) & seq.floor_held.ge(-0.3)
    progress = orderly & seq.higher_floor.gt(0) & seq.net.between(-1, 9)
    new = seq.age.gt(6) & seq.follow.ge(-0.2)
    retest = seq.first_retest.eq(1) & ~turn & orderly & seq.excursion.ge(1)
    second_test = seq.age.between(2, 15) & seq.higher_floor.between(-1.5, 2.5)
    absorption = second_test & turn & seq.net.between(-3, 4) & seq.follow.ge(-0.2)
    continuation = 0.35 * strength + 0.25 * quiet + 0.25 * pulse + 0.15 * near
    reversal = 0.30 * demand + 0.30 * pulse + 0.20 * release + 0.20 * near
    return {
        "sequence_first": continuation.where(retest).to_numpy(),
        "sequence_rising": continuation.where(progress).to_numpy(),
        "sequence_absorption": reversal.where(absorption).to_numpy(),
        "sequence_fresh": reversal.where(new & turn).to_numpy(),
        "sequence_fresh_trend": continuation.where(
            new & ~turn & f.ma21_slope_atr.gt(0)
        ).to_numpy(),
        "sequence_confirmed": continuation.where(
            progress & seq.age.le(5) & seq.follow.ge(0)
        ).to_numpy(),
        "sequence_dual": reversal.where(turn, continuation)
        .where((turn & (absorption | new)) | (~turn & (retest | progress)))
        .to_numpy(),
    }


def sequence_rules():
    return [
        SignalRule(source, gate, "sequence_" + name, daily_limit=limit)
        for name in (
            "first",
            "rising",
            "absorption",
            "fresh",
            "fresh_trend",
            "confirmed",
            "dual",
        )
        for gate in ("v2", "v4")
        for source in ("native", "combined")
        for limit in (None, 2, 5)
    ]
