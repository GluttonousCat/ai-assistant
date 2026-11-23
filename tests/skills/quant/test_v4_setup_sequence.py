from types import SimpleNamespace

import numpy as np
import pandas as pd

from skills.quant.v4_setup_sequence import sequence_evidence


def test_first_retest_compares_only_to_earlier_sessions():
    clock = pd.bdate_range("2026-01-05 15:00", periods=20)
    stock = SimpleNamespace(
        data={
            "adjusted_close": np.full(20, 10.0),
            "adjusted_low": np.full(20, 9.8),
            "adjusted_high": np.full(20, 10.5),
        }
    )
    slots = [10, 12, 12, 14]
    rows = pd.DataFrame(
        dict(
            stock=[0] * 4,
            day=clock[slots].normalize(),
            trigger=["10", "10", "14", "10"],
        )
    )
    original = [
        dict(
            i=i,
            stop=9.5 + n * 0.05,
            family=family,
            evidence={"risk_pct": 1.5, "closing_risk_pct": 2.0},
        )
        for n, (i, family) in enumerate(
            zip(
                slots,
                ["base_rebound", "trend_pullback", "trend_pullback", "trend_pullback"],
            )
        )
    ]
    book = SimpleNamespace(rows=rows, original=original, series=[stock])
    result = sequence_evidence(book, clock)
    assert result.age.tolist() == [999, 2, 2, 2]
    assert result.first_retest.tolist() == [0, 1, 1, 0]
    assert result.higher_floor.iloc[1] > 0
    assert result.follow.iloc[1] > 0.5
    prefix = sequence_evidence(
        SimpleNamespace(rows=rows.iloc[:3], original=original[:3], series=[stock]),
        clock[:13],
    )
    pd.testing.assert_frame_equal(prefix, result.iloc[:3])
