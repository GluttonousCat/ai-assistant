import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from workflows.market import half_probes


@pytest.mark.parametrize(("clock", "expected"), [
    ("10:01", None), ("10:02", "10:00"), ("11:01", "10:30"), ("11:02", "11:00"),
    ("12:15", "11:30"), ("13:32", "13:30"), ("14:32", "14:30"), ("15:02", "15:00"),
])
def test_scheduler_uses_latest_settled_half_hour(monkeypatch, tmp_path, clock, expected):
    now = datetime.fromisoformat(f"2026-11-27 {clock}").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(half_probes, "market_now", lambda: now)
    monkeypatch.setattr(half_probes, "root", lambda: tmp_path)
    monkeypatch.setattr(half_probes, "is_trading_day", lambda day: True)
    calls = []
    monkeypatch.setattr(half_probes, "publish", lambda day, slot: calls.append(slot))
    scheduler = half_probes.ProbeScheduler()

    async def stop(_):
        scheduler._stop.set()

    monkeypatch.setattr(scheduler, "_wait", stop)
    asyncio.run(scheduler._loop())
    assert calls == ([expected] if expected else [])
