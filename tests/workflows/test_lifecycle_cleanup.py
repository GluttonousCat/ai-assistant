import asyncio
from types import SimpleNamespace

import pytest

from jobs import lifecycle, quant_worker
from tests.conftest import lifespan_scheduler_factories
from tools.auth import users


def test_shutdown_cleans_started_jobs_on_application_error_and_continues_after_stop_failure(
    monkeypatch,
):
    calls = []

    async def worker(stop):
        await stop.wait()
        calls.append("worker-stop")

    def scheduler(name, *, failed_start=False, failed_stop=False):
        def start():
            calls.append(name + "-start")
            if failed_start:
                raise RuntimeError("start")

        async def stop():
            calls.append(name + "-stop")
            if failed_stop:
                raise RuntimeError("stop")

        return SimpleNamespace(start=start, stop=stop)

    monkeypatch.setattr(
        lifecycle,
        "get_config",
        lambda: SimpleNamespace(get=lambda key, default: default),
    )
    monkeypatch.setattr(users, "ensure_auth_schema", lambda: None)
    monkeypatch.setattr(quant_worker, "run_worker", worker)
    failures = {"intraday": {"failed_start": True}, "digest": {"failed_stop": True}}
    for module, name, label in lifespan_scheduler_factories():
        monkeypatch.setattr(
            module, name,
            lambda label=label, failed=failures.get(label, {}): scheduler(label, **failed),
        )

    async def scenario():
        async with lifecycle.lifespan(SimpleNamespace(state=SimpleNamespace())):
            raise ValueError("application failure")

    with pytest.raises(ValueError, match="application failure"):
        asyncio.run(scenario())
    assert calls == [
        "scheduler-start",
        "intraday-start",
        "probe-start",
        "limit_board-start",
        "digest-start",
        "midday-start",
        "report_digest-start",
        "zsxq-start",
        "download-start",
        "offpeak-start",
        "worker-stop",
        "offpeak-stop",
        "download-stop",
        "zsxq-stop",
        "report_digest-stop",
        "midday-stop",
        "digest-stop",
        "limit_board-stop",
        "probe-stop",
        "scheduler-stop",
    ]
