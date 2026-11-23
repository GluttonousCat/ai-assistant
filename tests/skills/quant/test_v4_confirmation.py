from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from skills.quant.v4_confirmation import (
    SLOTS,
    ConfirmationRule,
    closing_evidence,
    observe,
    orders,
)
from tests.skills.quant.test_tranches import fixture


def test_pivot_can_only_be_known_after_right_hour_and_uses_previous_slot_volume():
    days = pd.bdate_range("2026-01-05", periods=12)
    times = pd.DatetimeIndex([d + t for d in days for t in SLOTS])
    price = np.full(len(times), 10.0)
    low = price - 0.1
    low[39], low[42] = 9.2, 9.4
    frame = pd.DataFrame(
        dict(
            bar_end=times,
            open=price,
            close=price + 0.05,
            high=price + 0.1,
            low=low,
            volume=100.0,
        )
    )
    frame.loc[43, "volume"] = 220.0
    bars = closing_evidence(frame)
    assert np.isnan(bars[days[10]][2].pivot)
    right = bars[days[10]][3]
    assert right.pivot == 9.4 and right.prior_pivot == 9.2
    assert right.pivot_time == times[42] and right.prior_pivot_time == times[39]
    assert right.relative_volume == 2.2
    assert days[10] not in closing_evidence(frame.drop(index=41))
    prefix = closing_evidence(frame.iloc[:44])
    assert prefix[days[10]][3].pivot == right.pivot


def test_pending_entries_expire_on_support_or_missing_session_and_next_open_is_separate():
    stock, clock = fixture([10] * 6)
    signal = {**stock.signals[0], "i": 0, "stop": 9.2, "evidence": {}}
    stock = replace(stock, signals=[signal])

    def bar(i, slot, **updates):
        end = clock[i].normalize() + SLOTS[slot]
        fields = dict(
            Index=end,
            pivot=np.nan,
            pivot_time=pd.NaT,
            prior_pivot=np.nan,
            prior_pivot_time=pd.NaT,
            demand=False,
            relative_volume=1.4,
            low=9.85,
            close=10.05,
            ma8=9.91,
            atr=0.1,
        )
        return SimpleNamespace(**{**fields, **updates})

    full = {d.normalize(): [bar(i, j) for j in range(4)] for i, d in enumerate(clock)}
    batch = full[clock[1].normalize()]
    batch[0] = bar(1, 0, low=9.81)
    batch[1] = bar(
        1,
        1,
        pivot=9.81,
        prior_pivot=9.57,
        pivot_time=batch[0].Index,
        prior_pivot_time=clock[0],
        demand=True,
    )
    events, end = observe(signal, stock, clock, full)
    assert events[0]["wait"] == 1 and events[0]["raised_support"] == pytest.approx(9.79)
    assert end == "window_complete"
    keyed = {stock.code: {(signal["family"], signal["leg"]): events}}
    [candidate] = orders([stock], keyed, ConfirmationRule(wait=1))
    [order] = candidate.signals
    assert stock.times[order["i"]] == clock[1] and order["stop"] == pytest.approx(9.79)
    assert not orders([stock], keyed, ConfirmationRule(wait=1, raised_stop=False))
    later = clock[2].normalize()
    changed = {d: b for d, b in full.items() if d != later}
    early, outcome = observe(signal, stock, clock, changed)
    assert early == events and outcome == "missing_session"
    batch[2] = bar(1, 2, low=9.19)
    assert observe(signal, stock, clock, full) == ([], "broken_seed_support")
