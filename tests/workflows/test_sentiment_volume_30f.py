import pandas as pd

from skills.quant.prepare import MarketSeries
from workflows.quant.studies.sentiment_volume_30f import (
    align_sentiment,
    filter_new_entries,
)


def test_after_close_uses_same_session_only_and_never_fills_a_missing_session():
    calendar = pd.DatetimeIndex(
        ["2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18"]
    )
    scored = pd.DataFrame(
        dict(
            trade_date=calendar[[0, 1, 3]],
            sentiment_score=[10, 7, 4],
            sentiment_state=["euphoric", "neutral", "panic"],
            risk_off=[False, False, True],
        )
    )
    prior = align_sentiment(scored, calendar, "prior")
    eod = align_sentiment(scored, calendar, "after-close")
    assert prior.sentiment_score.iloc[1:3].tolist() == [10, 7]
    assert pd.isna(prior.sentiment_score.iloc[3])
    assert eod.sentiment_score.iloc[1] == 7 and pd.isna(eod.sentiment_score.iloc[2])
    assert eod.loc[calendar[3], "sentiment_date"] == calendar[3]
    assert eod.loc[calendar[3], "risk_off"]


def test_known_only_control_separates_missing_breadth_from_market_risk():
    days = pd.bdate_range("2026-03-02", periods=5)
    stock = MarketSeries(
        "000001.SZ",
        "sample",
        pd.NaT,
        days[1:] + pd.Timedelta(hours=15),
        {},
        [dict(i=i, evidence={}) for i in range(4)],
    )
    scored = pd.DataFrame(
        dict(
            sentiment_date=days[:-1],
            sentiment_score=[10, 7, 6, float("nan")],
            risk_off=pd.array([False, False, True, None], dtype="boolean"),
        ),
        index=days[1:],
    )
    result, audit = filter_new_entries([stock], scored)
    assert {k: [s["i"] for s in v[0].signals] for k, v in result.items()} == {
        "control": [0, 1, 2, 3],
        "known_only": [0, 1, 2],
        "systemic_only": [0, 1],
        "systemic_or_score_le7": [0],
    }
    assert audit == dict(
        admitted=1, additional_score_le7=1, blocked_systemic=1, unknown=1
    )
    assert (
        result["systemic_only"][0].signals[1]["evidence"]["sentiment_date"]
        == "2026-03-03"
    )
    assert all(not s["evidence"] for s in stock.signals)
