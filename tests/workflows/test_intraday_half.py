import pandas as pd
import pytest

from tests.skills.trend.test_volume_trend import _frames
from workflows.market import scan_intraday as scan


def test_live_batch_attaches_each_events_own_pair_and_keeps_existing_watch(monkeypatch):
    hour, half, _ = _frames()
    code = "000001.SZ"
    hour = hour.assign(ts_code=code, amount=1e8, adj_factor=1.0)
    half = half.assign(ts_code=code, adj_factor=1.0)
    origin = hour.bar_end.iat[-2].isoformat()
    cutoff = hour.bar_end.iat[-1].isoformat()
    member = {"ts_code": code, "name": "测试"}
    monkeypatch.setattr(scan, "get_config", lambda: {})
    monkeypatch.setattr(scan, "scan_inputs", lambda *args: hour)
    monkeypatch.setattr(scan, "scan_daily_inputs", lambda *args: pd.DataFrame())
    calls = []

    def read(codes, start, end):
        calls.append((codes, start, end))
        return half

    monkeypatch.setattr(scan, "scan_half_inputs", read)
    monkeypatch.setattr(scan, "observe", lambda *args: dict(
        status="candidate", eligible=False, trend60={"origin": origin}, score=82., reason="待盘后原生30F复核",
        hourly_watches=[{"at": cutoff}], base_confirmation={"confirmed_at": cutoff}))
    row, = scan.batch([member], "2026-01-01", cutoff, origin, {"selection_mode": "resonance"})
    assert calls == [([code], hour.bar_end.iat[0].date().isoformat(), cutoff)]
    assert row["confirmation_30f"]["bar_end"] == origin
    assert row["score"] == 82 and row["eligible"] is False
    watch, = row["hourly_watches"]
    assert watch["confirmation_30f"]["status"] == "follow_through"
    assert watch["confirmation_30f"] == row["base_confirmation"]["confirmation_30f"]
    report = dict(data=[row], hourly_watches=[dict(watch, ts_code=code)], as_of=cutoff,
                  base_confirmations=[dict(row["base_confirmation"], ts_code=code)],
                  historical_replay=True, note="历史复算。")
    assert [at for at, _ in scan.report_half_targets(report)[code]] == [origin, cutoff, cutoff]
    scan.annotate_half_report(report)
    assert report["half_hour_version"] == 1 and report["note"].startswith("历史复算。")
    assert "待盘后原生30F复核" not in row["reason"]


def test_read_failure_keeps_live_signals_and_can_retry_archive(monkeypatch):
    def unavailable(*args):
        raise ConnectionError("half-hour storage unavailable")

    monkeypatch.setattr(scan, "scan_half_inputs", unavailable)
    cutoff = "2026-11-27 11:30:00"
    row = dict(score=91, eligible=False)
    targets = {"000001.SZ": [(cutoff, row)]}
    with pytest.raises(ConnectionError):
        scan.enrich_half_hour(targets, cutoff, pd.DataFrame())
    scan.enrich_half_hour(targets, cutoff, pd.DataFrame(), allow_missing=True)
    assert row["confirmation_30f"]["status"] == "missing_pair" and row["score"] == 91 and not row["eligible"]
