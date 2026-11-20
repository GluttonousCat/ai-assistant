"""Daily L1 sentiment for the historical Shanghai/Shenzhen traded-stock universe.

Rule reference: https://github.com/314405571-star/a-share-sentiment-cycle
(src/indicators.py and EmotionEngine._l1 in src/sentiment.py). The two
limit_* inputs are the reference's 9.5% moves with a low-turnover up-seal
exclusion. They are not exchange price-limit counts. Coverage gates are local.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


_COUNTS = (
    "universe_count", "observed_count", "history_count", "limit_up_count",
    "limit_down_count", "high_face_count",
)
_MIN_COVERAGE = 0.95


def _dates(values, *, allow_missing=False):
    days = pd.DatetimeIndex(pd.to_datetime(values))
    if days.tz is not None:
        days = days.tz_convert("Asia/Shanghai").tz_localize(None)
    if (not allow_missing and days.hasnans) or not days.equals(days.normalize()):
        raise ValueError("Expected trading dates at midnight")
    return days


def sentiment_cycle(daily: pd.DataFrame) -> pd.DataFrame:
    """Score closed sessions. A missing previous session breaks ratio persistence."""
    frame = daily.copy()
    frame["trade_date"] = _dates(frame.trade_date)
    frame["previous_trade_date"] = _dates(frame.previous_trade_date, allow_missing=True)
    frame = frame.set_index("trade_date").sort_index()
    if (not frame.index.is_unique
            or (frame.previous_trade_date >= frame.index).any()):
        raise ValueError("Duplicate or non-causal sentiment date")
    columns = list(_COUNTS)
    counts = frame[columns].apply(pd.to_numeric, errors="coerce")
    valid = np.isfinite(counts) & counts.ge(0) & counts.eq(counts.round())
    total, observed, history, up, down, faces = (counts[c] for c in columns)
    frame["classification_coverage"] = observed / total.where(total.gt(0))
    frame["history_coverage"] = history / total.where(total.gt(0))
    # An incomplete tape can have 100% classification coverage on the surviving rows.
    expected = total.where(total.gt(0)).shift().rolling(20, min_periods=5).median()
    tape_ok = expected.isna() | total.ge(_MIN_COVERAGE * expected)
    if "listing_reference_count" in frame:
        listed = pd.to_numeric(frame.listing_reference_count, errors="coerce")
        tape_ok &= np.isfinite(listed) & listed.gt(0) & total.ge(_MIN_COVERAGE * listed)
    breadth_ok = (valid[["universe_count", "observed_count", "limit_up_count",
                        "limit_down_count"]].all(axis=1) & tape_ok & observed.le(total)
                  & (up + down).le(observed)
                  & frame.classification_coverage.ge(_MIN_COVERAGE))
    history_ok = (valid[["history_count", "high_face_count"]].all(axis=1)
                  & history.le(total) & faces.le(history)
                  & frame.history_coverage.ge(_MIN_COVERAGE))
    # The upstream ratio condition explicitly requires at least one up event.
    trigger = (up.gt(0) & (5 * down > 6 * up)).astype("boolean").where(breadth_ok)
    yesterday = frame.previous_trade_date.map(trigger).astype("boolean")
    persistent = trigger & yesterday
    daily_return = pd.to_numeric(frame.hs300_return, errors="coerce")
    systemic = daily_return.le(-0.025).astype("boolean").where(np.isfinite(daily_return))
    complete = breadth_ok & history_ok & systemic.notna() & persistent.notna()
    penalty = np.select([faces.ge(15), faces.ge(8)], [3, 1], default=0)
    score = 10 - 4 * systemic.astype("Float64") - 3 * persistent.astype("Float64") - penalty
    frame["drop_trigger"] = trigger
    frame["persistent_drop"] = persistent
    frame["systemic_risk"] = systemic
    frame["sentiment_score"] = score.where(complete)
    frame["sentiment_state"] = pd.cut(
        frame.sentiment_score.astype(float), [-np.inf, 4, 7, np.inf],
        labels=["panic", "neutral", "euphoric"],
    ).astype("object").fillna("unknown")
    # A known index shock can veto even if another component is unavailable.
    frame["risk_off"] = systemic.where(complete | systemic.fillna(False))
    return frame.reset_index()


def previous_session_sentiment(scored: pd.DataFrame, trading_days) -> pd.DataFrame:
    """Align each signal day to the exact preceding session in an exchange calendar."""
    days = _dates(trading_days)
    if not days.is_unique or not days.is_monotonic_increasing:
        raise ValueError("Expected unique chronological trading days")
    calendar = pd.DataFrame({"trade_date": days})
    calendar["sentiment_date"] = calendar.trade_date.shift()
    metrics = scored[["trade_date", "sentiment_score", "sentiment_state", "risk_off"]].copy()
    metrics["sentiment_date"] = _dates(metrics.pop("trade_date"))
    merged = calendar.merge(metrics, on="sentiment_date", how="left", validate="one_to_one")
    merged["sentiment_state"] = merged.sentiment_state.fillna("unknown")
    merged["risk_off"] = merged.risk_off.astype("boolean")
    return merged
