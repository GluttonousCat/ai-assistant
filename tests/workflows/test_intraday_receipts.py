from datetime import datetime, timedelta
from pathlib import Path

import pytest

from core.local_state import file_lock, write_json
from tools.market.refresh_clock import SHANGHAI
from workflows.market import intraday_receipts as receipts
from workflows.market import intraday_scheduler as scheduler

NOW = datetime(2026, 12, 2, 0, 10, tzinfo=SHANGHAI)
OLD_DAY = "2026-12-01"
CODES = ["600000.SH", "000001.SZ"]


def archived(root, day=OLD_DAY, slot="15:00", *, published=True, status="complete", latest=True):
    run = f"{day}_{slot.replace(':', '')}"
    folder = root / run
    as_of = f"{day} {slot}:00"
    report = {"run_id": run, "as_of": as_of, "data": []}
    write_json(folder / "collection.json", {
        "day": day, "cutoff": slot, "limited": False,
        "universe": [{"ts_code": code} for code in CODES],
    })
    write_json(folder / "audit.json", {
        "day": day, "cutoff": slot, "total": len(CODES), "complete": len(CODES), "failed": [],
    })
    if published:
        write_json(folder / "report.json", report)
    if latest:
        write_json(root / "latest.json", report)
    write_json(folder / "scheduled.json", {
        "run_id": run, "status": status, "updated_at": f"{day}T{slot}:01+08:00",
    })
    with file_lock(folder / "collection.lock") as acquired:
        assert acquired
        for code in CODES:
            write_json(folder / "bars" / f"{code}.json", {"ts_code": code, "status": "ok", "rows": 1})
    (folder / "candidates.csv").write_bytes(b"one,frozen,candidate\n")
    (folder / "report.html").write_bytes(b"<html></html>")
    return folder


def clean(root, now=NOW, **kwargs):
    return receipts.prune_expired_receipts(root, now, retry_seconds=300, **kwargs)


def test_only_receipts_removed_and_archive_remains_byte_identical(tmp_path):
    folder = archived(tmp_path)
    keep = {p: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    keep[tmp_path / "latest.json"] = (tmp_path / "latest.json").read_bytes()
    assert clean(tmp_path) == 2
    assert not (folder / "bars").exists()
    assert {p: p.read_bytes() for p in keep} == keep
    assert clean(tmp_path) == 0


@pytest.mark.parametrize("condition", [
    "today", "unpublished", "no_latest", "ahead_of_latest", "missing_schedule", "collecting",
    "recent_completion", "future_retry", "bad_audit", "unknown_file", "unknown_payload", "corrupt_schedule",
])
def test_uncertain_or_current_round_is_left_intact(tmp_path, condition):
    day = NOW.date().isoformat() if condition == "today" else OLD_DAY
    folder = archived(tmp_path, day, published=condition != "unpublished",
                      latest=condition != "no_latest", status="collecting" if condition == "collecting" else "complete")
    if condition == "ahead_of_latest":
        write_json(tmp_path / "latest.json", {"as_of": f"{day} 14:00:00"})
    if condition == "missing_schedule":
        (folder / "scheduled.json").unlink()
    if condition in {"recent_completion", "future_retry"}:
        write_json(folder / "scheduled.json", {
            "run_id": folder.name, "status": "complete",
            "updated_at": (NOW - timedelta(minutes=1)).isoformat() if condition == "recent_completion" else f"{day}T15:00:01+08:00",
            "retry_at": (NOW + timedelta(minutes=1)).isoformat() if condition == "future_retry" else None,
        })
    if condition == "bad_audit":
        write_json(folder / "audit.json", {"day": day, "cutoff": "15:00", "total": 2, "complete": 1, "failed": []})
    if condition == "unknown_file":
        (folder / "bars" / "notes.txt").touch()
    if condition == "unknown_payload":
        write_json(folder / "bars" / f"{CODES[0]}.json", {"ts_code": CODES[0], "candles": []})
    if condition == "corrupt_schedule":
        (folder / "scheduled.json").write_bytes(b"{")
    before = {p: p.read_bytes() for p in (folder / "bars").iterdir()}
    assert clean(tmp_path) == 0
    assert {p: p.read_bytes() for p in (folder / "bars").iterdir()} == before


def test_collection_lock_defers_cleanup(tmp_path):
    folder = archived(tmp_path)
    with file_lock(folder / "collection.lock") as acquired:
        assert acquired
        assert clean(tmp_path) == 0
        assert len(list((folder / "bars").iterdir())) == 2
    assert clean(tmp_path) == 2


def test_link_in_receipt_folder_is_not_followed(tmp_path, monkeypatch):
    folder = archived(tmp_path)
    target = folder / "bars" / "600000.SH.json"
    real_lstat = Path.lstat

    def reparse(path, *args, **kwargs):
        if path == target:
            # Model a Windows reparse point even on CI without symlink privileges.
            from types import SimpleNamespace
            import stat
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", reparse)
    assert clean(tmp_path) == 0
    assert len(list((folder / "bars").iterdir())) == 2


def test_partial_cleanup_can_resume(tmp_path, monkeypatch):
    folder = archived(tmp_path)
    stop = False
    unlink = Path.unlink

    def after_first(path, *args, **kwargs):
        nonlocal stop
        unlink(path, *args, **kwargs)
        stop = True

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", after_first)
        assert clean(tmp_path, stopping=lambda: stop) == 1
    assert len(list((folder / "bars").iterdir())) == 1
    assert clean(tmp_path) == 1


def test_scheduler_uses_existing_loop_and_maintenance_failure_is_nonfatal(monkeypatch):
    import asyncio

    job = scheduler.IntradayScheduler()
    calls = []
    monkeypatch.setattr(scheduler, "market_now", lambda: NOW)
    monkeypatch.setattr(scheduler, "next_slot", lambda now: now + timedelta(hours=1))

    def tick():
        calls.append("tick")
        if calls.count("tick") == 2:
            job._stop.set()
        return {"status": "waiting"}

    def prune(root, now, *, retry_seconds, stopping):
        calls.append("prune")
        assert now == NOW and retry_seconds == scheduler.RETRY_SECONDS and not stopping()
        raise OSError("disk busy")

    async def wait(seconds):
        return False

    monkeypatch.setattr(job, "tick", tick)
    monkeypatch.setattr(job, "_wait", wait)
    monkeypatch.setattr(scheduler, "prune_expired_receipts", prune)
    asyncio.run(job._loop())
    assert calls == ["tick", "prune", "tick"]


def test_scheduler_defers_maintenance_before_next_slot(monkeypatch):
    import asyncio

    job = scheduler.IntradayScheduler()
    monkeypatch.setattr(scheduler, "market_now", lambda: NOW)
    monkeypatch.setattr(scheduler, "next_slot", lambda now: now + timedelta(seconds=90))
    monkeypatch.setattr(job, "tick", lambda: {"status": "waiting"})
    monkeypatch.setattr(scheduler, "prune_expired_receipts", lambda *a, **kw: pytest.fail("near next slot"))

    async def wait(seconds):
        job._stop.set()
        return True

    monkeypatch.setattr(job, "_wait", wait)
    asyncio.run(job._loop())
