import pandas as pd

from skills.trend.hourly_watch import watch_events


def test_watches_are_causal_and_only_the_first_test_of_a_breakout_counts():
    base = dict(open=10., close=10.2, high=10.3, low=10., atr=1., setup="",
                risk_ok=False, risk_pct=6., support=9., pullback_context=False,
                close_location=.8, effort_60f=.8, ceiling8=10.)
    samples = [
        dict(setup="reversal", risk_ok=True, effort_60f=1.2),
        dict(setup="reversal", risk_ok=True, effort_60f=1.2),
        dict(pullback_context=True, close=11., high=11.1, effort_60f=3.),
        {}, {},
        dict(pullback_context=True, close=11., high=11.1, effort_60f=3.),
        dict(open=9.8, close=9.6, low=9.5), {},
    ]
    frame = pd.DataFrame([{**base, **s} for s in samples])
    frame["bar_end"] = pd.date_range("2026-09-30 10:30", periods=len(frame), freq="h")
    events = watch_events(frame)
    assert [e["label"] for e in events] == ["低位反转", "放量突破", "首次缩量回踩守稳", "放量突破"]
    assert events[1]["risk_pct"] > 4
    for i, cutoff in enumerate(frame.bar_end):
        assert watch_events(frame.iloc[:i+1]) == [e for e in events if pd.Timestamp(e["at"]) <= cutoff]
