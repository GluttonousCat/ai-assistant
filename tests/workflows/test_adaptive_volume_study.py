from types import SimpleNamespace

import pandas as pd
import pytest

from workflows.quant.studies.adaptive_volume_30f import regime_attribution


def test_pnl_attribution_uses_the_close_before_the_return_and_reconciles():
    days = pd.bdate_range("2026-01-05", periods=3)
    regimes = dict(
        zip(
            days,
            [SimpleNamespace(regime=x) for x in ("range", "trend_down", "trend_up")],
        )
    )
    equity = [
        dict(date=day.date().isoformat(), equity=nav, exposure=exposure)
        for day, nav, exposure in zip(days, (100.0, 110.0, 99.0), (0.0, 0.5, 0.1))
    ]
    groups = regime_attribution(equity, 100.0, regimes)
    assert groups["initial"]["return_contribution_pp"] == 0.0
    assert groups["range"]["return_contribution_pp"] == 10.0
    assert groups["trend_down"]["return_contribution_pp"] == -11.0
    assert "trend_up" not in groups
    assert sum(g["return_contribution_pp"] for g in groups.values()) == pytest.approx(
        -1.0
    )
