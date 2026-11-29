import pandas as pd
import pytest

from skills.trend.hourly_watch import watch_events
from skills.trend.release_screen import chart, observe_prefix
from skills.trend.resonance import entry_risk_limit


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
                             risk_pct=6., within_risk=False, support=9., max_entry_risk_pct=4.)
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
                                 support_test_low=9.9, risk_pct=6., within_risk=False, support=9., max_entry_risk_pct=4.)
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
    monkeypatch.setattr("skills.trend.release_screen.hourly_trend_signals", lambda *_, **kwargs: frame)
    prior_days = pd.DataFrame({"amount": [40_000_000.] * 20})
    result = observe_prefix(frame, prior_days, frame.bar_end.iat[-1])
    assert result["status"] == "filtered" and "score" not in result
    watch, = result["hourly_watches"]
    assert watch["label"] == "缩量回调再启动" and watch["within_risk"] is False


@pytest.mark.parametrize(("release", "risk", "accepted"), [
    ("v1.4", 4., True), ("v1.4", 6., False),
    ("v1.5", 6., True), ("v1.5", 8., True), ("v1.5", 8.01, False), ("v1.6", 8., True),
])
def test_hourly_scan_and_chart_use_the_snapshot_risk_limit(monkeypatch, release, risk, accepted):
    frame = _frame([{}] * 23 + [dict(open=99., high=101., low=98., close=100.,
                                     support=100. - risk, risk_pct=risk,
                                     setup="reversal", effort_60f=1.25)])
    frame["amount"], frame["volume"] = 40_000_000., 100.
    config = dict(selection_mode="resonance", release_label=release)
    caps = []

    def features(*args, max_entry_risk_pct):
        caps.append(max_entry_risk_pct)
        return frame.assign(risk_ok=frame.risk_pct.le(max_entry_risk_pct))

    monkeypatch.setattr("skills.trend.release_screen.hourly_trend_signals", features)
    cutoff = frame.bar_end.iat[-1]
    observed = observe_prefix(frame, frame, cutoff, max_entry_risk_pct=entry_risk_limit(config))
    replayed = chart(frame, "000001.SZ", cutoff, "60F", config, None)["data"][-1]
    assert (observed["status"] == "candidate") == accepted
    assert bool(replayed["replay_watch"]) == accepted
    assert caps == ([8., 8.] if release in {"v1.5", "v1.6"} else [4., 4.])


def test_breakout_and_its_first_retest_inherit_the_pullback_ceiling():
    breakout = dict(pullback_context=True, close=11., high=11.1, effort_60f=3.)
    frame = _frame([breakout, {}]).assign(risk_pct=[5., 5.01], risk_ok=True)
    events = watch_events(frame, max_entry_risk_pct=8.)
    assert [(e["label"], e["max_entry_risk_pct"], e["within_risk"]) for e in events] == [
        ("放量突破", 5., True), ("首次缩量回踩守稳", 5., False),
    ]


def test_trigger_within_five_cannot_be_a_pullback_candidate_after_the_price_runs_up(monkeypatch):
    trigger = dict(open=99., high=101., low=98., close=100., support=95., risk_pct=5.,
                   risk_ok=True, setup="pullback", effort_60f=1.25)
    later = dict(open=100., low=99., high=102., close=101.)
    frame = _frame([{}] * 25 + [trigger, later]).assign(amount=40_000_000., volume=100.)
    monkeypatch.setattr("skills.trend.release_screen.hourly_trend_signals", lambda bars, *_, **kwargs: bars)
    first = frame.iloc[:-1]
    assert observe_prefix(first, first, first.bar_end.iat[-1], max_entry_risk_pct=8.)["status"] == "candidate"
    result = observe_prefix(frame, frame, frame.bar_end.iat[-1], max_entry_risk_pct=8.)
    assert result["status"] == "filtered"
