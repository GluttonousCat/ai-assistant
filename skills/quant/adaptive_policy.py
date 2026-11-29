"""Research policies for daily gross exposure and staged 60F campaigns."""

from dataclasses import dataclass, replace
import math

import numpy as np
import pandas as pd


_532 = (0.5, 0.3, 0.2)
_442 = (0.4, 0.4, 0.2)


@dataclass(frozen=True)
class SessionPolicy:
    state: str
    exposure_cap: float
    risk_multiplier: float
    allow_add: bool
    entry_weights: tuple[float, float, float]
    exit_weights: tuple[float, float, float]
    take_profit_pct: tuple[float, float]
    protect_at_pct: float
    max_entry_risk_pct: float
    regime: str = "unknown"
    observed_date: str | None = None

    def __post_init__(self):
        if not (0 <= self.exposure_cap <= 1 and 0 <= self.risk_multiplier <= 1):
            raise ValueError("Exposure and risk multipliers must be fractions")
        if type(self.allow_add) is not bool or not 0 < self.max_entry_risk_pct <= 10:
            raise ValueError("Invalid add permission or entry risk ceiling")
        for weights in (self.entry_weights, self.exit_weights):
            if (
                len(weights) != 3
                or not all(0 < x < 1 for x in weights)
                or not math.isclose(sum(weights), 1.0, rel_tol=0, abs_tol=1e-10)
            ):
                raise ValueError("Expected three positive weights summing to one")
        targets = self.take_profit_pct
        if (
            len(targets) != 2
            or not 0 < targets[0] < targets[1] < math.inf
            or not 0 < self.protect_at_pct < math.inf
        ):
            raise ValueError("Invalid profit or protection thresholds")


def fixed_policy() -> SessionPolicy:
    """Fixed 532/532 control with the existing 4% entry-distance ceiling."""
    return SessionPolicy("fixed", 1.0, 1.0, True, _532, _532, (5.0, 8.0), 5.0, 4.0)


# Exposure is a portfolio fraction. Distances and profit levels are percentage points.
_FULL = SessionPolicy("full", 0.90, 1.0, True, _532, _442, (6.0, 10.0), 4.0, 4.0)
_BALANCED = SessionPolicy(
    "balanced", 0.55, 0.70, True, _442, _532, (4.0, 7.0), 3.0, 3.5
)
_DEFENSIVE = SessionPolicy(
    "defensive", 0.25, 0.35, False, _442, _532, (3.0, 5.0), 2.0, 3.0
)
_PROTECT = replace(_DEFENSIVE, state="protect", exposure_cap=0.15, risk_multiplier=0.0)
_HALT = replace(_PROTECT, state="halt", exposure_cap=0.0)
_UNKNOWN = replace(
    fixed_policy(), state="unknown", risk_multiplier=0.0, allow_add=False
)


def _dates(values):
    days = pd.DatetimeIndex(pd.to_datetime(values))
    if days.tz is not None:
        days = days.tz_convert("Asia/Shanghai").tz_localize(None)
    if not days.equals(days.normalize()):
        raise ValueError("Expected exchange dates at midnight")
    return days


def _index_regimes(market, days, version):
    if "ts_code" in market:
        market = market.loc[market.ts_code.eq("000300.SH")]
    close = pd.Series(
        pd.to_numeric(market.close, errors="coerce").to_numpy(
            dtype=float, na_value=np.nan
        ),
        index=_dates(market.trade_date),
    ).sort_index()
    if close.index.has_duplicates or close.index.hasnans:
        raise ValueError("Invalid benchmark dates")
    # Keep pre-calendar warm-up. Interior gaps invalidate the affected windows.
    index = close.index[close.index < days[0]].append(days)
    close = close.where(np.isfinite(close) & close.gt(0)).reindex(index)
    average = close.rolling(21).mean()
    slope = average.diff(4)
    eps = 1e-8 * close
    above = (close > average + eps) & (slope > eps)
    below = (close < average - eps) & (slope < -eps)
    valid = average.notna() & slope.notna()
    if version == "v3":
        values = np.select(
            [~valid, above, below], ["unknown", "strong", "weak"], default="neutral"
        )
    else:
        length = close.diff().abs().rolling(10).sum()
        efficiency = (close.diff(10) / length.where(length.gt(0))).where(
            length.ne(0), 0.0
        )
        values = np.select(
            [
                ~valid | efficiency.isna(),
                above & efficiency.ge(0.35),
                below & efficiency.le(-0.35),
            ],
            ["unknown", "trend_up", "trend_down"],
            default="range",
        )
    return pd.Series(values, index=index)


def _policy(regime, score, shock):
    if pd.notna(shock) and not isinstance(shock, (bool, np.bool_)):
        raise ValueError("Expected a boolean systemic risk flag")
    if pd.notna(shock) and shock:
        return _HALT
    if pd.isna(score) or pd.isna(shock) or regime == "unknown":
        return _UNKNOWN
    if not np.isfinite(score) or not 0 <= score <= 10:
        raise ValueError("Invalid sentiment score")
    weak = regime in ("weak", "trend_down")
    strong = regime in ("strong", "trend_up")
    if score <= 4 or (weak and score <= 7):
        return _PROTECT
    if weak or (not strong and score <= 7):
        return _DEFENSIVE
    if strong and score > 7:
        return _FULL
    return _BALANCED


def _context_policy(regime, cycle_score, shock):
    """Use the cycle to size new risk; the observed index regime governs existing positions."""
    if pd.isna(cycle_score):
        return _policy(regime, np.nan, shock)
    base = _policy(regime, 10.0, shock)
    weight = _DEFENSIVE.risk_multiplier if cycle_score <= 4 else (
        _BALANCED.risk_multiplier if cycle_score <= 7 else 1.0
    )
    return replace(base, risk_multiplier=base.risk_multiplier * weight)


def session_policies(market, aligned_sentiment, calendar, version, timing="prior", *, sentiment_context=False):
    """Map decision dates to plans. Both inputs use the very same observed close.

    A plan dated D governs the next open. 'prior' uses D-1 and can already
    be observed during D. 'after-close' requires final D closes and breadth.
    """
    if version not in ("v3", "v4") or timing not in ("prior", "after-close"):
        raise ValueError("Unknown adaptive policy version or input timing")
    days = _dates(calendar)
    if (
        days.empty
        or days.has_duplicates
        or days.hasnans
        or not days.is_monotonic_increasing
    ):
        raise ValueError("Expected a complete chronological exchange calendar")
    evidence = aligned_sentiment.copy()
    evidence.index = _dates(evidence.index)
    if evidence.index.has_duplicates or evidence.index.hasnans:
        raise ValueError("Invalid sentiment dates")
    evidence = evidence.reindex(days)
    expected = pd.Series(days, index=days)
    if timing == "prior":
        expected = expected.shift()
    observed = _dates(evidence.sentiment_date)
    if ((~observed.isna()) & (observed != expected.to_numpy())).any():
        raise ValueError("Sentiment mapped to the wrong exchange session")
    if (
        observed.isna() & evidence[["risk_off", "sentiment_score"]].notna().any(axis=1)
    ).any():
        raise ValueError("Undated sentiment evidence")
    regime_at_close = _index_regimes(market, days, version)
    regime = expected.map(regime_at_close).fillna("unknown")
    if sentiment_context:
        scores = evidence.sentiment_score
        if (scores.notna() & ~scores.between(0, 10)).any():
            raise ValueError("Invalid sentiment score")
        cycle = scores.rolling(5, min_periods=5).median()
    result = {}
    for day, row in evidence.iterrows():
        if sentiment_context:
            policy = _context_policy(regime.at[day], cycle.at[day], row.risk_off)
        else:
            policy = _policy(regime.at[day], row.sentiment_score, row.risk_off)
        reference = expected.at[day]
        result[day] = replace(
            policy,
            regime=regime.at[day],
            observed_date=None if pd.isna(reference) else reference.date().isoformat(),
        )
    return result
