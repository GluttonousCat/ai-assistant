from copy import deepcopy

import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.adaptive_tranches import simulate_adaptive
from tests.skills.quant.test_tranches import config, fixture
from workflows.quant.studies.v4_reserved_size_control import risk_audit


def test_all_tranches_risk_is_recomputed_and_tampered_inventory_is_rejected():
    stock, clock = fixture(
        [10, 10.1, 10.2, 10.6, 10.9, 11.1, 11.2, 11, 10.9, 10.8, 10.7]
    )
    report = simulate_adaptive(
        [stock], clock, dict.fromkeys(clock.normalize(), fixed_policy()), config()
    )
    audit = risk_audit(report, [stock])
    assert audit["buy_fills_verified"] == 3
    assert audit["maxima"]["name_weight_pct"] <= 10
    assert audit["maxima"]["inventory_risk_pct"] <= 0.35
    edited = deepcopy(report)
    edited["trades"][0]["fills"][1]["inventory_risk"] += 10
    with pytest.raises(ValueError, match="exceeds its plan"):
        risk_audit(edited, [stock])
