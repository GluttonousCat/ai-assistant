import pandas as pd
import pytest

from skills.trend.half_probe import HALF_SLOTS, half_hour_probes

DAY = "2026-11-27"
PREV = "2026-11-26"
POLICY = dict(state="balanced", risk_multiplier=.7, exposure_cap=.55, max_entry_risk_pct=5)


def bars(slots):
    stamps = [pd.Timestamp(f"{day.date()} {slot}") for day in pd.bdate_range("2026-10-01", DAY) for slot in slots]
    return pd.DataFrame(dict(bar_end=stamps, ts_code="000001.SZ", adj_factor=1.,
                             open=100., high=101., low=99., close=100., volume=100.))


def inputs():
    hour = bars(HALF_SLOTS[1::2])
    half = bars(HALF_SLOTS)
    fields = ["open", "high", "low", "close", "volume"]
    half.loc[half.bar_end.eq(DAY + " 11:00"), fields] = [100., 103., 100., 101., 200.]
    half.loc[half.bar_end.eq(DAY + " 11:30"), fields] = [101., 104., 100.5, 103.9, 200.]
    return hour, half


def signal(hour, half, slot, policy=POLICY):
    tape = {DAY + " 11:30:00": {"state": "neutral"}}
    return next(row for row in half_hour_probes(hour, half, DAY, slot, PREV, policy, tape)
                if row["at"].endswith("11:00:00"))


def test_observe_before_confirmation_and_use_completed_hour():
    hour, half = inputs()
    hour.loc[hour.bar_end.gt(DAY + " 10:30"), ["open", "high", "low", "close"]] = 1
    early = signal(hour, half, "11:00")
    assert early["state"] == "watch" and "confirmed_at" not in early
    assert early["trend_at"] == DAY + " 10:30:00"
    result = signal(hour, half, "11:30")
    assert result["state"] == "trial" and 0 < result["position_pct"] <= 4
    assert result["stop"] < 100 and result["risk_pct"] == pytest.approx(4.43, abs=.15)
    assert signal(hour, half, "11:30", {})["state"] == "policy"
    assert signal(hour, half, "11:30", {**POLICY, "max_entry_risk_pct":3})["state"] == "risk"
    assert signal(hour, half, "14:00")["state"] == "broken"


def test_missing_confirmation_and_failed_retest_are_not_trials():
    hour, half = inputs()
    at = half.bar_end.eq(DAY + " 11:30")
    assert signal(hour, half[~at], "11:30")["state"] == "missing"
    half.loc[at, "low"] = 98
    assert signal(hour, half, "11:30")["state"] == "expired"
