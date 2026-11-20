import numpy as np
import pandas as pd
import pytest

from skills.trend.base_confirmation import confirmation_today
from skills.trend.mtf import MtfConfig


CFG = MtfConfig(fresh_reversal=True, reversal_cycle_reset=True)


def candles():
    days = pd.bdate_range(end="2026-11-20", periods=25)
    times = [day + pd.Timedelta(hours=h, minutes=m)
             for day in days for h, m in ((10, 30), (11, 30), (14, 0), (15, 0))]
    volume = np.tile([2500., 700., 550., 800.], len(days))
    f = pd.DataFrame({
        "bar_end": times, "open": 30.3, "high": 30.6, "low": 30.1, "close": 30.4,
        "atr": 0.75, "ma13": 30.2, "ma21": 30.5, "volume": volume,
        "reversal_start": pd.NaT, "reversal_age": 0, "reversal_floor": np.nan,
        "reversal_gain_atr": np.nan,
    })
    opening = len(f) - 4
    start = opening - 6
    f.loc[start, ["low", "high"]] = [29.38, 30.80]
    f.loc[start:, "reversal_start"] = times[start]
    f.loc[start:, "reversal_age"] = np.arange(1, len(f) - start + 1)
    f.loc[start:, ["reversal_floor", "reversal_gain_atr"]] = [29.38, 0.54]
    f.loc[opening - 4:opening - 1, "volume"] *= 0.6
    f.loc[opening, ["open", "high", "low", "close", "volume", "atr"]] = [
        29.64, 31.10, 29.60, 30.92, 3300., 0.81,
    ]
    f.loc[opening + 1:, ["open", "high", "low", "close"]] = [30.92, 31.06, 30.57, 30.88]
    return f, opening


def test_first_breakout_confirms_without_reclassifying_the_origin_or_relaxing_risk():
    f, opening = candles()
    assert confirmation_today(f.iloc[:opening], CFG) is None
    initial = confirmation_today(f.iloc[:opening + 1], CFG)
    assert initial["state"] == "confirmed"
    assert initial["confirmed_at"] == "2026-11-20T10:30:00"
    assert initial["origin"] == "2026-11-18T14:00:00"
    assert initial["level"] == 30.8
    assert initial["close"] == initial["last_close"] == 30.92
    assert initial["close_location"] == pytest.approx(0.88)
    assert initial["body_atr"] == pytest.approx(1.28 / 0.75)
    assert initial["stop_price"] == pytest.approx(29.38 - 0.15 * 0.81)
    assert initial["risk_pct"] > 5 and not initial["within_risk"]
    assert initial["slot_volume_ratio"] == pytest.approx(3300 / ((2500 * 19 + 1500) / 20))
    assert confirmation_today(f.iloc[:opening + 2], CFG) == {
        **initial, "state": "holding", "last_close": 30.88,
    }
    f.loc[opening - 6:, "reversal_floor"] = 29.60
    assert confirmation_today(f, CFG)["within_risk"]


def test_close_below_breakout_fails_once_even_if_the_next_bar_reclaims_the_level():
    f, opening = candles()
    f.loc[opening + 1, "close"] = 30.7
    failed = confirmation_today(f.iloc[:opening + 2], CFG)
    assert failed["state"] == "failed" and failed["last_close"] == 30.7
    assert confirmation_today(f, CFG) == {**failed, "last_close": 30.88}


@pytest.mark.parametrize("case", [
    "no_seed", "not_early", "no_contraction", "volatile_base", "normal_opening_volume",
    "thin_body", "upper_wick", "extended", "missing_baseline", "missing_trigger_atr",
    "missing_slot", "duplicate_slot", "missing_quiet_volume",
])
def test_quality_and_data_gates(case):
    f, opening = candles()
    if case == "no_seed":
        f["reversal_start"] = pd.NaT
    elif case == "not_early":
        f.loc[opening:, "reversal_age"] += 12
    elif case == "no_contraction":
        f.loc[opening - 4:opening - 1, "volume"] *= 2
    elif case == "volatile_base":
        f.loc[opening - 4:opening - 1, "low"] -= 0.7
    elif case == "normal_opening_volume":
        f.loc[opening, "volume"] = 2500.
    elif case == "thin_body":
        f.loc[opening, "open"] = 30.8
    elif case == "upper_wick":
        f.loc[opening, "high"] = 31.95
    elif case == "extended":
        f.loc[opening, "reversal_gain_atr"] = 3.5
    elif case == "missing_baseline":
        f = f.tail(20).copy()
    elif case == "missing_trigger_atr":
        f.loc[opening, "atr"] = np.nan
    elif case == "missing_slot":
        f = f.drop(opening + 1)
    elif case == "duplicate_slot":
        f.loc[opening + 1, "bar_end"] = f.loc[opening, "bar_end"]
    elif case == "missing_quiet_volume":
        f.loc[opening - 2, "volume"] = np.nan
    assert confirmation_today(f, CFG) is None


def test_scale_invariance_and_next_day_cannot_repeat_the_same_confirmation():
    f, opening = candles()
    initial = confirmation_today(f, CFG)
    scaled = f.copy()
    fields = ["open", "high", "low", "close", "atr", "ma13", "ma21", "reversal_floor"]
    scaled[fields] *= 1.73
    other = confirmation_today(scaled, CFG)
    assert other["confirmed_at"] == initial["confirmed_at"]
    assert other["risk_pct"] == pytest.approx(initial["risk_pct"])
    assert other["slot_volume_ratio"] == initial["slot_volume_ratio"]
    next_bar = f.iloc[[opening]].copy()
    next_bar["bar_end"] += pd.Timedelta(days=3)
    next_bar["reversal_age"] += 4
    next_bar[["high", "close"]] = [31.65, 31.55]
    following = pd.concat([f, next_bar], ignore_index=True)
    assert confirmation_today(following, CFG) is None
