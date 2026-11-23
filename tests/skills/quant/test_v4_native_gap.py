import numpy as np
import pandas as pd
import pytest

from skills.quant.v4_native_gap import gap_scores
from tests.skills.quant.test_v4_sector_signal import _population


def test_gap_protection_and_control_use_information_through_decision_close():
    days = pd.bdate_range("2026-01-05", periods=30)
    events = [(days[-1], 0), (days[-1], 1)]
    book, members = _population(days, ["A"] * 8, events)
    book.rows = book.rows.assign(
        native_pattern=["gap_recovery", None],
        spring=[False, True],
        family="base_rebound",
        closing_risk_pct=2.0,
        effort_second_30f=1.2,
    )
    data = book.series[0].data
    p = data["adjusted_close"][-2]
    for k, m in [("open", 1.020), ("low", 1.014), ("high", 1.035), ("close", 1.03)]:
        data["adjusted_" + k][-1] = p * m
    scores, evidence = gap_scores(book, members, days)
    assert evidence.iloc[0].held_gap_fraction == pytest.approx(0.7)
    assert evidence.iloc[0].retained_gap_fraction == pytest.approx(1.5)
    assert np.isfinite(scores["gap_defended"][0]) and np.isnan(
        scores["gap_defended"][1]
    )
    assert np.isnan(scores["spring_control"][0]) and np.isfinite(
        scores["spring_control"][1]
    )
    data["adjusted_low"][-1] = p * 0.99
    scores, _ = gap_scores(book, members, days)
    assert np.isnan(scores["gap_defended"][0])
