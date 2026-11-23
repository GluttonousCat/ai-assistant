from dataclasses import asdict, replace
from types import SimpleNamespace

import pandas as pd

from skills.quant.adaptive_policy import SessionPolicy
from skills.quant.v4_breadth_policy import FIVE_THREE_TWO, FOUR_FOUR_TWO
from skills.quant.v4_reserved_sizing import MODES, close_sizing, leader_sessions


BASE = SessionPolicy(
    "balanced",
    0.55,
    0.70,
    True,
    FOUR_FOUR_TWO,
    FIVE_THREE_TWO,
    (4, 7),
    3,
    3.5,
    regime="range",
)


def test_conditional_and_unconditional_sizes_preserve_every_original_limit():
    assert close_sizing(BASE, "mixed", False, "tiered") == BASE
    one = close_sizing(BASE, "mixed", True, "tiered")
    two = close_sizing(BASE, "confirm", True, "tiered")
    assert (one.risk_multiplier, one.entry_weights) == (0.85, FOUR_FOUR_TWO)
    assert (two.risk_multiplier, two.entry_weights) == (1, FIVE_THREE_TWO)
    assert close_sizing(BASE, "mixed", False, "all_85") == one
    assert close_sizing(BASE, "mixed", False, "all_full") == two
    for mode in MODES:
        out = asdict(close_sizing(BASE, "confirm", True, mode))
        for key, value in asdict(BASE).items():
            if key not in ("risk_multiplier", "entry_weights"):
                assert out[key] == value
        for condition in ("worsening", "unavailable"):
            assert close_sizing(BASE, condition, True, mode) == BASE
        for blocked in (
            replace(BASE, regime="trend_down"),
            replace(BASE, state="full"),
            replace(BASE, risk_multiplier=0),
            replace(BASE, allow_add=False),
        ):
            assert close_sizing(blocked, "confirm", True, mode) == blocked


def test_one_unconfirmed_candidate_prevents_a_sector_only_market_wide_upgrade():
    times = pd.date_range("2026-03-09", periods=2)

    def stock(lanes):
        return SimpleNamespace(
            times=times,
            signals=[
                dict(i=i, preferred=True, evidence=dict(confirming_lanes=ls))
                for i, ls in enumerate(lanes)
            ],
        )

    stocks = [
        stock([["leaders", "sector"], ["leaders"]]),
        stock([["steps"], ["leaders", "gap"]]),
    ]
    assert leader_sessions(stocks) == {times[1]}
