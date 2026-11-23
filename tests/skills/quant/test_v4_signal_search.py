from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import numpy as np

from skills.quant.online_priority import OnlineConfig
from skills.quant.prepare import MarketSeries
from skills.quant.v4_conditional_signal import _bins, _forecast
from skills.quant.v4_sector_focus import (
    confluence_priorities,
    confluence_rules,
    sector_focus_priorities,
    sector_focus_rules,
)
from skills.quant.v4_peer_follow import _discounted, _realizations
from skills.quant.v4_peer_breadth import cluster_evidence
from skills.quant.v4_online_signal import _fit_prior_months
from skills.quant.v4_signal_search import SignalBook, SignalRule, signal_rules
from workflows.quant.studies.v4_universe_search import _periods, choose_before


def event(index, hour, **changes):
    evidence = dict(
        baseline=True,
        native_30f=True,
        staircase=False,
        spring=False,
        market="neutral",
        half_pattern="quiet_hold",
        rs5=1.0,
        rs20=2.0,
        close_location=0.8,
        compression=0.9,
        closing_risk_pct=2.0,
        effort_60f=1.2,
        effort_second_30f=1.0,
        prior_amount20=1e8,
        trend_efficiency8=0.3,
        ma21_slope_atr=0.2,
        atr_pct=1.1,
        ma_gap_atr=0.5,
        high20_gap_pct=-2.0,
        body_atr=0.45,
        trigger=f"2026-01-{5 + index:02d}T{hour:02d}:00:00",
    )
    evidence.update(changes)
    return dict(
        i=index,
        family="trend_pullback",
        preferred=True,
        score=-2.0,
        stop=8.0,
        leg=evidence["trigger"],
        evidence=evidence,
    )


def stock(code, signals):
    return MarketSeries(
        code, code, pd.NaT, pd.date_range("2026-01-05 15:00", periods=4), {}, signals
    )


def orders(book, rule):
    return [
        (s.code, sig["i"], sig["leg"])
        for s in book.portfolio([book.select(rule)])
        for sig in s.signals
    ]


def test_fixed_gate_and_latest_qualified_event_are_causal_and_source_is_immutable():
    series = [
        stock(
            "A",
            [
                event(0, 10),
                event(0, 14, baseline=False, staircase=True, native_30f=False),
                event(1, 10, rs20=9.0),
            ],
        )
    ]
    prior = {pd.Timestamp("2026-01-05")}
    book = SignalBook(series, prior)
    baseline = SignalRule()
    assert orders(book, baseline) == [("A", 0, "2026-01-05T10:00:00")]
    broad = replace(baseline, source="combined", gate="v4", ranking="leadership")
    assert orders(book, broad) == [
        ("A", 0, "2026-01-05T14:00:00"),
        ("A", 1, "2026-01-06T10:00:00"),
    ]
    assert [s["score"] for s in series[0].signals] == [-2.0, -2.0, -2.0]


def test_cross_sectional_ranks_do_not_change_with_future_rows_or_stock_order():
    a = stock("A", [event(0, 10, rs20=10.0, rs5=5.0)])
    b = stock("B", [event(0, 10), event(1, 15, rs20=10000.0)])
    c = stock("C", [event(0, 10, rs20=None)])
    rule = SignalRule("native", "v4", "leadership", daily_limit=1)
    book = SignalBook([a, b, c], set())
    shorter = SignalBook([c, replace(b, signals=b.signals[:1]), a], set())
    assert (
        orders(book, rule)[0]
        == orders(shorter, rule)[0]
        == ("A", 0, "2026-01-05T10:00:00")
    )
    assert set(orders(book, replace(rule, ranking="risk", daily_limit=None))) >= {
        ("C", 0, "2026-01-05T10:00:00")
    }


def test_expanding_grid_and_selection_ignore_performance_after_cutoff():
    grids = [signal_rules(i) for i in (1, 2, 3)]
    assert all(len(set(r.key for r in grid)) == len(grid) for grid in grids)
    assert set(grids[0]) < set(grids[1]) < set(grids[2])
    clock = pd.bdate_range("2026-01-05", "2026-11-18") + pd.Timedelta(hours=15)
    boundaries = list(_periods(clock).items())
    assert [date.month for date, _ in boundaries] == [5, 7, 9, 11]
    assert all(end < str(day.date()) for day, end in boundaries)
    cutoff = boundaries[0][1]

    def trial(key, pnl, full, count):
        return dict(
            id=key,
            metrics=dict(total_return_pct=full),
            prefix={cutoff: dict(return_pct=pnl, drawdown_pct=2, closed=count)},
        )

    assert (
        choose_before(
            [trial("a", 1, 99, 20), trial("b", 2, -80, 15), trial("c", 50, 60, 1)],
            cutoff,
        )
        == "b"
    )


def test_monthly_priorities_score_current_events_without_looking_at_their_future_outcomes():
    dates = pd.DatetimeIndex(
        ["2026-01-03", "2026-01-09", "2026-01-30", "2026-02-04", "2026-03-04"]
    )
    known = pd.DatetimeIndex(
        ["2026-01-08", "2026-01-15", "2026-02-05", pd.Timestamp.max, "2026-03-18"]
    )
    x = pd.DataFrame(dict(rs5=[0.0, 1.0, 1e8, 0.1, 10.0]))
    y = np.array([1.0, 3.0, 80.0, np.nan, 999.0])
    cfg = OnlineConfig(min_samples=2)
    pred, models = _fit_prior_months(x, dates, y, known, cfg)
    revised = y.copy()
    revised[2:] = [-120.0, 900.0, -99.0]
    new, _ = _fit_prior_months(x, dates, revised, known, cfg)
    assert models[1]["samples"] == 2 and models[1]["latest_known"].startswith(
        "2026-01-15"
    )
    assert np.isfinite(pred[3]) and pred[3] == new[3]


def test_conditional_model_uses_only_mature_labels_and_close_time_cross_section():
    dates = ["2026-01-05"] * 600 + ["2026-01-29", "2026-02-05", "2026-03-05"]
    frame = pd.DataFrame(
        [event(0, 10, rs20=i % 12)["evidence"] for i in range(len(dates))]
    )
    frame["code"] = [f"S{i}" for i in range(len(frame))]
    frame["family"] = "trend_pullback"
    frame["day"] = pd.to_datetime(dates)
    bins = _bins(frame)
    for key, values in _bins(frame.iloc[:-1]).items():
        np.testing.assert_array_equal(values, bins[key][:-1])
    known = pd.DatetimeIndex(
        ["2026-01-14"] * 600 + ["2026-02-12", pd.Timestamp.max, "2026-03-10"]
    )
    y = np.linspace(-9, 9, len(frame))
    predictions, models = _forecast(frame, bins, y, known, lookback=90)
    y[-3:] = np.nan
    revised, _ = _forecast(frame, bins, y, known, lookback=90)
    assert models[1]["samples"] == 600
    assert models[1]["latest_label"][:10] == "2026-01-14"
    assert np.isfinite(predictions[-2]) and predictions[-2] == revised[-2]


def test_sector_leadership_requires_observed_breadth_and_both_relative_returns():
    days = pd.DatetimeIndex(["2026-03-09"] * 3 + ["2026-03-10"])
    f = pd.DataFrame(
        dict(
            stock=[0, 1, 2, 1],
            day=days,
            trigger=days,
            family="trend_pullback",
            compression=0.8,
            close_location=0.85,
            effort_60f=1.2,
        )
    )
    e = f[["stock", "day", "trigger"]].assign(
        sector_rank20=0.85,
        sector_rank5=0.9,
        sector_breadth20=[0.7, np.nan, 0.8, 0.95],
        sector_median20=4.0,
        sector_breadth5=0.65,
        sector_median5=3.0,
        peer_excess20=2.0,
        peer_excess5=[1.5, 0.9, -3.0, 90.0],
        daily_close_location=0.85,
        prior_drawdown20_pct=-5.0,
    )
    scores = sector_focus_priorities(f, e)
    assert {r.ranking for r in sector_focus_rules()} == set(scores)
    assert np.isfinite(scores["sector_focus_leaders_80"][0])
    assert np.isnan(scores["sector_focus_leaders_80"][1:3]).all()
    assert np.isfinite(scores["sector_focus_retest_80"][2])
    prior = sector_focus_priorities(f.iloc[:3], e.iloc[:3])
    for key, values in prior.items():
        np.testing.assert_array_equal(scores[key][:3], values)


def test_sector_outcomes_enter_history_only_after_the_legal_exit_is_observed():
    days = pd.bdate_range("2026-02-02", periods=15)
    dates = days[:9].tolist() + [days[4]]
    f = pd.DataFrame(
        dict(day=dates, code="A", sector="industry", family="spring", trigger=dates)
    )
    known = pd.DatetimeIndex(days[1:10].tolist() + [days[12]])
    values = np.linspace(0.1, 1.0, len(f))
    old = _realizations(f, values, known)
    values[-1] = -7.0
    new = _realizations(f, values, known)
    for grouped in (False, True):
        evidence = _discounted(old, f, days, 10, grouped)
        changed = _discounted(new, f, days, 10, grouped)
        pd.testing.assert_frame_equal(evidence, changed)
        assert evidence.iloc[1].isna().all() and evidence.net.iloc[-2] > 0
    copies = pd.concat([f, f.iloc[[0]]], ignore_index=True)
    duplicate = _realizations(copies, np.r_[values, values[0]], known.append(known[:1]))
    pd.testing.assert_frame_equal(duplicate, new)


def test_sector_event_rate_counts_other_traded_stocks_once_and_uses_past_normal():
    dates = pd.bdate_range("2026-03-02", periods=14)
    stocks = [
        SimpleNamespace(code=f"S{i}", times=dates, data={"volume": np.ones(len(dates))})
        for i in range(13)
    ]
    stocks[-1].data["volume"][-1] = 0
    members = [
        {"ts_code": s.code, "industry": ("large" if i < 10 else "small")}
        for i, s in enumerate(stocks)
    ]
    events = [(d, 0) for d in dates] + [(dates[-1], j) for j in (1, 1, 2, 3, 11)]
    f = pd.DataFrame(events, columns=["day", "stock"]).assign(
        family="trend_pullback", native_30f=True
    )
    history = cluster_evidence(SimpleNamespace(series=stocks, rows=f), dates, members)
    first_today = len(dates) - 1
    assert history.loc[first_today, "all_others"] == 3
    assert history.loc[first_today, "all_usual"] == 0.1
    assert history.loc[first_today, "all_rate"] == (3 + 10 * 0.1) / (9 + 10)
    assert history.loc[first_today, "all_outside"] == 0.5
    assert np.isnan(history.loc[len(events) - 1, "all_rate"])


def test_sector_confluence_requires_both_components_on_the_decision_date():
    dates = pd.to_datetime(["2026-04-01"] * 3 + ["2026-04-02"])
    book = SimpleNamespace(rows=pd.DataFrame({"day": dates}))
    shape = np.array([3.0, 9.0, 1.0, 100.0])
    memory = np.array([2.0, np.nan, 3.0, 0.0])
    prices = {
        k: shape
        for k in (
            "sector_leadership",
            "sector_rotation",
            "sector_focus_retest_80",
            "sector_focus_quiet_leader_80",
        )
    }
    histories = {k: memory for k in ("peer_10_10_relative", "peer_10_10_confirmed")}
    scores = confluence_priorities(book, prices, histories)
    assert {r.ranking for r in confluence_rules()} == set(scores)
    np.testing.assert_allclose(
        scores["confluence_sector_leadership_peer_10_10_relative_40"],
        [0.7, np.nan, 0.8, 1.0],
    )
