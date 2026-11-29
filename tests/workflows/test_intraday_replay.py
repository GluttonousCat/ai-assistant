import pandas as pd
import pytest

from skills.trend.intraday import observe
from tests.skills.trend.test_volume_trend import _frames
from workflows.market.release_screen import screen_config
from workflows.market.replay_intraday import _observations


@pytest.mark.parametrize("broken_later_factor", [False, True])
def test_grouped_replay_matches_closed_prefix_before_a_corporate_action(broken_later_factor):
    hourly, _, _ = _frames()
    hourly = hourly.assign(amount=40_000_000., adj_factor=1.23)
    end = hourly.bar_end.iat[-1]
    following = hourly.iloc[[-1]].copy()
    following["bar_end"] = end + pd.offsets.BDay() - pd.Timedelta(minutes=270)
    following["adj_factor"] = float("nan") if broken_later_factor else 1.68
    full = pd.concat([hourly, following], ignore_index=True)
    daily_times = pd.bdate_range(end=end, periods=25)
    daily = pd.DataFrame({"bar_end": daily_times, "open": 99., "high": 101., "low": 98.,
                          "close": 100., "volume": 400_000, "amount": 40_000_000., "adj_factor": 1.23})
    prior = daily_times[-2]
    slots = [("closed", end, prior), ("following", following.bar_end.iat[0], end)]
    observed = _observations(full, daily, slots)
    expected = observe(hourly, daily.loc[daily.bar_end.le(prior)], end, prior, screen_config())
    assert expected["status"] == "candidate"
    assert observed["closed"] == expected
    if broken_later_factor:
        assert observed["following"]["status"] == "data_missing"
