import pandas as pd
import pytest

from skills.trend.half_probe import half_hour_probes
from skills.trend.probe_sentiment import probe_market_tape, probe_policy
from tests.skills.trend.test_half_probe import DAY, PREV, POLICY, inputs


def test_recovery_requires_two_broad_completed_bars_and_reverses_on_selloff():
    times = [f"{DAY} {slot}" for slot in ("10:00", "10:30", "11:00", "11:30")]
    members = [dict(ts_code=str(i), industry=f"group{i//4}") for i in range(20)]
    rows = []
    for m in members:
        for at, opening, close, factor in [(f"{PREV} 15:00", 100, 100, 1),
                                            (times[0], 50, 51, 2), (times[1], 51, 52, 2),
                                            (times[2], 52, 49, 2), (times[3], 49, 50, 2)]:
            rows.append(dict(ts_code=m["ts_code"], bar_end=pd.Timestamp(at), open=opening,
                             close=close, adj_factor=factor, volume=100))
    bars = pd.DataFrame(rows).astype({"open": float, "close": float})
    def states(data, slots):
        return [r["state"] for r in probe_market_tape(data, members, PREV, slots).values()]
    assert states(bars, times) == ["improving", "recovery", "stress", "neutral"]
    assert states(bars, times[:2]) == ["improving", "recovery"]
    held = bars.copy()
    held.loc[held.bar_end == pd.Timestamp(times[1]), ["open", "close"]] = [51.1, 51.]
    assert states(held, times[:2]) == ["improving", "recovery"]
    held.loc[held.bar_end == pd.Timestamp(times[1]), "close"] = 50.9
    assert states(held, times[:2]) == ["improving", "neutral"]
    missing = bars[~((bars.bar_end == pd.Timestamp(times[0])) & bars.ts_code.isin(["0","1","2"]))]
    assert states(missing, times[:2]) == ["insufficient", "improving"]
    # Prices are still below yesterday's close, but selling has stopped across industries.
    bars.loc[bars.bar_end.eq(pd.Timestamp(times[3])), ["open", "close"]] = [49., 49.3]
    assert states(bars, times)[-1] == "neutral"


def test_a_drop_concentrated_in_one_large_industry_is_not_systemic():
    members, rows = [], []
    slot = f"{DAY} 10:00"
    for i in range(108):
        group = 0 if i < 84 else 1 + (i - 84) // 4
        members.append(dict(ts_code=str(i), industry=f"group{group}"))
        for at, close in [(f"{PREV} 15:00", 100), (slot, 98 if group == 0 else 101)]:
            rows.append(dict(ts_code=str(i), bar_end=pd.Timestamp(at), open=100,
                             close=close, adj_factor=1, volume=100))
    bars = pd.DataFrame(rows)
    at = str(pd.Timestamp(slot))
    reading = probe_market_tape(bars, members, PREV, [slot])[at]
    assert reading["advance_pct"] < 25 and reading["median_bar_pct"] == -2.
    assert reading["industries"] == 7 and reading["state"] == "neutral"
    for m in members:
        m["industry"] = "one_sector"
    assert probe_market_tape(bars, members, PREV, [slot])[at]["state"] == "insufficient"


def test_yesterday_pause_can_open_small_trial_only_at_the_confirmation_timestamp():
    hour, half = inputs()
    paused = {**POLICY, "risk_multiplier": 0., "state": "defensive"}
    at = DAY + " 11:30:00"
    tape = {at: {"state": "neutral"}, DAY + " 14:00:00": {"state": "stress"}}
    rows = half_hour_probes(hour, half, DAY, "11:30", PREV, paused, tape)
    row = next(x for x in rows if x.get("confirmed_at") == at)
    assert row["state"] == "trial" and 0 < row["position_pct"] <= 1
    assert row["market_as_of"] == at
    assert row["sizing_basis"] == "cautious_probe" and row["pause_reason"] is None
    tape[at]["state"] = "stress"
    rows = half_hour_probes(hour, half, DAY, "14:00", PREV, paused, tape)
    assert not any(x.get("trial_at_confirmation_pct") for x in rows)
    assert next(r for r in rows if r.get("confirmed_at") == at)["pause_reason"] == "systemic_selloff"


@pytest.mark.parametrize(("prior", "state", "why"), [
    ({}, "neutral", "unknown_policy"),
    ({**POLICY, "state": "unknown"}, "recovery", "unknown_policy"),
    ({**POLICY, "max_entry_risk_pct": None}, "recovery", "unknown_policy"),
    ({**POLICY, "risk_multiplier": float("nan")}, "neutral", "unknown_policy"),
    ({**POLICY, "exposure_cap": 0}, "recovery", "zero_exposure"),
    (POLICY, "insufficient", "market_coverage"),
    (POLICY, "stress", "systemic_selloff"),
])
def test_data_and_safety_vetoes_carry_a_reason(prior, state, why):
    terms = probe_policy(prior, state)
    assert terms["risk_multiplier"] == 0 and terms["pause_reason"] == why


def test_existing_positive_budget_and_structure_are_independent_of_market_recovery():
    tight = {**POLICY, "risk_multiplier": .1, "max_entry_risk_pct": 3}
    for state in ("neutral", "improving", "recovery"):
        terms = probe_policy(tight, state)
        assert (terms["sizing_basis"], terms["risk_multiplier"]) == ("daily_budget", .1)
    hour, half = inputs()
    at = DAY + " 11:30:00"
    for tape, why in [({}, "market_coverage"), ({at: {"state": "stress"}}, "systemic_selloff")]:
        row = next(r for r in half_hour_probes(hour, half, DAY, "11:30", PREV, tight, tape)
                   if r.get("confirmed_at") == at)
        assert row["state"] == "risk" and row["risk_pct"] > row["risk_limit_pct"] == 3
        assert row["pause_reason"] == why and row["position_pct"] == 0
