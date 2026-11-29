from copy import deepcopy
from dataclasses import replace

import pandas as pd
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.adaptive_tranches import simulate_adaptive
from tests.skills.quant.test_tranches import config, fixture
from workflows.quant.inputs.v4_context import V4Context
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import audit_ledger


@pytest.mark.parametrize(("family", "stop", "v15_fills", "wide_fills"), [
    ("base_rebound", 9.3, True, True), ("base_rebound", 9.2, True, True),
    ("base_rebound", 9.0, False, True), ("base_rebound", 8.99, False, False),
    ("trend_pullback", 9.5, True, True), ("trend_pullback", 9.499, False, True),
    ("trend_pullback", 9.4, False, True), ("trend_pullback", 9.399, False, False),
])
def test_new_full_market_distance_changes_fill_without_raising_cash_at_risk(family, stop, v15_fills, wide_fills):
    stock, clock = fixture([10., 10., 10.1, 10.2, 10.3, 10.4])
    stock.signals[0]["stop"] = stop
    stock.signals[0]["family"] = family
    policy = replace(fixed_policy(), state="full", regime="trend_up")
    ctx = V4Context(clock, dict.fromkeys(clock.normalize(), policy), frozenset())
    for cap, filled in ((None, False), (8, v15_fills), (10, wide_fills)):
        current, plan = exit_terms(ctx, "keep_tail", config(), max_entry_risk_pct=cap)
        report = simulate_adaptive([stock], clock, current.policies, plan)
        positions = report["trades"] + report["open_positions"]
        assert bool(positions) == filled
        if not positions:
            continue
        buy = positions[0]["fills"][0]
        assert 0 < buy["inventory_risk"] <= buy["risk_limit"] <= 3_500
        fields = ("open", "close", "up_limit", "down_limit", "scale")
        prices = {stock.code: pd.DataFrame({k: stock.data[k] for k in fields}, index=clock.normalize())}
        receipt = audit_ledger(report, prices, {stock.code: "主板"})
        assert receipt["entry_risk_by_family"][family]["above_four_pct"] >= 1
        report["equity"][0]["decision_policy"]["max_entry_risk_pct"] = 4
        with pytest.raises(ValueError, match="risk budget"):
            audit_ledger(report, prices, {stock.code: "主板"})


def test_new_global_distance_preserves_tighter_regime_limits_and_risk_budgets():
    clock = pd.bdate_range("2026-01-05", periods=5)
    old = {day: replace(fixed_policy(), state=state, max_entry_risk_pct=cap)
           for day, (state, cap) in zip(clock, [("full", 4), ("balanced", 3.5),
                                                ("defensive", 3), ("halt", 3), ("full", 2)], strict=True)}
    ctx = V4Context(clock, old, frozenset())
    current, plan = exit_terms(ctx, "keep_tail", config(), max_entry_risk_pct=8)
    assert [p.max_entry_risk_pct for p in current.policies.values()] == [8, 3.5, 3, 3, 2]
    assert [p.max_entry_risk_pct for p in old.values()] == [4, 3.5, 3, 3, 2]
    assert (plan.base.max_entry_risk_pct, plan.base.risk_budget_pct) == (8, .35)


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
