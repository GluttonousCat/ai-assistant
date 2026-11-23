from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from skills.quant.adaptive_policy import fixed_policy
from skills.quant.v4_opening_bids import OpeningBidTape, price_ceiling


def test_opening_cap_is_fixed_at_close_and_rejects_price_ties_and_ex_dates():
    clock = pd.bdate_range("2026-01-05 15:00", periods=2)
    policy = replace(fixed_policy(), regime="range")
    p = {clock[0].normalize(): policy}
    quotes = dict(
        adjusted_close=np.array([10.0, 13.0]),
        scale=np.ones(2),
        open=np.array([10.0, 10.0]),
    )
    signal = dict(i=0, stop=9.6)
    source = SimpleNamespace(
        rows={},
        quotes={"A": (clock, quotes)},
        orders=lambda *args: {1: [("A", signal)]},
    )
    assert price_ceiling(10, 9.6, 1, "market_bid", policy) == pytest.approx(9.90)
    tape = OpeningBidTape(source, "at_close", p, 0)
    audit = Counter()
    assert not tape.orders([], clock, audit)
    assert audit["opening_bid_unfilled"] == 1
    quotes["open"][1] = 9.9
    assert tape.orders([], clock, audit)[1][0][1]["evidence"]["prior_close_bid"] == 10
    quotes["scale"][1] = 2.0
    assert not tape.orders([], clock, audit)
    assert audit["opening_bid_ex_date_cancelled"] == 1
    assert "evidence" not in signal
