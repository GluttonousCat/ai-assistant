from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from skills.quant.v4_impulse import impulse_history


def test_only_a_previous_volume_surge_can_anchor_the_new_setup():
    days = pd.bdate_range("2026-01-01", periods=30)
    close = np.full(30, 10.0)
    close[18:] = 10.8
    opened = close.copy()
    opened[18] = 10.0
    volume = np.full(30, 1e8)
    volume[18] = 3e8
    data = dict(
        adjusted_close=close,
        adjusted_open=opened,
        adjusted_high=close + 0.1,
        adjusted_low=opened - 0.1,
        close=close,
        high=close + 0.1,
        amount=volume,
        up_limit=np.full(30, 11.0),
    )
    quotes = SimpleNamespace(times=days, data=data)
    history = impulse_history(quotes, days)
    assert pd.isna(history.age.iloc[18])
    assert history.age.iloc[20] == 2
    assert history.impulse.iloc[20] == pytest.approx(8.0)
    assert history.sealed.iloc[20] == 0
    assert history.retracement.iloc[19] < 0
    stock = SimpleNamespace(
        times=days[:22], data={key: v[:22] for key, v in data.items()}
    )
    pd.testing.assert_frame_equal(history.iloc[:22], impulse_history(stock, days[:22]))
