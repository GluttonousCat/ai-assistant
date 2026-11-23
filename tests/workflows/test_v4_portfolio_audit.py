from copy import deepcopy

import pandas as pd
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.adaptive_tranches import simulate_adaptive
from tests.skills.quant.test_tranches import config, fixture
from workflows.quant.studies.v4_portfolio_audit import audit_ledger


def test_cash_and_marks_rebuild_from_the_raw_quote_tape():
    stock, clock = fixture(
        [10, 10.1, 10.2, 10.6, 10.9, 11.1, 11.2, 11, 10.9, 10.8, 10.7]
    )
    plan = config()
    report = simulate_adaptive(
        [stock], clock, dict.fromkeys(clock.normalize(), fixed_policy()), plan
    )
    fields = ("open", "close", "up_limit", "down_limit", "scale")
    prices = {
        stock.code: pd.DataFrame(
            {k: stock.data[k] for k in fields}, index=clock.normalize()
        )
    }
    boards = {stock.code: "mainboard"}
    result = audit_ledger(report, prices, boards)
    assert (
        result["fills"]
        == report["metrics"]["buy_fills"] + report["metrics"]["sell_fills"]
    )
    assert result["verified_net_pct"] == pytest.approx(
        report["metrics"]["total_return_pct"]
    )
    assert result["max_cash_or_nav_error"] < 0.01
    changed = deepcopy(report)
    changed["trades"][0]["fills"][0]["fee"] += 1
    with pytest.raises(ValueError, match="fee discrepancy"):
        audit_ledger(changed, prices, boards)
