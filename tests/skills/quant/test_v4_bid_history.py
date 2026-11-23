from types import SimpleNamespace

import numpy as np
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.v4_bid_history import history_estimate


def test_future_opening_auctions_and_unresolved_outcomes_cannot_affect_order_priority():
    n = 90
    prices = 100 + np.sin(np.arange(n) / 2)
    opened = prices * 0.996
    data = dict(adjusted_open=opened, adjusted_close=prices, scale=np.ones(n))
    stock = SimpleNamespace(data=data)
    signal = dict(i=64, stop=98.0, evidence={"opening_bid_mode": "at_close"})
    policy = fixed_policy()
    p, edge = history_estimate(stock, signal, policy, 0.0005, np.arange(n))
    assert 0 < p < 1 and np.isfinite(edge)
    data["adjusted_close"][65:] *= 100
    data["adjusted_open"][65:] *= 0.01
    assert history_estimate(
        stock, signal, policy, 0.0005, np.arange(n)
    ) == pytest.approx((p, edge))
