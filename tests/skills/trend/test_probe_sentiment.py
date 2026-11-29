import pandas as pd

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
    bars = pd.DataFrame(rows)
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


def test_yesterday_pause_can_open_small_trial_only_at_the_confirmation_timestamp():
    hour, half = inputs()
    paused = {**POLICY, "risk_multiplier": 0., "state": "defensive"}
    at = DAY + " 11:30:00"
    tape = {at: {"state": "recovery"}, DAY + " 14:00:00": {"state": "stress"}}
    rows = half_hour_probes(hour, half, DAY, "11:30", PREV, paused, tape)
    row = next(x for x in rows if x.get("confirmed_at") == at)
    assert row["state"] == "trial" and 0 < row["position_pct"] <= 1
    assert row["market_as_of"] == at
    tape[at]["state"] = "stress"
    rows = half_hour_probes(hour, half, DAY, "14:00", PREV, paused, tape)
    assert not any(x.get("trial_at_confirmation_pct") for x in rows)
    assert probe_policy(paused, "neutral")["risk_multiplier"] == 0
    assert probe_policy(POLICY, "stress")["risk_multiplier"] == 0
    assert probe_policy({**paused, "exposure_cap": 0, "state": "unknown"}, "recovery")["risk_multiplier"] == 0
