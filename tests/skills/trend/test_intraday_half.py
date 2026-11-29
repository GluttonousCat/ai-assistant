import json

import pandas as pd
import pytest

from skills.trend.intraday_half import attach_half_hour_evidence
from skills.trend.volume_trend import hourly_trend_signals
from tests.skills.trend.test_volume_trend import _frames


@pytest.mark.parametrize("expected", ["follow_through", "quiet_hold", "supply_pressure", "unconfirmed",
                                       "pair_mismatch", "missing_pair", "insufficient_history"])
def test_half_evidence_at_trigger_matches_closed_prefix(expected):
    hour, half, _ = _frames()
    if expected in ("supply_pressure", "quiet_hold", "unconfirmed"):
        half.loc[half.index[-2], ["high", "close"]] = [100.14, 100.13]
        half.loc[half.index[-1], ["open", "high", "low"]] = [100.13, 100.14, 100.09]
        weights = {"supply_pressure": [100, 150], "quiet_hold": [160, 90], "unconfirmed": [140, 110]}
        if expected == "unconfirmed":
            half.loc[half.index[-1], "low"] = hour.iloc[-1].low
        half.loc[half.index[-2:], "volume"] = weights[expected]
    if expected == "pair_mismatch":
        half.loc[half.index[-1], "volume"] += 1
    if expected == "missing_pair":
        half = half.iloc[:-1].copy()
    if expected == "insufficient_history":
        half = half.iloc[-2:].copy()

    hour = hour.assign(amount=1e7, adj_factor=1.3)
    half = half.assign(amount=1e7, adj_factor=1.3)
    trigger = hour.bar_end.iat[-1]
    earlier = hour.bar_end.iat[-3]
    first, second, early = {}, {}, {}
    for bars in (hour, half):
        prior = bars.bar_end.dt.date < trigger.date()
        bars.loc[prior, "adj_factor"] = 1
        bars.loc[prior, ["open", "high", "low", "close"]] *= 1.3
    # A bad future bar must not change either signal, even across factor changes.
    future = half.iloc[-1:].assign(bar_end=trigger + pd.Timedelta(minutes=30), adj_factor=float("nan"))
    attach_half_hour_evidence(hour, pd.concat([half, future]), trigger,
                              [(trigger, first), (trigger, second), (earlier, early)])
    info = first["confirmation_30f"]
    assert info["status"] == expected
    assert info["bar_end"] == trigger.isoformat() and early["confirmation_30f"]["bar_end"] == earlier.isoformat()
    assert info == second["confirmation_30f"]
    json.dumps(info, allow_nan=False)


def test_shared_rule_matches_daily_volume_ratios_and_rejects_future_targets():
    hour, half, _ = _frames()
    reference = hourly_trend_signals(hour, half, pd.DataFrame()).iloc[-1]
    cutoff = hour.bar_end.iat[-1]
    row = {}
    hour = hour.assign(amount=100, adj_factor=1.)
    half = half.assign(amount=100, adj_factor=1.)
    attach_half_hour_evidence(hour, half, cutoff, [(cutoff, row)])
    info = row["confirmation_30f"]
    assert [info["status"], info["effort_first_30f"], info["effort_second_30f"]] == [
        reference.half_pattern, reference.effort_first_30f, reference.effort_second_30f]
    with pytest.raises(ValueError, match="cutoff"):
        attach_half_hour_evidence(hour, half, cutoff, [(cutoff + pd.Timedelta(hours=1), {})])


@pytest.mark.parametrize("fault", ["duplicate", "invalid_price", "missing_factor"])
def test_invalid_half_bar_only_invalidates_its_own_pair(fault):
    hour, half, _ = _frames()
    hour = hour.assign(amount=100, adj_factor=1.)
    half = half.assign(amount=100, adj_factor=1.)
    at, prior = hour.bar_end.iat[-1], hour.bar_end.iat[-2]
    if fault == "duplicate":
        half = pd.concat([half, half.iloc[-1:]], ignore_index=True)
    elif fault == "invalid_price":
        half["close"] = half.close.astype(object)
        half.loc[half.index[-1], "close"] = "invalid"
    else:
        half.loc[half.index[-1], "adj_factor"] = float("nan")
    valid, invalid = {}, {}
    attach_half_hour_evidence(hour, half, at, [(prior, valid), (at, invalid)])
    assert invalid["confirmation_30f"]["status"] == "pair_mismatch"
    assert valid["confirmation_30f"]["status"] not in {"missing_pair", "pair_mismatch"}
