from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from skills.quant.v4_native_patterns import HOURS, _first_retest, native_orders


def _native_panel(pattern):
    days = pd.bdate_range("2026-01-05", periods=33)
    hours = []
    halves = []
    for d, day in enumerate(days):
        base = 100.0 if pattern == "box_breakout" else 100 - max(0, d - 18) * 0.8
        for slot in range(4):
            op = cl = base
            width = 0.15 if pattern == "box_breakout" and d == 31 else 0.3
            hi, lo, vol = cl + width, op - width, 1000
            if d == 32:
                if pattern == "box_breakout":
                    op = 100.02 if slot == 0 else 100.45
                    cl = 100.45
                else:
                    op = [90.95, 91.35, 91.60, 91.65][slot]
                    cl = [91.35, 91.60, 91.65, 91.70][slot]
                hi = max(op, cl) + 0.045
                lo = min(op, cl) - 0.06
                vol = 1500 if slot == 0 else 1100
            t = day + pd.Timedelta(minutes=HOURS[slot])
            mid = (op + cl) / 2
            hours.append(
                dict(
                    ts_code="TEST",
                    bar_end=t,
                    open=op,
                    high=hi,
                    low=lo,
                    close=cl,
                    volume=vol,
                )
            )
            halves.extend(
                [
                    dict(
                        ts_code="TEST",
                        bar_end=t - pd.Timedelta(minutes=30),
                        open=op,
                        high=max(op, mid) + 0.015,
                        low=lo,
                        close=mid,
                        volume=vol / 2,
                    ),
                    dict(
                        ts_code="TEST",
                        bar_end=t,
                        open=mid,
                        high=hi,
                        low=min(cl, mid) - 0.01,
                        close=cl,
                        volume=vol / 2,
                    ),
                ]
            )
    hour = pd.DataFrame(hours)
    daily = hour.groupby(hour.bar_end.dt.normalize()).agg(
        close=("close", "last"), high=("high", "max")
    )
    stock = SimpleNamespace(
        code="TEST",
        times=days + pd.Timedelta(hours=15),
        data=dict(
            adjusted_close=daily.close.to_numpy(),
            adjusted_high=daily.high.to_numpy(),
            amount=np.full(len(days), 100e6),
            scale=np.ones(len(days)),
        ),
    )
    return stock, {"60F": hour, "30F": pd.DataFrame(halves)}, days


@pytest.mark.parametrize("name", ["gap_recovery", "box_breakout"])
def test_structural_entries_need_valid_native_pairs_and_surviving_support(name):
    stock, frames, days = _native_panel(name)
    states = ["neutral"] * len(days)

    def entries():
        return [
            s
            for s in native_orders([stock], frames, days, states)["TEST"]
            if s["evidence"]["native_pattern"] == name
        ]

    signals = entries()
    assert len(signals) == 1
    sig = signals[0]
    assert 0 < sig["evidence"]["risk_pct"] <= 4
    assert 0 < sig["evidence"]["closing_risk_pct"] <= 4
    assert sig["leg"].endswith("11:30:00" if name == "gap_recovery" else "10:30:00")
    trigger = pd.Timestamp(sig["leg"])
    original = frames["30F"].copy()
    frames["30F"].loc[frames["30F"].bar_end.eq(trigger), "volume"] += 1
    assert not entries()
    frames["30F"] = original
    frames["60F"].loc[
        frames["60F"].bar_end.eq(days[-1] + pd.Timedelta(hours=14)), "low"
    ] = sig["stop"] - 0.01
    assert not entries()


def test_only_first_quiet_return_to_breakout_level_can_reclaim():
    high = np.full((40, 1), 100.0)
    low = high - 0.4
    close = high - 0.2
    atr = np.ones_like(high)
    effort = atr.copy()
    location = atr * 0.8
    demand = np.zeros(high.shape, dtype=bool)
    high[25:] = 101.4
    low[25:] = 100.1
    close[25:] = 100.4
    close[25] = 101.2
    effort[25] = 1.4
    effort[26] = 0.75
    demand[27] = demand[29] = True
    hit, stop = _first_retest(high, low, close, atr, effort, location, demand)
    assert np.flatnonzero(hit).tolist() == [27]
    assert stop[27, 0] == pytest.approx(100.1 - 0.12)
    effort[26] = 1.5
    assert not _first_retest(high, low, close, atr, effort, location, demand)[0].any()


@pytest.mark.parametrize(("name", "cap"), [("box_breakout", 5.), ("gap_recovery", 8.)])
def test_native_breakout_rechecks_its_output_family_cap_at_the_close(name, cap):
    stock, frames, days = _native_panel(name)
    states = ["neutral"] * len(days)

    def breakouts(cap):
        orders = native_orders([stock], frames, days, states, max_entry_risk_pct=cap)
        return [s for s in orders["TEST"] if s["evidence"]["native_pattern"] == name]

    signal, = breakouts(4)
    close = signal["stop"] / (1 - cap / 100)
    for frame in frames.values():
        frame.loc[frame.bar_end.eq(stock.times[-1]), ["high", "close"]] = close
    stock.data["adjusted_close"][-1] = stock.data["adjusted_high"][-1] = close
    assert not breakouts(4)
    recovered, = breakouts(8)
    assert recovered["leg"] == signal["leg"] and recovered["stop"] == signal["stop"]
    assert recovered["evidence"]["closing_risk_pct"] == pytest.approx(cap)
    for frame in frames.values():
        frame.loc[frame.bar_end.eq(stock.times[-1]), ["high", "close"]] += .01
    stock.data["adjusted_close"][-1] = stock.data["adjusted_high"][-1] = close + .01
    assert not breakouts(8)
