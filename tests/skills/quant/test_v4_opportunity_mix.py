from skills.quant.v4_opportunity_mix import Mix, mixed_signals, mix_grid
from tests.skills.quant.test_v4_signal_search import event, stock


def test_overlapping_stock_is_one_order_with_one_stop_and_known_price_policy():
    a, b = stock("A", []), stock("B", [])
    early, late = event(0, 10), event(0, 14)
    late["stop"] = 8.3
    date = a.times[0].normalize()
    lanes = {
        "sector": [(date, "A", 0, early), (date, "B", 1, late)],
        "gap": [(date, "A", 0, late)],
    }
    orders = mixed_signals(
        [a, b], lanes, Mix(("sector", "gap"), "sector_only", "agreement")
    )
    first = orders[0].signals[0]
    assert len(orders[0].signals) == 1
    assert first["stop"] == early["stop"]
    assert first["evidence"]["opening_bid_mode"] == "market_bid"
    assert first["evidence"]["confirming_lanes"] == ["sector", "gap"]
    assert first["score"] > orders[1].signals[0]["score"]
    assert not a.signals and "opening_bid_mode" not in early["evidence"]
    assert len(mix_grid()) == len(set(mix_grid()))
