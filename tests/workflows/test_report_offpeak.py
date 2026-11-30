import asyncio
from datetime import datetime, timezone
import threading
import time
from unittest.mock import Mock

import pytest

from core import offpeak, offpeak_queue as queue
from core.local_state import file_lock, read_json
from workflows.reports import fetch, scheduler


@pytest.mark.parametrize("timestamp,eligible", [
    ("2026-11-20T13:59:59", False), ("2026-11-20T14:00", True),
    ("2026-11-20T23:59:59", True), ("2026-11-21T00:00", False),
])
def test_shanghai_window(timestamp, eligible):
    assert offpeak.is_offpeak(datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)) is eligible


def test_noon_restart_catches_up_crawl_once_and_never_starts_models(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "queue_root", lambda: tmp_path)
    svc = scheduler.ZSXQScheduleScheduler()
    run = Mock(return_value={"fetch": {"pg_sync": "ok"}})
    monkeypatch.setattr(svc, "_run_round", run)
    now = offpeak.local_time(datetime(2026, 11, 20, 14, 30))
    slot = scheduler.latest_slot(now, svc.run_hours)
    assert slot.hour == 12
    svc._run_due(slot)
    new_svc = scheduler.ZSXQScheduleScheduler()
    monkeypatch.setattr(new_svc, "_run_round", run)
    new_svc._run_due(slot)
    run.assert_called_once_with(12)
    monkeypatch.setattr(scheduler, "process_pending", lambda: pytest.fail("daytime model work"))
    monkeypatch.setattr(scheduler, "enqueue", lambda *a, **kw: pytest.fail("daytime maintenance"))
    scheduler.OffPeakScheduler()._tick(now)


def test_a_pause_of_the_group_api_holds_the_round_and_the_downloader(monkeypatch, tmp_path):
    from tools.zsxq import pause

    monkeypatch.setattr(scheduler, "queue_root", lambda: tmp_path)
    monkeypatch.setattr(pause, "get_config", lambda: Mock(zsxq_cookie="cookie"))
    monkeypatch.setattr(fetch, "get_config", lambda: Mock(zsxq_cookie="cookie"))
    run, download = Mock(return_value={}), Mock()
    monkeypatch.setattr(scheduler.ZSXQScheduleScheduler, "_run_round", run)
    monkeypatch.setattr(fetch, "FileDownloader", download)
    pause.pause("HTTP 401 GET /v2/groups/1/files")
    slot = scheduler.latest_slot(offpeak.local_time(), [0, 12])
    assert scheduler.ZSXQScheduleScheduler()._run_due(slot) == {"status": "paused"}
    assert fetch.download_next("1") == {"paused": True} and fetch.run_once("1")["paused"] is True
    run.assert_not_called()
    download.assert_not_called()
    assert not (tmp_path / "report-round.json").exists()       # the round is left to run once the pause ends
    pause.resume()
    scheduler.ZSXQScheduleScheduler()._run_due(slot)
    run.assert_called_once_with(slot.hour)


def test_download_callback_syncs_and_deduplicates(monkeypatch):
    merge = Mock()
    sync = Mock()
    sync.return_value.run.return_value = [42]
    monkeypatch.setattr("workflows.reports.sync.ZSXQ2PGSync", sync)
    monkeypatch.setattr("workflows.reports.deduplicate.merge", merge)
    assert fetch._process_one_report("g") == "ok"
    sync.return_value.run.assert_called_once()
    merge.assert_called_once()


def test_round_retries_failed_downloads_ahead_of_the_pending_backlog(monkeypatch):
    calls = []

    class Downloader:
        db = Mock(get_stats=Mock(return_value={"pending": 0}))

        def __init__(self, *args):
            pass

        def collect_files(self, max_pages):
            return {}

        def requeue_replaced(self):
            calls.append("requeue")

        def download_retry(self, limit):
            calls.append(("retry", limit))
            return {"total": 0, "success": 0, "failed": 0}

        def download_pending(self, max_files):
            pytest.fail("a failed file must not be reset to pending behind the backlog")

        def close(self):
            pass

    monkeypatch.setattr(fetch, "FileDownloader", Downloader)
    monkeypatch.setattr(fetch, "get_config", lambda: Mock(zsxq_cookie="cookie"))
    monkeypatch.setattr("workflows.reports.sync.ZSXQ2PGSync", Mock())
    fetch.run_once("g", max_fetch=15, crawl_topics=False)
    assert calls == ["requeue", ("retry", 1)]
    calls.clear()
    fetch.run_once("g", max_fetch=0, crawl_topics=False)
    assert calls == ["requeue"]             # replaced files are still repaired when nothing is downloaded


def test_scheduled_round_only_discovers_files(monkeypatch):
    run = Mock(return_value={"pg_sync": "ok"})
    monkeypatch.setattr(fetch, "run_once", run)
    assert "error" not in scheduler.ZSXQScheduleScheduler()._run_round(12)
    assert run.call_args.kwargs["max_fetch"] == 0      # every download belongs to the all-day downloader


def test_queue_survives_cutoff_and_repeated_submission(monkeypatch, tmp_path):
    monkeypatch.setattr(queue, "queue_root", lambda: tmp_path)
    clock = [False]
    monkeypatch.setattr(offpeak, "is_offpeak", lambda: clock[0])
    key = queue.enqueue("extract", report_id=9)
    assert queue.enqueue("extract", report_id=9) == key
    pending = tmp_path / "pending" / f"{key}.json"
    calls = []
    def handle(report_id):
        calls.append(report_id)
        if len(calls) == 1:
            clock[0] = False
        offpeak.check_model_window()
    assert queue.drain({"extract": handle}) == 0
    assert calls == []
    clock[0] = True
    assert queue.drain({"extract": handle}) == 0
    assert read_json(pending)["attempts"] == 0
    assert not offpeak.check_model_window()  # An interactive call has its own scope.
    clock[0] = True
    assert queue.drain({"extract": handle}) == 1
    assert calls == [9, 9]
    assert not pending.exists()


def test_no_daytime_sdk_call_for_single_report_metadata(monkeypatch):
    from types import SimpleNamespace
    from harness import llm
    from tools.finance import report_meta_analysis as metadata

    sdk, saved = Mock(), Mock()
    monkeypatch.setattr(metadata, "ensure_meta_columns", lambda: None)
    monkeypatch.setattr(metadata, "get_config", lambda: SimpleNamespace(openai_api_key="key"))
    monkeypatch.setattr(metadata.report_analysis, "file_name_source",
                        lambda _: {"file_name": "研报.pdf"})
    monkeypatch.setattr(metadata.report_analysis, "save_file_meta", saved)
    client = llm.get_analysis_llm()      # the window gate lives in the shared client
    client.client = sdk
    with monkeypatch.context() as m:
        m.setattr(offpeak, "is_offpeak", lambda: True)
        with offpeak.background_models():
            m.setattr(offpeak, "is_offpeak", lambda: False)
            with pytest.raises(offpeak.OffPeakEnded):
                metadata.analyze_report_meta(42, client)
    assert not sdk.mock_calls
    saved.assert_not_called()


def test_drain_runs_units_in_parallel_only_when_asked(monkeypatch, tmp_path):
    monkeypatch.setattr(queue, "queue_root", lambda: tmp_path)
    monkeypatch.setattr(offpeak, "is_offpeak", lambda: True)
    active, peak, guard = [0], [0], threading.Lock()

    def handle(report_id):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with guard:
            active[0] -= 1

    def submit(first):
        for report_id in range(first, first + 6):
            queue.enqueue("extract", report_id=report_id)

    submit(0)
    assert queue.drain({"extract": handle}) == 6 and peak[0] == 1
    submit(6)
    assert queue.drain({"extract": handle}, workers=4) == 6 and peak[0] > 1


def test_all_day_download_prefers_a_due_retry_and_ingests_each_success(monkeypatch):
    class Downloader:
        def __init__(self, *args):
            pass

        def download_retry(self, limit):
            return {"total": 1, "success": 1, "failed": 0}

        def download_pending(self, max_files):
            pytest.fail("a due retry comes before new files")

        def close(self):
            pass

    monkeypatch.setattr(fetch, "FileDownloader", Downloader)
    monkeypatch.setattr(fetch, "get_config", lambda: Mock(zsxq_cookie="cookie"))
    processed = Mock(return_value="ok")
    monkeypatch.setattr(fetch, "_process_one_report", processed)
    assert fetch.download_next("g") == {"total": 1, "success": 1, "failed": 0}
    processed.assert_called_once_with("g")


def test_all_day_download_falls_back_to_new_files_and_skips_ingest_after_a_failure(monkeypatch):
    class Downloader:
        def __init__(self, *args):
            pass

        def download_retry(self, limit):
            return {"total": 0, "success": 0, "failed": 0}

        def download_pending(self, max_files):
            return {"total": 1, "success": 0, "failed": 1}

        def close(self):
            pass

    monkeypatch.setattr(fetch, "FileDownloader", Downloader)
    monkeypatch.setattr(fetch, "get_config", lambda: Mock(zsxq_cookie="cookie"))
    processed = Mock()
    monkeypatch.setattr(fetch, "_process_one_report", processed)
    assert fetch.download_next("g")["failed"] == 1
    processed.assert_not_called()


def test_all_day_downloader_never_downloads_beside_a_round(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "queue_root", lambda: tmp_path)
    monkeypatch.setattr(fetch, "download_next", lambda group: {"total": 1, "success": 1, "failed": 0})
    service = scheduler.ZSXQDownloadScheduler()
    assert service._download("g")["success"] == 1
    with file_lock(tmp_path / "report-round.lock"):
        assert service._download("g") == {"status": "busy"}


def test_all_day_downloader_spaces_attempts_and_repeats_an_empty_round_in_an_hour(monkeypatch):
    config = Mock(zsxq_group_id="g", get=lambda key, default=None: default)
    monkeypatch.setattr(scheduler, "get_config", lambda: config)
    monkeypatch.setattr(scheduler.random, "uniform", lambda low, high: 200)
    outcomes = iter([{"total": 1, "failed": 1}, {"status": "busy"}, {"total": 1, "success": 1},
                     {"total": 0, "success": 0, "failed": 0}, {"paused": True}, {"total": 1, "success": 1}])
    service = scheduler.ZSXQDownloadScheduler()
    monkeypatch.setattr(service, "_download", lambda group: next(outcomes))
    waits = []

    async def wait(seconds):
        waits.append(seconds)
        if len(waits) == 6:
            service._stop.set()

    monkeypatch.setattr(service, "_wait", wait)
    asyncio.run(service._loop())
    assert [round(seconds) for seconds in waits] == [400, 60, 200, 3600, 3600, 200]


def test_an_empty_queue_reads_the_newest_page_of_the_list_before_waiting(monkeypatch):
    calls = []

    class Downloader:
        def __init__(self, *args):
            pass

        def download_retry(self, limit):
            calls.append("retry")
            return {"total": 0, "success": 0, "failed": 0}

        def download_pending(self, max_files):
            calls.append("pending")
            return {"total": 0, "success": 0, "failed": 0}

        def collect_files(self, max_pages):
            calls.append(("list", max_pages))
            return {"total": 20, "new": 0}

        def close(self):
            pass

    monkeypatch.setattr(fetch, "FileDownloader", Downloader)
    monkeypatch.setattr(fetch, "get_config", lambda: Mock(zsxq_cookie="cookie"))
    assert fetch.download_next("g") == {"total": 0, "success": 0, "failed": 0}
    assert calls == ["retry", "pending", ("list", 1), "pending"]      # one page, newest first: one request


def test_offpeak_report_is_parsed_before_it_is_analyzed(monkeypatch):
    from workflows.reports import offpeak_jobs

    order = []
    monkeypatch.setattr("tools.finance.report_analysis.load_report",
                        lambda _: order.append("load") or {"file_name": "note.pdf", "analysis_status": "none"})
    monkeypatch.setattr("tools.finance.report_meta_analysis.analyze_report_meta",
                        lambda *args: order.append("meta"))
    monkeypatch.setattr("skills.report.parse.parse_report", lambda _: order.append("parse") or False)
    monkeypatch.setattr(offpeak_jobs, "_extract_batch", lambda *args: order.append("batch"))
    offpeak_jobs._extract_report(7)
    assert order == ["load", "meta", "parse", "batch"]
