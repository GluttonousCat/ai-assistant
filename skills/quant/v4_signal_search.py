"""Causal, close-of-session candidate selection for the V4 portfolio."""

from dataclasses import asdict, dataclass, replace
import hashlib
import json

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class SignalRule:
    source: str = "native"
    gate: str = "v2"
    ranking: str = "risk"
    family: str = "both"
    half_pattern: str = "any"
    rs5_min: float | None = None
    rs20_min: float | None = None
    rs20_max: float | None = None
    compression_max: float | None = None
    effort_min: float | None = None
    location_min: float | None = None
    amount_min: float | None = None
    daily_limit: int | None = None

    @property
    def key(self):
        content = json.dumps(asdict(self), sort_keys=True, allow_nan=False)
        return hashlib.sha256(content.encode()).hexdigest()[:16]


# Daily cross-sectional percentiles give ranks on comparable scales.
_RANKS = {
    "leadership": {"rs20": 0.50, "rs5": 0.30, "close_location": 0.20},
    "demand": {"close_location": 0.35, "effort_60f": 0.35, "rs5": 0.30},
    "quiet_strength": {
        "rs20": 0.35,
        "compression": -0.30,
        "effort_second_30f": -0.20,
        "rs5": 0.15,
    },
    "recovery": {
        "rs20": -0.40,
        "rs5": 0.30,
        "close_location": 0.20,
        "effort_60f": 0.10,
    },
    "contraction": {"compression": -0.45, "closing_risk_pct": -0.30, "rs5": 0.25},
    "liquid_strength": {"prior_amount20": 0.40, "rs20": 0.35, "rs5": 0.25},
    "smooth_trend": {
        "trend_efficiency8": 0.35,
        "ma21_slope_atr": 0.30,
        "rs20": 0.20,
        "compression": -0.15,
    },
    "elastic_retest": {
        "atr_pct": 0.35,
        "closing_risk_pct": -0.25,
        "rs20": 0.25,
        "ma_gap_atr": -0.15,
    },
    "floor_demand": {
        "high20_gap_pct": -0.35,
        "body_atr": 0.25,
        "close_location": 0.20,
        "effort_60f": 0.20,
    },
}


def signal_rules(round_number=1):
    """Return a deterministic trial grid, fixed before reading this panel's returns."""
    if round_number not in (1, 2, 3):
        raise ValueError("Unknown signal grid")
    rules = [SignalRule()]
    for gate in ("v2", "v4"):
        for source in ("native", "staircase", "spring", "combined"):
            rankings = {
                "native": (
                    "risk",
                    "leadership",
                    "demand",
                    "quiet_strength",
                    "recovery",
                ),
                "staircase": (
                    "risk",
                    "leadership",
                    "quiet_strength",
                    "liquid_strength",
                ),
                "spring": ("risk", "recovery", "demand", "contraction"),
                "combined": ("risk", "leadership", "recovery", "demand", "contraction"),
            }[source]
            rules.extend(SignalRule(source, gate, rank) for rank in rankings)
        for rank in ("risk", "demand", "leadership"):
            for pattern in ("follow_through", "quiet_hold"):
                rules.append(SignalRule("native", gate, rank, half_pattern=pattern))
        for family, rank in (
            ("base_rebound", "recovery"),
            ("trend_pullback", "leadership"),
        ):
            rules.append(SignalRule("combined", gate, rank, family=family))
        for rank in ("leadership", "quiet_strength"):
            for strength in (0.0, 5.0):
                rules.append(
                    SignalRule("combined", gate, rank, rs20_min=strength, rs5_min=0.0)
                )
        if round_number >= 2:
            for rank in ("smooth_trend", "elastic_retest", "floor_demand"):
                for source in ("native", "combined"):
                    rules.append(SignalRule(source, gate, rank))
                    rules.append(
                        SignalRule(source, gate, rank, half_pattern="quiet_hold")
                    )
            for source, rank in (
                ("native", "recovery"),
                ("staircase", "quiet_strength"),
                ("combined", "leadership"),
                ("combined", "demand"),
            ):
                for daily_limit in (2, 5):
                    for compression in (0.8, 1.0, None):
                        rules.append(
                            SignalRule(
                                source,
                                gate,
                                rank,
                                compression_max=compression,
                                daily_limit=daily_limit,
                            )
                        )
            for amount in (50e6, 200e6):
                for location in (0.7, 0.85):
                    rules.append(
                        SignalRule(
                            "combined",
                            gate,
                            "liquid_strength",
                            location_min=location,
                            amount_min=amount,
                        )
                    )
            for rs20_max in (-5.0, 0.0):
                for effort in (0.9, 1.25):
                    rules.append(
                        SignalRule(
                            "combined",
                            gate,
                            "recovery",
                            family="base_rebound",
                            rs20_max=rs20_max,
                            effort_min=effort,
                        )
                    )
        if round_number >= 3:
            for source in ("native", "staircase", "combined"):
                for medium in (0.0, 3.0, 8.0):
                    for near in (-2.0, 2.0, 5.0):
                        for rank in ("leadership", "contraction"):
                            rules.append(
                                SignalRule(
                                    source, gate, rank, rs20_min=medium, rs5_min=near
                                )
                            )
            for source in ("native", "spring", "combined"):
                for strength in (-12.0, -6.0, 0.0):
                    for near in (-2.0, 1.0):
                        for rank in ("demand", "recovery"):
                            rules.append(
                                SignalRule(
                                    source, gate, rank, rs20_max=strength, rs5_min=near
                                )
                            )
    return list(dict.fromkeys(rules))


class SignalBook:
    """Precompute decision-day ranks across the full input population once."""

    def __init__(self, series, prior_entries):
        self.series = series
        rows, self.original = [], []
        for stock_no, stock in enumerate(series):
            days = stock.times.normalize()
            for signal in stock.signals:
                evidence = signal["evidence"]
                day = days[signal["i"]]
                rows.append(
                    {
                        **evidence,
                        "stock": stock_no,
                        "code": stock.code,
                        "day": day,
                        "family": signal["family"],
                        "risk": signal["score"],
                        "v2_gate": day in prior_entries
                        and evidence["market"] in ("strong", "neutral"),
                    }
                )
                self.original.append(signal)
        if not rows:
            raise ValueError("No candidate events in the frozen stock universe")
        frame = pd.DataFrame(rows)
        self.rows = frame
        fields = sorted({name for components in _RANKS.values() for name in components})
        numeric = frame[fields].apply(pd.to_numeric, errors="coerce")
        ranks = numeric.groupby(frame.day, sort=False).rank(pct=True)
        self.scores = {"risk": frame.risk.to_numpy(dtype=float)}
        for name, components in _RANKS.items():
            score = sum(ranks[k] * weight for k, weight in components.items())
            self.scores[name] = score.to_numpy(dtype=float)

    def select(self, rule):
        f = self.rows
        if rule.source == "native":
            mask = (
                f["baseline" if rule.gate == "v2" else "native_30f"]
                .to_numpy(dtype=bool)
                .copy()
            )
        elif rule.source == "combined":
            mask = f[["native_30f", "staircase", "spring"]].any(axis=1).to_numpy()
        elif rule.source in ("staircase", "spring"):
            mask = f[rule.source].to_numpy(dtype=bool).copy()
        else:
            raise ValueError("Unknown signal source")
        if rule.gate == "v2":
            mask &= f.v2_gate.to_numpy()
        elif rule.gate != "v4":
            raise ValueError("Unknown market entry gate")
        if rule.family != "both":
            mask &= f.family.eq(rule.family).to_numpy()
        if rule.half_pattern != "any":
            mask &= f.half_pattern.eq(rule.half_pattern).to_numpy()
        for column, lower in (
            ("rs5", rule.rs5_min),
            ("rs20", rule.rs20_min),
            ("effort_60f", rule.effort_min),
            ("close_location", rule.location_min),
            ("prior_amount20", rule.amount_min),
        ):
            if lower is not None:
                mask &= f[column].ge(lower).to_numpy()
        for column, upper in (
            ("rs20", rule.rs20_max),
            ("compression", rule.compression_max),
        ):
            if upper is not None:
                mask &= f[column].le(upper).to_numpy()
        score = self.scores[rule.ranking]
        selected = f.loc[mask & np.isfinite(score), ["day", "stock", "code", "trigger"]]
        selected = selected.sort_values(
            ["day", "stock", "trigger"], kind="stable"
        ).drop_duplicates(["day", "stock"], keep="last")
        if rule.daily_limit is not None:
            selected = (
                selected.assign(rank=score[selected.index])
                .sort_values(["day", "rank", "code"], ascending=[True, False, True])
                .groupby("day", sort=False)
                .head(rule.daily_limit)
            )
        return selected.index.to_numpy(), score

    def portfolio(self, selections):
        """Use a single selection or disjoint time-scheduled selections in one cash book."""
        signals = [[] for _ in self.series]
        stock_index = self.rows.stock.to_numpy()
        for indexes, scores in selections:
            for idx in indexes:
                signals[stock_index[idx]].append(
                    {**self.original[idx], "score": float(scores[idx])}
                )
        # Inert names have no attainable position or valuation. All were ranked and filtered.
        return [
            replace(stock, signals=signals[i])
            for i, stock in enumerate(self.series)
            if signals[i]
        ]
