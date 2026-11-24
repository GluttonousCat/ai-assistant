from types import SimpleNamespace

from workflows.quant.studies.v4_auction_reservation import planned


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
