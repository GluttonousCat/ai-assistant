import pandas as pd
import pytest

from skills.trend.hourly_watch import watch_events
from skills.trend.release_screen import observe_prefix


def _frame(samples):
    base = dict(open=10., close=10.2, high=10.3, low=10., atr=1., setup="",
                risk_ok=False, risk_pct=6., support=9., pullback_context=False,
                close_location=.8, effort_60f=.8, ceiling8=10., floor20=9.,
                reversal_context=False, demand_60f=False)
    frame = pd.DataFrame([{**base, **s} for s in samples])
    days = pd.bdate_range("2026-06-01", periods=(len(samples) + 3) // 4)
    frame["bar_end"] = [day + pd.Timedelta(minutes=slot) for day in days
                        for slot in (630, 690, 840, 900)][:len(samples)]
    return frame


def test_watches_are_causal_and_only_the_first_test_of_a_breakout_counts():
    samples = [
        dict(setup="reversal", risk_ok=True, effort_60f=1.2),
        dict(setup="reversal", risk_ok=True, effort_60f=1.2),
        dict(pullback_context=True, close=11., high=11.1, effort_60f=3.),
        {}, {},
        dict(pullback_context=True, close=11., high=11.1, effort_60f=3.),
        dict(open=9.8, close=9.6, low=9.5), {},
    ]
    frame = _frame(samples)
    events = watch_events(frame)
    assert [e["label"] for e in events] == ["低位反转", "放量突破", "首次缩量回踩守稳", "放量突破"]
    assert events[1]["risk_pct"] > 4
    for i, cutoff in enumerate(frame.bar_end):
        assert watch_events(frame.iloc[:i+1]) == [e for e in events if pd.Timestamp(e["at"]) <= cutoff]


def test_first_breakout_after_the_ma_transition_is_visible_before_a_retest():
    breakout = dict(open=10.2, close=11., low=10.1, high=11.1, demand_60f=True, effort_60f=1.4)
    frame = _frame([dict(reversal_context=True), {}, {}, {}, breakout, breakout])
    events = watch_events(frame)
    assert len(events) == 1
    assert events[0] == dict(label="筑底后突破", at=frame.bar_end.iat[4].isoformat(),
                             level=10., volume_ratio=1.4, support_test_low=10.,
                             risk_pct=6., within_risk=False, support=9.)
    for i in range(len(frame)):
        assert watch_events(frame.iloc[:i + 1]) == (events if i >= 4 else [])
    for column, value in (("reversal_context", False), ("floor20", 10.),
                          ("demand_60f", False), ("effort_60f", 1.), ("close_location", .4)):
        assert not watch_events(frame.assign(**{column: value}))


@pytest.mark.parametrize("undercut", [False, True])
def test_restart_requires_a_quiet_test_that_remains_held(undercut):
    restart = dict(open=10., close=10.6, high=10.7, low=10., setup="pullback", effort_60f=1.2)
    frame = _frame([{}, dict(close=10., low=9.9, effort_60f=.7),
                    dict(close=10.1, low=9.8 if undercut else 9.95), restart, restart])
    events = watch_events(frame)
    if undercut:
        assert not events
    else:
        assert len(events) == 1
        assert events[0] == dict(label="缩量回调再启动", at=frame.bar_end.iat[3].isoformat(),
                                 level=9.9, volume_ratio=1.2, pullback_volume_ratio=.7,
                                 support_test_low=9.9, risk_pct=6., within_risk=False, support=9.)
        assert watch_events(frame.iloc[:3]) == []
        assert watch_events(frame.iloc[:4]) == events
        assert not watch_events(frame.assign(effort_60f=1.2))
        assert not watch_events(frame.assign(close_location=.35))
        overlap = frame.copy()
        overlap.loc[3, ["pullback_context", "effort_60f"]] = [True, 2.1]
        assert watch_events(overlap)[0]["label"] == "放量突破"


def test_risky_restart_survives_the_live_candidate_filter(monkeypatch):
    frame = _frame([{}] * 22 + [
        dict(close=10., low=9.9, effort_60f=.7),
        dict(open=10., close=10.6, high=10.7, low=10., setup="pullback", effort_60f=1.2),
    ])
    monkeypatch.setattr("skills.trend.release_screen.hourly_trend_signals", lambda *_: frame)
    prior_days = pd.DataFrame({"amount": [40_000_000.] * 20})
    result = observe_prefix(frame, prior_days, frame.bar_end.iat[-1])
    assert result["status"] == "filtered" and "score" not in result
    watch, = result["hourly_watches"]
    assert watch["label"] == "缩量回调再启动" and watch["within_risk"] is False
