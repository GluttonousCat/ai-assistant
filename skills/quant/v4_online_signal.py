"""Monthly absolute-return estimates from completed stock-level auxiliary outcomes."""

from dataclasses import asdict

import numpy as np
import pandas as pd

from skills.quant.online_priority import OnlineConfig, auxiliary_outcome
from skills.quant.v4_signal_search import SignalRule


_FIELDS = (
    "rs5",
    "rs20",
    "trend_efficiency8",
    "close_location",
    "compression",
    "effort_60f",
    "effort_first_30f",
    "effort_second_30f",
    "body_atr",
    "ma21_slope_atr",
    "ma_gap_atr",
    "closing_risk_pct",
    "high20_gap_pct",
    "atr_pct",
    "prior_amount20",
)
_FLOORS = {"any": None, "positive": 0.0, "half_point": 0.5}
_HORIZONS = (5, 10)


def online_rules():
    rules = [SignalRule()]
    for horizon in _HORIZONS:
        for threshold in _FLOORS:
            ranking = f"online_{horizon}_{threshold}"
            for gate in ("v2", "v4"):
                for source in ("native", "staircase", "spring", "combined"):
                    rules.append(SignalRule(source, gate, ranking))
                for family in ("trend_pullback", "base_rebound"):
                    rules.append(SignalRule("combined", gate, ranking, family=family))
                for slots in (2, 5):
                    rules.append(
                        SignalRule("combined", gate, ranking, daily_limit=slots)
                    )
    return rules


def _design(frame):
    ranked = (
        frame[list(_FIELDS)]
        .apply(pd.to_numeric)
        .groupby(frame.day, sort=False)
        .rank(pct=True)
        - 0.5
    )
    ranked["pullback"] = frame.family.eq("trend_pullback").astype(float)
    ranked["quiet_hold"] = frame.half_pattern.eq("quiet_hold").astype(float)
    ranked["prior_index_weak"] = frame.market.eq("weak").astype(float)
    ranked["relative_turn"] = ranked.rs5 * ranked.rs20
    ranked["volume_response"] = ranked.effort_60f * ranked.close_location
    ranked["pullback_leadership"] = ranked.pullback * ranked.rs20
    return ranked


def _fit_prior_months(x, days, y, known, cfg):
    """Unresolved or future labels cannot affect training, or eligibility to score."""
    month_of = days.to_period("M")
    arr = x.to_numpy(dtype=float)
    finite = np.isfinite(arr).all(axis=1)
    prediction = np.full(len(arr), np.nan)
    models = []
    for month in month_of.unique().sort_values():
        train = (
            finite
            & (days < month.start_time)
            & (known < month.start_time)
            & np.isfinite(y)
        )
        predict = finite & (month_of == month)
        info = dict(month=str(month), samples=int(train.sum()), trained=False)
        models.append(info)
        if train.sum() < cfg.min_samples:
            continue
        a = arr[train]
        mean = a.mean(axis=0)
        std = a.std(axis=0)
        std[std < 1e-8] = 1
        a = np.column_stack([np.ones(len(a)), np.clip((a - mean) / std, -5.0, 5.0)])
        penalty = np.diag([0.0, *([cfg.penalty] * arr.shape[1])])
        beta = np.linalg.solve(a.T @ a + penalty, a.T @ np.clip(y[train], -10.0, 10.0))
        prediction[predict] = (
            beta[0] + np.clip((arr[predict] - mean) / std, -5.0, 5.0) @ beta[1:]
        )
        info.update(
            trained=True,
            latest_known=str(known[train].max()),
            intercept=float(beta[0]),
            coefficients=dict(zip(x.columns, beta[1:].tolist())),
            mean=mean.tolist(),
            std=std.tolist(),
            scored=int(predict.sum()),
        )
    return prediction, models


def train_priorities(book, clock):
    frame = book.rows
    x = _design(frame)
    days = pd.DatetimeIndex(frame.day)
    at = {time: index for index, time in enumerate(clock)}
    owners = frame.stock.to_numpy()
    scores, training = {}, {}
    for horizon in _HORIZONS:
        cfg = OnlineConfig(label_horizon=horizon)
        labels = [
            auxiliary_outcome(book.series[owners[i]], signal, at, cfg)
            for i, signal in enumerate(book.original)
        ]
        returns = np.array([row[0] for row in labels])
        known = pd.DatetimeIndex(row[1] for row in labels)
        predicted, models = _fit_prior_months(x, days, returns, known, cfg)
        training[str(horizon)] = dict(
            config=asdict(cfg), models=models, labeled=int(np.isfinite(returns).sum())
        )
        for name, floor in _FLOORS.items():
            values = (
                predicted
                if floor is None
                else np.where(predicted >= floor, predicted, np.nan)
            )
            scores[f"online_{horizon}_{name}"] = values
    return scores, training
