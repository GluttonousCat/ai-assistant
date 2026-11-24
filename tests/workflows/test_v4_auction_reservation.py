from dataclasses import replace
from types import SimpleNamespace

import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.adaptive_tranches import AdaptiveTape
from tests.skills.quant.test_tranches import config, fixture
from workflows.quant.studies.v4_auction_reservation import planned, replay


def test_reserve_prior_close_cash_and_slots_before_pending_sales_and_refusals():
    policy = SimpleNamespace(
        entry_weights=(0.5, 0.3, 0.2), allow_add=True, exposure_cap=1, risk_multiplier=1
    )
    cfg = SimpleNamespace(base=SimpleNamespace(max_positions=3, position_weight=0.25))
    held = {"A": SimpleNamespace(add=False, sell_to=0)}
    signals = [
        (code, dict(score=rank, family="test", leg=code))
        for code, rank in (("D", 1), ("A", 9), ("C", 3), ("B", 4))
    ]
    orders = planned(signals, held, set(), cfg, policy, 17, 100)
    assert [(c, b) for c, _, b in orders] == [("B", 12.5), ("C", 4.5)]
    signals[-1][1]["evidence"] = {"half_probe": True}
    orders = planned(signals, held, set(), cfg, policy, 17, 100)
    assert [(c, b) for c, _, b in orders] == [("B", 6.25), ("C", 10.75)]


def test_reduced_opening_budget_respects_separate_holding_cap():
    stock, clock = fixture([10, 10.01, 10.02, 10.03])
    stock.signals.append(dict(stock.signals[0], i=1, leg=clock[1].isoformat()))
    normal = fixed_policy()
    plans = dict.fromkeys(clock.normalize(), normal)
    plans[clock[1].normalize()] = replace(normal, exposure_cap=0)
    ctx = SimpleNamespace(clock=clock, policies=plans)
    account = SimpleNamespace(ctx=ctx, tape=AdaptiveTape([stock], clock))
    old = replay(account, [stock], config())
    assert old["trades"][0]["reason"] == "market_exposure_trim"
    caps = dict.fromkeys(clock.normalize(), normal.exposure_cap)
    caps[clock[2].normalize()] = 0
    separate = replay(account, [stock], config(), holding_caps=caps)
    assert separate["reservations"][2]["orders"] == []
    trade, = separate["trades"]
    assert trade["reason"] == "market_exposure_trim"
    assert trade["exit_time"][:10] == str(clock[3].date())
    assert separate["equity"][1]["holding_cap"] == normal.exposure_cap


def test_shared_budget_scales_requested_tranches_and_respects_occupied_seats():
    cfg = SimpleNamespace(base=SimpleNamespace(max_positions=3, position_weight=.2))
    policy = replace(fixed_policy(), entry_weights=(.5, .3, .2), exposure_cap=.7)
    held = {"held": SimpleNamespace(add=True, sell_to=None, budget=20, entry_weights=(.5, .3, .2),
                                     buys=1, value=13)}
    signals = [(code, dict(score=priority, family="test", leg=code)) for priority, code in enumerate("DCBA")]
    signals[-2][1]["evidence"] = {"half_probe": True}
    requests = planned(signals, held, set(), cfg, policy, 40, 100, share_budget=True)
    assert [c for c, _, _ in requests] == ["held", "A", "B"]
    assert [v for _, _, v in requests] == pytest.approx([6*10/21, 10*10/21, 5*10/21])
    assert planned(signals, held, set(), cfg, policy, 100, 100, share_budget=True) == planned(
        signals, held, set(), cfg, policy, 100, 100)
    assert planned(signals, held, set(), cfg, policy, 20, 100, share_budget=True) == [("held", None, 0)]
