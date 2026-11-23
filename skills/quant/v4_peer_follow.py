"""Rank hourly turns by the recently realized follow-through of comparable sector setups."""

from dataclasses import asdict

import numpy as np
import pandas as pd

from skills.quant.online_priority import OnlineConfig, auxiliary_outcome
from skills.quant.v4_signal_search import SignalRule


def peer_rules():
    return [
        SignalRule(source, gate, f"peer_{horizon}_{half}_{mode}", daily_limit=cap)
        for horizon in (5, 10)
        for half in (10, 30)
        for mode in ("relative", "confirmed", "rotation")
        for gate in ("v2", "v4")
        for source in ("native", "combined")
        for cap in (None, 2)
    ]


def _realizations(rows, net, known):
    observed = np.isfinite(net)
    cols = ["day", "code", "sector", "family", "trigger"]
    released = rows.loc[observed, cols].copy()
    released["released"] = pd.DatetimeIndex(known[observed]).normalize()
    if (released.released <= released.day).any():
        raise ValueError("Historical outcomes must mature on a later session")
    released["net"] = np.clip(net[observed], -10, 10)
    released = released.sort_values("trigger").drop_duplicates(
        ["day", "code", "family", "released"], keep="last"
    )
    daily = released.groupby(
        ["released", "code", "sector", "family"], as_index=False
    ).net.mean()
    daily["win"] = daily.net.gt(0).astype(float)
    # Subtract the market cohort whose outcomes were observable on the same date.
    daily["relative"] = daily.net - daily.groupby("released").net.transform("mean")
    return daily


def _discounted(realized, rows, dates, half, by_family):
    columns = ["sector", "family"] if by_family else ["sector"]
    panel = realized.groupby(["released", *columns])[["net", "win", "relative"]].mean()
    ids = rows[columns].drop_duplicates().set_index(columns).index
    event_types = ids.get_indexer(rows.set_index(columns).index)
    dates = pd.DatetimeIndex(dates).normalize()
    event_days = dates.get_indexer(rows.day)
    if (event_days < 0).any() or (event_types < 0).any():
        raise ValueError(
            "Peer scores must align with the exchange calendar and signal groups"
        )
    decay = 0.5 ** (1 / half)
    out = {}
    for key in ("net", "win", "relative"):
        if panel.empty:
            out[key] = np.full(len(rows), np.nan)
            continue
        observations = (
            panel[key].unstack(columns).reindex(index=dates, columns=ids).to_numpy()
        )
        # Each industry/session contributes once. Shrink by four neutral sessions.
        mass = np.zeros(len(ids))
        total = np.zeros(len(ids))
        history = np.empty_like(observations)
        center = 0.5 if key == "win" else 0
        for i, values in enumerate(observations):
            available = np.isfinite(values)
            total = decay * total + np.where(available, values - center, 0)
            mass = decay * mass + available
            history[i] = np.where(mass >= 3, center + total / (mass + 4), np.nan)
        out[key] = history[event_days, event_types]
    return pd.DataFrame(out, index=rows.index)


def peer_priorities(book, clock, members):
    sectors = {m["ts_code"]: str(m.get("industry") or "").strip() for m in members}
    rows = book.rows.assign(sector=book.rows.code.map(sectors))
    if rows.sector.isna().any():
        raise ValueError("Missing stock in the frozen sector membership")
    unknown = rows.sector.isin(["", "未分类", "未知", "其他未分类"])
    at = {time: i for i, time in enumerate(clock)}
    owners = rows.stock.to_numpy()

    def ranked(value):
        return value.groupby(rows.day).rank(pct=True)

    own = (
        ranked(rows.rs20) + ranked(rows.close_location) + 1 - ranked(rows.compression)
    ) / 3
    scores, audit = {}, {}
    for horizon in (5, 10):
        cfg = OnlineConfig(label_horizon=horizon)
        labels = [
            auxiliary_outcome(book.series[owners[i]], signal, at, cfg)
            for i, signal in enumerate(book.original)
        ]
        net = np.array([i[0] for i in labels])
        known = pd.DatetimeIndex(i[1] for i in labels)
        daily = _realizations(rows, net, known)
        daily = daily[~daily.sector.isin(rows.loc[unknown, "sector"].unique())]
        audit[horizon] = dict(
            config=asdict(cfg),
            outcomes=int(np.isfinite(net).sum()),
            stock_session_family=len(daily),
            released_by_day={
                str(d.date()): int(n)
                for d, n in daily.groupby("released").size().items()
            },
        )
        for half in (10, 30):
            industry = _discounted(daily, rows, clock, half, False)
            family = _discounted(daily, rows, clock, half, True)
            alpha = (ranked(industry.relative) + ranked(family.relative)) / 2
            probability = (ranked(industry.win) + ranked(family.win)) / 2
            footprint = (alpha + probability + own) / 3
            modes = {
                "relative": footprint,
                "confirmed": footprint.where(
                    (family.net > 0) & (industry.relative > 0)
                ),
                "rotation": (0.6 * alpha + 0.4 * own).where(
                    (family.relative > 0) & (rows.rs5 > 0)
                ),
            }
            for mode, values in modes.items():
                scores[f"peer_{horizon}_{half}_{mode}"] = values.mask(unknown).to_numpy(
                    dtype=float
                )
    return scores, audit
