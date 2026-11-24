from types import SimpleNamespace

import numpy as np
import pandas as pd

from workflows.quant.studies.hourly_participation import path_stats, signal_book


def test_missing_session_and_overlapping_windows_are_counted_separately():
    clock = pd.bdate_range("2026-03-02 15:00", periods=14)
    times = clock.delete(2)
    indexes = [0, 2, 3, 7, 12]
    stock = SimpleNamespace(
        code="600000.SH", times=times,
        data=dict(adjusted_open=np.full(len(times), 10.), adjusted_close=np.full(len(times), 11.)),
        signals=[dict(i=i, family="trend_pullback", leg=times[i].isoformat(),
                      evidence={"resonance": {"sector": "test"}}) for i in indexes],
    )
    frame = signal_book([stock], clock)
    assert list(frame.five_day_pct.notna()) == [False, True, True, True, False]
    stats = path_stats(frame)
    assert (stats["signals"], stats["measured"], stats["nonoverlapping_count"]) == (5, 3, 2)
