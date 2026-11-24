from dataclasses import dataclass

import numpy as np
import pandas as pd

from workflows.quant.studies.resonance_rotation import PAIRS, defend, regime_setups, stock_alignment, style_series


@dataclass
class Stock:
    code: str
    times: pd.DatetimeIndex
    data: dict
    signals: list


def test_alignment_has_no_future_or_same_day_stock_return():
    days = pd.bdate_range("2023-01-02", periods=90)
    rng = np.random.default_rng(7)
    histories = []
    for code in (c for pair in PAIRS.values() for c in pair):
        values = np.exp(np.cumsum(rng.normal(.001, .01, len(days))))
        histories.append(pd.DataFrame(dict(ts_code=code, trade_date=days, close=values)))
    prices, spreads, direction = style_series(pd.concat(histories))
    close = np.exp(np.cumsum(rng.normal(0, .01, len(days))))
    stock = Stock("sample", days + pd.Timedelta(hours=15), {"adjusted_close": close}, [])
    first = stock_alignment([stock], days, prices, spreads, direction)
    index = first["sample"].last_valid_index()
    assert index is not None
    close[days >= index] *= 1.20
    part = days[days <= index]
    second = stock_alignment([stock], part, prices.loc[part], spreads.loc[part], direction.loc[part])
    pd.testing.assert_frame_equal(first.loc[part], second)


def test_defense_needs_two_adverse_closes_and_a_falling_stock():
    days = pd.bdate_range("2026-01-05", periods=6)
    stock = Stock("a", days, {"adjusted_close": np.array([10, 9, 8, 7, 8, 7]),
                              "scale_in_ready": np.ones(6, dtype=bool)}, [{"i": i} for i in range(6)])
    style = pd.DataFrame({"a": [np.nan, -.1, -.2, np.nan, -.1, -.1]}, index=days)
    [actual] = defend([stock], style)
    assert [s["i"] for s in actual.signals] == [0, 1, 3, 4]
    assert actual.data["scale_in_ready"].tolist() == [True, True, False, True, True, False]
    assert stock.data["scale_in_ready"].all()


def test_same_hourly_setups_are_routed_by_price_history_and_market_state():
    days = pd.bdate_range("2026-01-05", periods=21)
    prices = np.linspace(10., 12., len(days))
    prices[-1] = 11.
    stock = Stock("a", days, {"adjusted_close": prices}, [])
    sectors = pd.DataFrame({"r5": [.02], "r20": [.1], "b20": [.7]}, index=["sector"])
    evidence = {"half_pattern": "quiet_hold", "resonance": {"sector": "sector", "breadth": .75}, "spring": True}
    signals = [{"i": 20, "score": 80, "family": shape, "evidence": evidence}
               for shape in ("trend_pullback", "base_rebound")]
    groups = [(stock, signals)]
    assert regime_setups(groups, sectors, {"a": .2}, switching=False)["a"]["family"] == "trend_pullback"
    assert not regime_setups(groups, sectors, {"a": -.2}, switching=False)
    assert not regime_setups(groups, sectors, {"a": .2}, switching=True)
    prices[-1] = 9.
    assert regime_setups(groups, sectors, {"a": -.2}, switching=True)["a"]["family"] == "base_rebound"
