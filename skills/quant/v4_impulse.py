"""Price and turnover around the last observed demand surge before a 60F setup."""

import numpy as np
import pandas as pd

from skills.quant.v4_signal_search import SignalRule


def impulse_history(stock, calendar):
    d = stock.data
    frame = pd.DataFrame(
        {
            k: d[k]
            for k in (
                "adjusted_close",
                "adjusted_open",
                "adjusted_high",
                "adjusted_low",
                "up_limit",
                "close",
                "high",
                "amount",
            )
        },
        index=stock.times.normalize(),
    ).reindex(calendar)
    close, opened, high, low = (
        frame[k]
        for k in ("adjusted_close", "adjusted_open", "adjusted_high", "adjusted_low")
    )
    vol = frame.amount
    change = close.pct_change(fill_method=None)
    normal = vol.shift().rolling(15).median()
    effort = vol / normal.where(normal > 0)
    limit = frame.up_limit
    sealed = limit.gt(0) & frame.close.ge(limit - 0.00501) & change.gt(0.025)
    strong = (
        change.ge(0.045)
        & effort.ge(1.4)
        & (close - low).ge(0.7 * (high - low))
        & close.gt(opened)
    )
    stamp = pd.Series(np.arange(len(calendar), dtype=float), index=calendar)
    ref = (strong | sealed) & normal.notna()

    def prior(s):
        return s.where(ref).shift().ffill(limit=35)

    age = stamp - prior(stamp)
    top = prior(close)
    floor = prior((opened + close) / 2)
    peak = high.groupby(ref.shift(fill_value=False).cumsum()).cummax()
    peak = pd.concat([peak, prior(high)], axis=1).max(axis=1)
    return pd.DataFrame(
        dict(
            age=age,
            change=change,
            impulse=prior(100 * change),
            sealed=prior(sealed.astype(float)),
            distance=100 * (close / top - 1),
            center=100 * (close / floor - 1),
            retracement=100 * (close / peak - 1),
            volume_ratio=vol.rolling(3).mean() / prior(vol).where(lambda v: v > 0),
            effort=effort,
            activity=ref.shift().rolling(30).sum(),
            rejection=((frame.high.ge(limit - 0.00501)) & ~sealed & limit.gt(0))
            .shift()
            .rolling(8)
            .sum(),
        ),
        index=calendar,
    )


def impulse_priorities(book, clock):
    calendar = pd.DatetimeIndex(clock).normalize()
    dates = calendar.get_indexer(book.rows.day)
    if (dates < 0).any():
        raise ValueError("Setup is outside the market calendar")
    chunks = []
    for owner, indexes in book.rows.groupby("stock", sort=False).indices.items():
        hist = impulse_history(book.series[owner], calendar).iloc[dates[indexes]].copy()
        hist.index = indexes
        chunks.append(hist)
    h = pd.concat(chunks).reindex(book.rows.index)
    same_day = book.rows.day

    def rank(values):
        return values.groupby(same_day).rank(pct=True)

    contraction = 1 - rank(h.volume_ratio)
    relative = rank(book.rows.rs20)
    demand = rank(book.rows.close_location)
    activity = rank(h.impulse)
    test = 1 - rank(h.center.abs())
    support = 1 - rank(book.rows.closing_risk_pct.sub(2).abs())
    controlled = h.age.between(2, 26) & h.volume_ratio.le(1.05) & h.center.ge(-5)
    tested = controlled & h.retracement.between(-16, -1)
    renewed = h.age.between(1, 12) & h.distance.between(-4, 10) & h.effort.ge(0.9)
    washed = h.age.between(3, 35) & h.distance.between(-20, -3) & h.change.gt(0)
    retest = 0.35 * contraction + 0.25 * relative + 0.25 * test + 0.15 * demand
    strength = 0.35 * relative + 0.30 * activity + 0.20 * demand + 0.15 * support
    recovery = 0.35 * demand + 0.25 * activity + 0.25 * contraction + 0.15 * support
    return {
        "impulse_retest": retest.where(tested).to_numpy(),
        "impulse_support": retest.where(tested & h.center.between(-3, 6)).to_numpy(),
        "impulse_second": strength.where(renewed).to_numpy(),
        "impulse_recovery": recovery.where(washed).to_numpy(),
        "impulse_sealed": strength.where(controlled & h.sealed.eq(1)).to_numpy(),
        "impulse_repeat": strength.where(
            controlled & h.activity.ge(2) & h.rejection.le(1)
        ).to_numpy(),
        "impulse_dual": recovery.where(book.rows.family.eq("base_rebound"), retest)
        .where(
            (book.rows.family.eq("base_rebound") & washed)
            | (book.rows.family.eq("trend_pullback") & tested)
        )
        .to_numpy(),
    }


def impulse_rules():
    return [
        SignalRule(source, gate, "impulse_" + name, daily_limit=slots)
        for name in (
            "retest",
            "support",
            "second",
            "recovery",
            "sealed",
            "repeat",
            "dual",
        )
        for gate in ("v2", "v4")
        for source in ("native", "combined")
        for slots in (None, 2, 5)
    ]
