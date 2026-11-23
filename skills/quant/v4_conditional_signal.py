"""Walk-forward conditional return estimates for native 60F/30F entry events."""

from dataclasses import asdict

import numpy as np
import pandas as pd

from skills.quant.online_priority import OnlineConfig, auxiliary_outcome
from skills.quant.v4_signal_search import SignalRule


_NUMERIC = (
    "rs5",
    "rs20",
    "high20_gap_pct",
    "trend_efficiency8",
    "ma_gap_atr",
    "ma21_slope_atr",
    "body_atr",
    "close_location",
    "compression",
    "closing_risk_pct",
    "atr_pct",
    "effort_60f",
    "effort_second_30f",
    "prior_amount20",
)
_PAIRS = (
    ("rs5", "rs20"),
    ("market", "rs20"),
    ("family", "rs20"),
    ("family", "high20_gap_pct"),
    ("family", "ma_gap_atr"),
    ("half_pattern", "rs20"),
    ("closing_risk_pct", "atr_pct"),
    ("atr_pct", "prior_amount20"),
    ("effort_60f", "close_location"),
    ("body_atr", "effort_60f"),
    ("compression", "ma21_slope_atr"),
    ("rs20", "trend_efficiency8"),
    ("high20_gap_pct", "compression"),
    ("market", "trend_efficiency8"),
)


def conditional_rules():
    rules = []
    for h in (5, 10):
        for lookback in (0, 90):
            for floor in ("any", "positive"):
                rank = f"conditional_{h}_{lookback}_{floor}"
                for gate in ("v4", "v2"):
                    for source in ("combined", "native", "spring", "staircase"):
                        rules.append(SignalRule(source, gate, rank))
                    for slots in (2, 5):
                        rules.append(
                            SignalRule("combined", gate, rank, daily_limit=slots)
                        )
    return rules


def _bins(frame):
    # Zero represents a missing observation; each other bucket is known at that close.
    p = frame[list(_NUMERIC)].groupby(frame.day, sort=False).rank(pct=True)
    codes = {
        key: np.ceil(5 * p[key]).fillna(0).to_numpy(dtype=np.int16) for key in _NUMERIC
    }
    for key, levels in (
        ("market", ("weak", "neutral", "strong")),
        ("family", ("trend_pullback", "base_rebound")),
        ("half_pattern", ("quiet_hold", "follow_through")),
    ):
        codes[key] = (pd.Categorical(frame[key], categories=levels).codes + 1).astype(
            np.int16
        )
    for a, b in _PAIRS:
        codes[f"{a}*{b}"] = codes[a] * 6 + codes[b]
    return codes


def _fit_cells(bins, train, test, labels, weights, steps=35):
    """Stagewise shrinkage on one- and two-factor tables, fitted on completed labels only."""
    y = np.clip(labels[train], -10.0, 10.0)
    w = weights[train]
    mu = float(np.average(y, weights=w))
    resid = y - mu
    pred = np.full(test.sum(), mu)
    train_bins = {k: v[train] for k, v in bins.items()}
    denom = {
        k: np.bincount(b, weights=w, minlength=36) + 80 for k, b in train_bins.items()
    }
    fitted = []
    for _ in range(steps):
        best = None
        for key, b in train_bins.items():
            sums = np.bincount(b, weights=resid * w, minlength=36)
            improve = float(np.sum(sums * sums / denom[key]))
            if best is None or improve > best[0]:
                best = improve, key, sums
        if best is None or best[0] <= 1e-8:
            break
        _, key, sums = best
        update = 0.18 * sums / denom[key]
        resid -= update[train_bins[key]]
        pred += update[bins[key][test]]
        fitted.append(dict(feature=key, increments=update.tolist()))
    return pred, dict(intercept=mu, updates=fitted)


def _forecast(frame, bins, y, known, lookback):
    dates = pd.DatetimeIndex(frame.day)
    months = dates.to_period("M")
    sessions = dates.unique().sort_values()
    weights = 1 / frame.groupby(["code", "day"]).day.transform("size").to_numpy(
        dtype=float
    )
    scores = np.full(len(frame), np.nan)
    models = []
    for month in months.unique().sort_values():
        train = (dates < month.start_time) & (known < month.start_time) & np.isfinite(y)
        if lookback:
            previous = sessions[sessions < month.start_time]
            if len(previous):
                train &= dates >= previous[max(0, len(previous) - lookback)]
        test = months == month
        info = dict(month=str(month), samples=int(train.sum()), trained=False)
        models.append(info)
        if train.sum() < 500:
            continue
        scores[test], model = _fit_cells(bins, train, test, y, weights)
        info.update(
            trained=True, latest_label=known[train].max().isoformat(), parameters=model
        )
    return scores, models


def conditional_priorities(book, clock):
    bins = _bins(book.rows)
    at = {time: i for i, time in enumerate(clock)}
    owners = book.rows.stock.to_numpy()
    scores, training = {}, {}
    for h in (5, 10):
        cfg = OnlineConfig(label_horizon=h)
        labels = [
            auxiliary_outcome(book.series[owners[i]], sig, at, cfg)
            for i, sig in enumerate(book.original)
        ]
        y = np.array([item[0] for item in labels])
        known = pd.DatetimeIndex(item[1] for item in labels)
        for lookback in (0, 90):
            key = f"conditional_{h}_{lookback}"
            pred, models = _forecast(book.rows, bins, y, known, lookback)
            scores[key + "_any"] = pred
            scores[key + "_positive"] = np.where(pred >= 0, pred, np.nan)
            training[key] = dict(label=asdict(cfg), models=models)
    return scores, training
