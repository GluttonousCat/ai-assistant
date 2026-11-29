import numpy as np
import pandas as pd
import pytest

from skills.trend.volume_trend import hourly_trend_signals


def _frames(setup="reversal"):
    days = pd.bdate_range("2026-05-04", periods=16)
    times = [day + pd.Timedelta(minutes=minute)
             for day in days for minute in (630, 690, 840, 900)]
    initial = np.linspace(105, 100, 59) if setup == "reversal" else np.linspace(95, 100, 59)
    tail = [99.9, 99.8, 99.7, 99.75, 100.1]
    closes = [*initial, *tail]
    hour, half = [], []
    for i, (when, close) in enumerate(zip(times, closes)):
        opening = closes[i - 1] if i else close
        mid = (opening + close) / 2
        early, late = (100, 150) if i == len(times) - 1 else (100, 100)
        hi, lo = max(opening, close) + 0.04, min(opening, close) - 0.04
        hour.append([when, opening, hi, lo, close, early + late])
        half.extend([
            [when - pd.Timedelta(minutes=30), opening, max(opening, mid) + 0.04,
             min(opening, mid) - 0.04, mid, early],
            [when, mid, max(mid, close) + 0.04, min(mid, close) - 0.04, close, late],
        ])
    columns = ["bar_end", "open", "high", "low", "close", "volume"]
    index_days = pd.bdate_range(end=days[-1], periods=52)
    market = pd.DataFrame({"trade_date": index_days, "close": np.arange(52) + 1000})
    return pd.DataFrame(hour, columns=columns), pd.DataFrame(half, columns=columns), market


@pytest.mark.parametrize("setup", ["reversal", "pullback"])
def test_hourly_structure_plus_two_halves(setup):
    h, m, index = _frames(setup)
    bar = hourly_trend_signals(h, m, index).iloc[-1]
    assert bar.setup == setup
    assert bar.half_pattern == "follow_through"
    assert bar.market_state == "strong"
    assert bar.effort_second_30f == pytest.approx(1.5)
    assert bar.eligible


def test_missing_or_disagreeing_halves_preserve_hourly_baseline():
    h, m, index = _frames()
    altered = m.copy()
    altered.loc[altered.index[-1], "volume"] += 1
    for half in (altered, m.iloc[:-1], m.iloc[0:0]):
        bar = hourly_trend_signals(h, half, index).iloc[-1]
        assert bar.setup == "reversal" and bar.risk_ok
        assert not bar.pair_valid and not bar.confirmed_30f and not bar.eligible
        assert not bar.late_supply_pressure


@pytest.mark.parametrize(("setup", "within"), [("reversal", True), ("pullback", False)])
def test_family_entry_cap_preserves_support_and_requires_native_confirmation(setup, within):
    h, m, index = _frames(setup)
    original = hourly_trend_signals(h, m, index).iloc[-1]
    # Translate both price grids to put the same structure 6% above its stop.
    shift = original.close - (original.close - original.support) / .06
    for frame in (h, m):
        frame[["open", "high", "low", "close"]] -= shift
    old = hourly_trend_signals(h, m, index).iloc[-1]
    new = hourly_trend_signals(h, m, index, max_entry_risk_pct=8).iloc[-1]
    assert new.risk_pct == pytest.approx(6)
    assert new.support == old.support and new.setup == old.setup == setup
    assert not old.risk_ok and not old.eligible
    assert new.risk_ok == new.eligible == within
    missing = hourly_trend_signals(h, m.iloc[:-1], index, max_entry_risk_pct=8).iloc[-1]
    assert missing.risk_ok == within and not missing.eligible


def test_market_and_effort_consume_only_available_prefix():
    h, m, index = _frames()
    history = hourly_trend_signals(h, m, index)
    cutoff = h.bar_end.iloc[-6]
    prefix = hourly_trend_signals(h[h.bar_end <= cutoff], m[m.bar_end <= cutoff],
                                  index[index.trade_date < cutoff.normalize()])
    pd.testing.assert_frame_equal(history[history.bar_end <= cutoff], prefix)
    index.loc[index.index[-1], "close"] = 1
    assert hourly_trend_signals(h, m, index).iloc[-1].market_state == "strong"
    missing = index.drop(index.index[-2])
    assert hourly_trend_signals(h, m, missing).iloc[-1].market_state == "unknown"


def test_half_supply_and_market_weakness_can_independently_veto():
    h, m, index = _frames()
    index["close"] = index.close.iloc[::-1].to_numpy()
    weak = hourly_trend_signals(h, m, index).iloc[-1]
    assert weak.market_state == "weak" and weak.confirmed_30f and not weak.eligible
    # Same hourly candle, but a heavier second half gives back the early move.
    early = m.index[-2]
    late = m.index[-1]
    m.loc[early, ["high", "close"]] = [100.14, 100.13]
    m.loc[late, ["open", "high", "low"]] = [100.13, 100.14, 100.09]
    bar = hourly_trend_signals(h, m, index).iloc[-1]
    assert bar.pair_valid and not bar.confirmed_30f and bar.late_supply_pressure
    m.loc[[early, late], "volume"] = [160, 90]
    bar = hourly_trend_signals(h, m, index).iloc[-1]
    assert bar.half_pattern == "quiet_hold" and not bar.late_supply_pressure


def test_rebased_prices_do_not_change_classification():
    h, m, index = _frames()
    original = hourly_trend_signals(h, m, index)
    for frame in (h, m):
        frame[["open", "high", "low", "close"]] *= 0.4173
    scaled = hourly_trend_signals(h, m, index)
    for field in ("setup", "eligible", "pair_valid", "confirmed_30f"):
        assert original[field].equals(scaled[field])


def test_duplicate_and_off_grid_are_rejected():
    h, m, index = _frames()
    with pytest.raises(ValueError, match="Mixed ts_code"):
        hourly_trend_signals(h.assign(ts_code="A"), m.assign(ts_code="B"), index)
    with pytest.raises(ValueError, match="Duplicate or off-grid"):
        hourly_trend_signals(h, pd.concat([m, m.iloc[-1:]]), index)
    h.loc[h.index[-1], "bar_end"] += pd.Timedelta(seconds=1)
    with pytest.raises(ValueError, match="Duplicate or off-grid"):
        hourly_trend_signals(h, m, index)
