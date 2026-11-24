import numpy as np
import pandas as pd

from workflows.quant.studies.pullback_wave_rank import SPAN, rank_day, wave


def test_wave_compares_two_legs_and_uses_only_adjusted_relative_prices():
    close = np.r_[np.linspace(10, 13, 2*SPAN-8), np.linspace(12.9, 12.1, 8), 12.6]
    bars = np.column_stack((close-.1, close+.2, close-.2, close, np.full(len(close), 2.)))
    bars[-9:-1, 4] = 1.2
    result = wave(bars)
    assert result["pullback_hours"] == 8
    assert result["contraction"] > .5
    assert result["support"] > 0 and result["restart"] > 0
    bars[:, :4] *= .3
    assert np.allclose(list(wave(bars).values()), list(result.values()))
    bars[-1, 3] = bars[-1, 0]
    assert wave(bars)["restart"] == 0
    bars[-4, 4] = np.nan
    assert wave(bars) is None


def test_rank_only_exchanges_measured_slots_and_breaks_ties_by_original_rank():
    frame = pd.DataFrame(dict(code=list("abcde"), priority=[0, -1, -2, -3, -4],
                              contraction=[2, np.nan, 1, 4, 3], support=[2, np.nan, 1, 4, 3],
                              restart=[2, np.nan, 1, 4, 3]))
    result = rank_day(frame).set_index("code")
    assert result.index.tolist() == ["a", "d", "c", "e"]
    assert result.adjusted.to_dict() == {"a": 0, "d": -2, "c": -3, "e": -4}
