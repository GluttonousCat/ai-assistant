import numpy as np
import pytest

from workflows.quant.studies.v4_exit_replay import attribution


def test_closed_open_and_partial_gains_reconcile_per_setup_and_signal_lane():
    report = dict(
        config={"base": {"initial_cash": 1000}},
        metrics={"ending_equity": 1032, "realized_pnl": 27},
        trades=[
            dict(
                family="trend_pullback",
                entry_evidence={"opportunity_lane": "sector"},
                pnl=np.float64(22),
            )
        ],
        open_positions=[
            dict(
                family="base_rebound",
                entry_evidence={"opportunity_lane": "gap"},
                partial_realized_pnl=5,
                unrealized_pnl=5,
            )
        ],
    )
    by_family = attribution(report)
    assert type(by_family["trend_pullback"]["wins"]) is int
    assert by_family["trend_pullback"]["wins"] == 1
    assert by_family["trend_pullback"]["total_pnl"] == 22
    assert by_family["base_rebound"]["open"] == 1
    assert by_family["base_rebound"]["realized"] == 5
    assert by_family["base_rebound"]["unrealized"] == 5
    assert (
        attribution(report, "opportunity_lane")["gap"]["return_contribution_pct"] == 1
    )
    report["metrics"]["realized_pnl"] = 22
    with pytest.raises(ValueError, match="realized"):
        attribution(report)
