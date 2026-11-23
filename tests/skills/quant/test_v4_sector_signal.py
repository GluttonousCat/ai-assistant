from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from skills.quant.v4_sector_signal import sector_grid, sector_research
from skills.quant.v4_signal_search import SignalRule


def _population(days, industries, events):
    series, members, rows = [], [], []
    for j, label in enumerate(industries):
        code = str(j)
        close = 100 * np.exp(np.arange(len(days)) * (j - 2) / 100)
        data = {
            f"adjusted_{name}": close * multiplier
            for name, multiplier in (
                ("open", 0.99),
                ("close", 1),
                ("high", 1.02),
                ("low", 0.98),
            )
        }
        series.append(
            SimpleNamespace(code=code, times=days + pd.Timedelta(hours=15), data=data)
        )
        members.append(dict(ts_code=code, industry=label))
    for day, j in events:
        rows.append(
            dict(
                day=day,
                stock=j,
                code=str(j),
                trigger=str(day),
                close_location=0.8,
                effort_60f=1.15,
                compression=0.9,
            )
        )
    return SimpleNamespace(series=series, rows=pd.DataFrame(rows)), members


def test_sector_uses_all_members_and_both_return_endpoints():
    days = pd.bdate_range("2026-01-05", periods=28)
    labels = ["A"] * 6 + ["B"] * 3 + [None]
    book, members = _population(days, labels, [(days[-1], j) for j in (0, 6, 9)])
    # One constituent lacks the 5-day comparison close. It is not a zero return.
    book.series[5].data["adjusted_close"][-6] = np.nan
    scores, e = sector_research(book, members, days)
    five = [(np.exp(5 * (j - 2) / 100) - 1) * 100 for j in range(5)]
    assert e.loc[0, "sector_count5"] == 5
    assert e.loc[0, "sector_count20"] == 6
    assert e.loc[0, "sector_breadth5"] == pytest.approx(2 / 5)
    assert e.loc[0, "sector_median5"] == pytest.approx(np.median(five))
    assert e.loc[0, "peer_excess5"] == pytest.approx(five[0] - np.median(five))
    assert e.loc[0, "sector_breadth20"] == pytest.approx(3 / 6)
    assert np.isfinite(scores["sector_leadership"][0])
    assert e.loc[1, "sector_count5"] == 3
    assert np.isnan(e.loc[1, "sector_median5"])
    assert np.isnan(e.loc[2, "sector_count5"])
    assert all(np.isnan(values[1:]).all() for values in scores.values())
    assert set(scores) == {SignalRule(**r).ranking for r in sector_grid()}


def test_later_bars_cannot_change_prior_sector_evidence_and_ranks():
    days = pd.bdate_range("2026-01-05", periods=31)
    labels = ["A"] * 5 + ["B"] * 8
    events = [(days[24], 5), (days[27], 8)]
    old, members = _population(days[:28], labels, events)
    new, _ = _population(days, labels, [*events, (days[-1], 7)])
    for stock in new.series:
        for bars in stock.data.values():
            bars[28:] *= 40
    old_scores, old_e = sector_research(old, members, days[:28])
    new_scores, new_e = sector_research(new, members, days)
    pd.testing.assert_frame_equal(old_e, new_e.iloc[:2])
    for name, expected in old_scores.items():
        np.testing.assert_array_equal(expected, new_scores[name][:2])
    ref = old.series[5].data
    assert old_e.loc[0, "prior_drawdown20_pct"] == pytest.approx(
        100 * (ref["adjusted_close"][23] / max(ref["adjusted_high"][4:24]) - 1)
    )
    assert old_e.loc[0, "gap_pct"] == pytest.approx(
        100 * (ref["adjusted_open"][24] / ref["adjusted_close"][23] - 1)
    )


def test_board_subset_recalculates_industry_breadth_and_coverage():
    days = pd.bdate_range("2026-01-05", periods=26)
    labels = ["A"] * 12
    book, members = _population(days, labels, [(days[-1], 0)])
    book.series = book.series[:10]
    for stock in book.series[5:]:
        stock.data["adjusted_close"][-6] = np.nan
    _, e = sector_research(book, members, days)
    assert e.loc[0, "sector_count5"] == 5
    assert np.isnan(e.loc[0, "sector_median5"])
    assert e.loc[0, "sector_count20"] == 10
