from datetime import datetime

import pandas as pd
import pytest

from jobs.cache_intraday_prefix import closed_prefix


def frames(times):
    return pd.DataFrame({"bar_end": pd.to_datetime(["2026-11-17 " + t for t in times]), "close": 10.})


def test_only_requested_closed_morning_bars_survive_future_labeled_rows():
    frame = frames(["10:30", "11:30", "14:00", "15:00"])
    result = closed_prefix(frame, "2026-11-17", "11:30", datetime(2026, 11, 17, 14, 15))
    assert list(result.bar_end.dt.strftime("%H:%M")) == ["10:30", "11:30"]
    assert len(frame) == 4


def test_an_open_bar_or_missing_morning_slot_cannot_be_accepted():
    with pytest.raises(ValueError, match="尚未收盘"):
        closed_prefix(frames(["10:30", "11:30"]), "2026-11-17", "11:30", datetime(2026, 11, 17, 11, 29))
    with pytest.raises(ValueError, match="缺根"):
        closed_prefix(frames(["11:30"]), "2026-11-17", "11:30", datetime(2026, 11, 17, 14))


@pytest.mark.parametrize("slot,count", [("10:30", 1), ("11:30", 2), ("14:00", 3), ("15:00", 4)])
def test_all_four_slots_require_the_exact_completed_prefix(slot, count):
    all_bars = frames(["10:30", "11:30", "14:00", "15:00"])
    result = closed_prefix(all_bars, "2026-11-17", slot, datetime(2026, 11, 17, 15, 2))
    assert len(result) == count and result.bar_end.iloc[-1].strftime("%H:%M") == slot


def test_native_halves_use_their_own_grid_and_exclude_unclosed_bars():
    frame = frames(["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00"])
    now = datetime(2026, 11, 17, 14, 2)
    prefix = closed_prefix(frame, "2026-11-17", "14:00", now, period=30)
    assert len(prefix) == 6 and prefix.bar_end.iloc[-1] == pd.Timestamp("2026-11-17 14:00")
    with pytest.raises(ValueError, match="30F前缀缺根"):
        closed_prefix(frame.drop(4), "2026-11-17", "14:00", now, period=30)


def test_half_hour_cache_and_failed_fetch_keep_the_hourly_round_usable(monkeypatch):
    from workflows.market import collect_intraday as job

    day = "2026-11-17"
    now = datetime(2026, 11, 17, 10, 32)
    members = [{"ts_code": code} for code in ("A", "B", "C")]
    cache = pd.concat([frames(["10:00", "10:30"]).assign(ts_code="A"),
                       frames(["10:00"]).assign(ts_code="B")])
    monkeypatch.setattr(job, "scan_half_inputs", lambda *args: cache)
    monkeypatch.setattr(job.time, "sleep", lambda _: None)
    fetched, saved = [], []

    def provider(code, start, end, period, *, limit):
        fetched.append((code, period))
        if code == "C" and period == 30:
            raise ValueError("missing pair")
        slots = ["10:00", "10:30", "11:00"] if period == 30 else ["10:30", "11:30"]
        return frames(slots).assign(ts_code=code)

    monkeypatch.setattr(job, "fetch_sina_history", provider)
    monkeypatch.setattr(job, "save_closed_prefix", lambda frame: saved.append(list(frame.bar_end)))
    with job._collect_halves(members, day, "10:30", now, {"A", "B", "C"}, 2) as coverage:
        hourly = job._fetch_prefix("C", 60, day, "10:30", now, {"C"})
    assert hourly["status"] == "ok"
    assert ("A", 30) not in fetched and fetched.count(("B", 30)) == 1 and fetched.count(("C", 30)) == 2
    assert (coverage["total"], coverage["cached"], coverage["complete"]) == (3, 1, 2)
    assert [row["ts_code"] for row in coverage["failed"]] == ["C"]
    assert all(times[-1] == pd.Timestamp(day + " 10:30") for times in saved)
