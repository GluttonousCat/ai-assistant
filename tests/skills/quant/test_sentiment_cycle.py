import numpy as np
import pandas as pd
import pytest

from skills.quant.sentiment_cycle import previous_session_sentiment, sentiment_cycle


def daily():
    days = pd.bdate_range("2026-01-05", periods=8)
    return pd.DataFrame({
        "trade_date": days, "previous_trade_date": days.to_series().shift().to_numpy(),
        "universe_count": 200, "observed_count": 200, "history_count": 200,
        "limit_up_count": 10, "limit_down_count": 12,
        "high_face_count": 0, "hs300_return": 0.,
    })


def test_reference_thresholds_and_systemic_veto():
    frame = daily()
    frame.loc[1:3, "limit_down_count"] = 13
    frame.loc[1:3, "high_face_count"] = [7, 8, 15]
    frame.loc[3, "hs300_return"] = -0.025
    scores = sentiment_cycle(frame)
    assert scores.sentiment_score.iloc[:4].tolist() == [10, 10, 6, 0]
    assert scores.sentiment_state.iloc[:4].tolist() == ["euphoric", "euphoric", "neutral", "panic"]
    assert scores.risk_off.iloc[:4].tolist() == [False, False, False, True]
    # Panic via breadth alone does not trigger the upstream systemic veto.
    frame.loc[3, "hs300_return"] = 0.
    assert not sentiment_cycle(frame).risk_off.iloc[3]


def test_zero_up_events_follow_reference_and_invalid_counts_stay_unknown():
    frame = daily()
    frame.loc[0:1, "limit_up_count"] = 0
    frame.loc[0:1, "limit_down_count"] = 100
    frame.loc[2, "high_face_count"] = -1
    frame.loc[3, "observed_count"] = np.nan
    out = sentiment_cycle(frame)
    assert not out.drop_trigger.iloc[0] and out.sentiment_score.iloc[1] == 10
    assert out.sentiment_state.iloc[2:4].tolist() == ["unknown", "unknown"]
    assert pd.isna(out.risk_off.iloc[3])


def test_coverage_gate_with_partial_tape_and_independent_index_shock():
    frame = daily()
    frame.loc[1, "history_count"] = 189
    frame.loc[2, "hs300_return"] = np.nan
    frame.loc[4, "observed_count"] = 189
    frame.loc[4, "hs300_return"] = -0.03
    frame.loc[7, ["universe_count", "observed_count", "history_count"]] = 100
    out = sentiment_cycle(frame)
    assert out.sentiment_score.iloc[[1, 2, 4, 7]].isna().all()
    assert out.risk_off.iloc[4]
    frame["listing_reference_count"] = 220
    assert sentiment_cycle(frame).sentiment_score.isna().all()


def test_missing_session_does_not_join_stale_stress_or_return_to_signals():
    frame = daily()
    frame.loc[:, "limit_down_count"] = 15
    dropped = frame.drop(index=3)
    scores = sentiment_cycle(dropped)
    assert pd.isna(scores.set_index("trade_date").loc[frame.trade_date.iloc[4], "persistent_drop"])
    aligned = previous_session_sentiment(scores, frame.trade_date)
    assert aligned.sentiment_state.iloc[4] == "unknown" and pd.isna(aligned.risk_off.iloc[4])
    assert aligned.sentiment_date.iloc[4] == frame.trade_date.iloc[3]
    full = previous_session_sentiment(sentiment_cycle(frame), frame.trade_date)
    prefix = previous_session_sentiment(sentiment_cycle(frame.iloc[:3]), frame.trade_date.iloc[:4])
    pd.testing.assert_frame_equal(full.iloc[:4], prefix)


def test_dates_are_unique_and_causal():
    frame = daily()
    with pytest.raises(ValueError, match="Duplicate or non-causal"):
        sentiment_cycle(pd.concat([frame, frame.iloc[-1:]]))
    frame["previous_trade_date"] = frame.trade_date
    with pytest.raises(ValueError, match="non-causal"):
        sentiment_cycle(frame)
