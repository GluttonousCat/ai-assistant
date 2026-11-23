from collections import Counter
from types import SimpleNamespace

import numpy as np
import pandas as pd

from skills.quant.prepare import MarketSeries
from skills.quant.v4_bid_curve import CURVES, DeclaredBidTape, declare_limits
from skills.quant.v4_opening_bids import price_ceiling


def test_bid_is_declared_at_close_and_original_curve_matches_legacy_tick_rounding():
    times = pd.bdate_range("2026-02-02", periods=2) + pd.Timedelta(hours=15)
    data = dict(
        adjusted_close=np.array([100.023, 450.0]),
        scale=np.array([2.0, 2.0]),
        open=np.array([42.0, 48.0]),
    )
    sig = dict(
        i=0,
        leg="t",
        stop=97.15,
        evidence=dict(opening_bid_mode="market_bid", opportunity_lane="sector"),
    )
    s = MarketSeries("x", "x", pd.NaT, times, data, [sig])
    policy = SimpleNamespace(regime="range")
    plans = {times[0].normalize(): policy}
    original = declare_limits([s], plans, CURVES[0])[0]
    expected = price_ceiling(
        data["adjusted_close"][0], sig["stop"], data["scale"][0], "market_bid", policy
    )
    assert original.signals[0]["evidence"]["declared_auction_limit"] == expected
    data["open"][1] = expected
    data["adjusted_close"][1] = 2000
    candidate = declare_limits([s], plans, CURVES[0])[0]
    assert candidate.signals == original.signals
    tape = SimpleNamespace(
        rows={},
        quotes={"x": (times, data)},
        orders=lambda *_: {1: [("x", candidate.signals[0])]},
    )
    wrapped = DeclaredBidTape(tape, 0)
    audit = Counter()
    assert not wrapped.orders([candidate], times, audit)
    assert audit["opening_bid_unfilled"] == 1
    data["open"][1] = expected - 0.01
    order = wrapped.orders([candidate], times, audit)[1][0][1]
    assert order["evidence"]["prior_close_bid"] == expected
    data["scale"][1] = 2.01
    assert not wrapped.orders([candidate], times, audit)
    assert audit["opening_bid_ex_date_cancelled"] == 1


def test_gap_lane_can_remain_uncapped_and_stricter_curves_do_not_increase_limit():
    times = pd.bdate_range("2026-02-02", periods=2) + pd.Timedelta(hours=15)
    data = dict(adjusted_close=np.array([10.0, 9.0]), scale=np.ones(2))
    s = MarketSeries(
        "x",
        "x",
        pd.NaT,
        times,
        data,
        [
            dict(
                i=0,
                stop=9.7,
                evidence=dict(opening_bid_mode="uncapped", opportunity_lane="gap"),
            )
        ],
    )
    for regime in ("trend_up", "range", "trend_down", "unknown"):
        p = {times[0].normalize(): SimpleNamespace(regime=regime)}
        assert declare_limits([s], p, CURVES[-1])[0].signals == s.signals
        caps = [
            declare_limits([s], p, c, cap_gap=True)[0].signals[0]["evidence"][
                "declared_auction_limit"
            ]
            for c in CURVES
        ]
        assert all(s.signals[0]["stop"] <= v <= caps[0] for v in caps)
