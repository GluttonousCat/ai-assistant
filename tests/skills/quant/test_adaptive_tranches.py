from dataclasses import replace

import pandas as pd
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.adaptive_tranches import AdaptiveTape, simulate_adaptive
from skills.quant.tranche_engine import simulate
from tests.skills.quant.test_tranches import config, fixture


def run(prices, changes=None, stock_edit=None):
    stock, days = fixture(prices)
    plan = fixed_policy()
    plans = {day.normalize(): plan for day in days}
    for step, fields in (changes or {}).items():
        plans[days[step].normalize()] = replace(plan, **fields)
    if stock_edit:
        stock_edit(stock)
    return simulate_adaptive([stock], days, plans, config()), days


def test_cached_replay_requires_the_same_quote_series():
    stock, clock = fixture([10, 10.01, 10.02, 10.03])
    plans = dict.fromkeys(clock.normalize(), fixed_policy())
    tape = AdaptiveTape([stock], clock)
    empty = replace(stock, signals=[])
    assert simulate_adaptive(
        [empty], clock, plans, config(), tape=tape
    ) == simulate_adaptive([empty], clock, plans, config())
    assert simulate_adaptive(
        [stock], clock, plans, config(), tape=tape
    ) == simulate_adaptive([stock], clock, plans, config())
    with pytest.raises(ValueError, match="quotes"):
        simulate_adaptive(
            [replace(stock, data=dict(stock.data))], clock, plans, config(), tape=tape
        )


def test_star_market_requires_two_hundred_shares_for_opening_and_partial_sale():
    stock, clock = fixture([10, 10, 10, 10, 10])
    stock = replace(stock, code="688001.SH")
    cfg = config()
    plans = dict.fromkeys(clock.normalize(), fixed_policy())
    for weight in (0.003, 0.005):
        small = replace(cfg, base=replace(cfg.base, position_weight=weight))
        plans[clock[1].normalize()] = replace(fixed_policy(), exposure_cap=0.0005)
        result = simulate_adaptive([stock], clock, plans, small)
        if weight == 0.003:
            assert result["metrics"]["buy_fills"] == 0
        else:
            fills = result["trades"][0]["fills"]
            assert [f["quantity"] for f in fills] == [200, 200]


def test_fixed_execution_matches_reference_cash_and_fills_and_keeps_partial_costs():
    prices = [10, 10.1, 10.2, 10.6, 10.9, 11.1, 11.2, 11, 10.9, 10.8, 10.7]
    stock, clock = fixture(prices)
    cfg = config(entry=(0.5, 0.3, 0.2), exits=(0.5, 0.3, 0.2))
    reference = simulate([stock], clock, "swing_60f_v8", cfg)
    full, _ = run(prices)
    assert full["metrics"] == pytest.approx(reference["metrics"])
    assert [f["quantity"] for f in full["trades"][0]["fills"]] == [
        f["quantity"] for f in reference["trades"][0]["fills"]
    ]
    partial, _ = run(prices[:6])
    (open_trade,) = partial["open_positions"]
    assert open_trade["sell_legs"] and open_trade["buy_legs"] == 3
    assert partial["metrics"]["ending_equity"] == pytest.approx(
        1e6 + open_trade["partial_realized_pnl"] + open_trade["unrealized_pnl"]
    )


def test_cap_trims_held_position_next_open_and_waits_through_limit_down():
    def block(stock):
        stock.data["down_limit"][2] = stock.data["open"][2]

    report, days = run(
        [10, 10.01, 10.02, 10.03, 10.04],
        {1: dict(state="halt", exposure_cap=0, risk_multiplier=0, allow_add=False)},
        block,
    )
    (trade,) = report["trades"]
    buy, sell = trade["fills"]
    assert pd.Timestamp(buy["time"]).date() == days[1].date()
    assert pd.Timestamp(sell["time"]).date() == days[3].date()
    assert sell["reason"] == "market_exposure_trim"
    assert sell["state"] == "halt"
    assert pd.Timestamp(sell["decision_time"]) == days[1]
    assert report["execution_audit"]["exit_limit_down_deferred"] == 1


def test_partial_cap_sells_only_excess_and_keeps_original_probe_weights():
    report, _ = run(
        [10, 10.01, 10.02, 10.03, 10.04],
        {
            0: dict(entry_weights=(0.4, 0.4, 0.2)),
            1: dict(exposure_cap=0.025, risk_multiplier=0.4, allow_add=False),
        },
    )
    (position,) = report["open_positions"]
    buy, trim = position["fills"]
    assert position["entry_weights"] == (0.4, 0.4, 0.2)
    assert buy["notional"] == 40_000
    assert trim["reason"] == "market_exposure_trim"
    assert 0 < trim["quantity"] < buy["quantity"]
    assert 0.023 < report["equity"][2]["exposure"] <= 0.0251


def test_campaign_additions_freeze_entry_weights_and_profits_freeze_exit_weights():
    report, _ = run(
        [10, 10.1, 10.2, 10.6, 10.9, 11.1, 11.2, 11, 10.9, 10.8],
        {
            0: dict(entry_weights=(0.4, 0.4, 0.2)),
            3: dict(exit_weights=(0.4, 0.4, 0.2)),
        },
    )
    (trade,) = report["trades"]
    assert trade["buy_legs"] == trade["sell_legs"] == 3
    assert trade["entry_weights"] == trade["exit_weights"] == (0.4, 0.4, 0.2)
    bought = [f["quantity"] for f in trade["fills"] if f["side"] == "buy"]
    sold = [f["quantity"] for f in trade["fills"] if f["side"] == "sell"]
    assert sum(bought) == sum(sold)
    assert sum(bought) * 0.4 - 100 < sold[0] <= sum(bought) * 0.4


def test_state_change_can_protect_earlier_and_never_lowers_stop():
    report, days = run(
        [10, 10.3, 10.02, 9.95, 10.3, 10.3],
        {1: dict(protect_at_pct=2, allow_add=False)},
    )
    (trade,) = report["trades"]
    assert trade["reason"] == "protected_stop"
    assert trade["exit_stop"] >= trade["entry_price"]
    assert pd.Timestamp(trade["exit_time"]).date() == days[4].date()


def test_unknown_blocks_new_buys_without_forcing_sales_and_future_policy_is_causal():
    unknown = dict(state="unknown", risk_multiplier=0, allow_add=False)
    prices = [10, 10.15, 10.3, 10.6, 10.9, 11.1]
    blocked, _ = run(prices, {0: unknown})
    assert blocked["metrics"]["buy_fills"] == 0
    unchanged, _ = run(prices)
    changed, _ = run(prices, {2: unknown})
    assert changed["equity"][:2] == unchanged["equity"][:2]
    bought = [f for f in changed["open_positions"][0]["fills"] if f["side"] == "buy"]
    assert len(bought) == 2 and bought[1]["reason"] == "confirmed_add"
    assert changed["execution_audit"].get("market_trim_orders", 0) == 0


def test_trim_can_only_rebuild_on_a_fresh_confirmation_with_remaining_stages():
    report, days = run(
        [10, 10.1, 10.12, 10.2, 10.22, 10.25, 10.28, 10.3],
        {1: dict(exposure_cap=0.025, risk_multiplier=0.4, allow_add=False)},
    )
    (position,) = report["open_positions"]
    fills = position["fills"]
    assert [f["reason"] for f in fills] == [
        "probe",
        "market_exposure_trim",
        "confirmed_add",
        "confirmed_add",
    ]
    assert pd.Timestamp(fills[1]["time"]).date() == days[2].date()
    assert pd.Timestamp(fills[2]["decision_time"]) == days[2]
    assert pd.Timestamp(fills[2]["time"]).date() == days[3].date()
    assert report["execution_audit"]["confirmed_add_after_trim"] == 1
    assert position["buy_legs"] == 3


def test_exit_capacity_uses_prior_volume_and_keeps_unfilled_remainder():
    def throttle(stock):
        stock.data["volume"][1] = 30_000

    report, _ = run([10, 10, 10, 10], {1: dict(exposure_cap=0)}, throttle)
    (trade,) = report["trades"]
    probe, first, last = trade["fills"]
    assert first["quantity"] == 300
    assert last["quantity"] == probe["quantity"] - 300
    assert first["decision_time"] == last["decision_time"]
    assert report["execution_audit"]["exit_participation_deferred"] == 1


def test_simultaneous_probes_share_the_same_cash_cap_and_fees_reconcile():
    stock, days = fixture([10, 10, 10])
    other = replace(
        stock, code="600001.SH", signals=[{**stock.signals[0], "score": 50}]
    )
    cfg = config()
    cfg = replace(cfg, base=replace(cfg.base, max_positions=2, minimum_commission=5))
    plan = replace(fixed_policy(), exposure_cap=0.06)
    plans = dict.fromkeys(days.normalize(), plan)
    report = simulate_adaptive([other, stock], days, plans, cfg)
    positions = sorted(report["open_positions"], key=lambda p: p["ts_code"])
    higher, lower = positions
    assert higher["entry_notional"] > lower["entry_notional"] > 0
    assert max(r["exposure"] for r in report["equity"]) <= 0.06
    assert all(
        p["fills"][0]["inventory_risk"] <= p["fills"][0]["risk_limit"]
        for p in positions
    )
    assert report["metrics"]["total_fees"] == 10
    assert report["metrics"]["ending_equity"] == pytest.approx(999990)


def test_split_keeps_economic_inventory_and_stop_units_consistent():
    prices = [10, 10.1, 10.2, 10.6, 10.9, 11.1, 11.2, 11, 10.9, 10.8]

    def split(stock):
        stock.data["scale"][3:] = 2
        for field in ("open", "high", "low", "close", "up_limit", "down_limit"):
            stock.data[field][3:] /= 2

    report, _ = run(prices, stock_edit=split)
    baseline, _ = run(prices)
    (trade,) = report["trades"]
    assert report["metrics"]["ending_equity"] == pytest.approx(
        baseline["metrics"]["ending_equity"], abs=100
    )
    assert trade["buy_legs"] == trade["sell_legs"] == 3
    assert trade["pnl"] == pytest.approx(report["metrics"]["ending_equity"] - 1e6)
