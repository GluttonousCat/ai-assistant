from copy import deepcopy

import pytest

from core.local_state import write_json
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.support_release import audited_account, validate_target, verify_configuration


def test_position_limit_changes_without_changing_risk_budget_or_signal_pool():
    prior = dict(config={"base": dict(position_weight=.15, max_entry_risk_pct=8, risk_budget_pct=.35)},
                 swing_exit=dict(name_cap=.15, early_add=False), execution_audit={"signals": 120})
    candidate = deepcopy(prior)
    candidate["swing_exit"]["name_cap"] = candidate["config"]["base"]["position_weight"] = .2
    verify_configuration(candidate, prior)
    for group, key, value in (("base", "risk_budget_pct", .45), ("base", "position_weight", .15),
                              ("swing_exit", "early_add", True), ("execution_audit", "signals", 119)):
        bad = deepcopy(candidate)
        (bad["config"]["base"] if group == "base" else bad[group])[key] = value
        with pytest.raises(ValueError, match="configuration"):
            verify_configuration(bad, prior)


def test_release_requires_combined_net_excess_and_both_drawdowns():
    validate_target(10., 5., 3.0, 3.5)
    for values in ((9.999, -10, 2, 3), (10, 6, 2, 3), (12, 5, 3.51, 3), (11, 5, 3, 3.51),
                   (float("nan"), -10, 0, 0)):
        with pytest.raises(ValueError, match="target"):
            validate_target(*values)


def test_audited_account_rejects_fee_mismatch_or_changed_artifact(tmp_path):
    path = tmp_path / "portfolio_full.json"
    report = dict(trades=[{"fills": [{"fee": 5.}]}], open_positions=[], equity=[{"date": "2026-01-05"}],
                  metrics=dict(closed_trades=1, total_return_pct=0., total_fees=0., ending_equity=100.,
                               buy_fills=1, sell_fills=0))
    write_json(path, report)
    write_json(tmp_path / "ledger_audit.json", {path.name: dict(report_sha256=digest(path), sessions=1, fills=1,
                                                                verified_net_pct=0., ending_nav=100.)})
    write_json(tmp_path / "hourly_drawdown.json", {path.name: dict(drawdown_pct=0., stale_position_marks=0)})
    with pytest.raises(ValueError, match="ledger disagree"):
        audited_account(path)
    report["metrics"]["total_fees"] = 5.
    write_json(path, report)
    with pytest.raises(ValueError, match="failed verification"):
        audited_account(path)
