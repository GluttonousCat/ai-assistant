"""One scheduler lifecycle: a loop that dies is logged, a stopped one stays quiet."""
import asyncio
from unittest.mock import Mock

from workflows.runtime import scheduled_task


def test_a_dead_loop_is_logged_and_a_stopped_one_is_not(monkeypatch):
    seen = Mock()
    monkeypatch.setattr(scheduled_task, "logger", seen)

    class Dies(scheduled_task.ScheduledTask):
        enabled = True

        async def _loop(self):
            raise RuntimeError("no available data for year 2027")

    class Ends(scheduled_task.ScheduledTask):
        enabled = True

        async def _loop(self):
            return

    class Waits(scheduled_task.ScheduledTask):
        enabled = True

        async def _loop(self):
            await self._wait(3600)

    async def run():
        dies, ends, waits = Dies("dies"), Ends("ends"), Waits("waits")
        for task in (dies, ends, waits):
            task.start()
        await asyncio.sleep(0.05)
        assert (dies.running, ends.running, waits.running) == (False, False, True)
        await waits.stop()
        assert waits.running is False

    asyncio.run(run())
    errors = [call.args[0] % call.args[1:] for call in seen.error.call_args_list]
    assert errors == [
        "dies 调度循环 异常终止: RuntimeError: no available data for year 2027",
        "ends 调度循环意外返回, 不再触发",
    ]


def test_a_task_that_is_cancelled_or_ends_well_is_not_reported(monkeypatch):
    seen = Mock()
    monkeypatch.setattr(scheduled_task, "logger", seen)

    async def run():
        cancelled = asyncio.create_task(asyncio.sleep(3600))
        cancelled.cancel()
        try:
            await cancelled
        except asyncio.CancelledError:
            pass
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        return cancelled, done

    cancelled, done = asyncio.run(run())
    scheduled_task.report_dead_task("x", cancelled)
    scheduled_task.report_dead_task("x", done)
    assert not seen.error.called


def test_the_daily_scheduler_shares_the_lifecycle_and_honours_its_switch(monkeypatch):
    from workflows.market import daily_scheduler

    started = []

    class Job(daily_scheduler.DailySyncScheduler):
        async def _loop(self):
            started.append(asyncio.current_task().get_name())
            await self._wait(3600)

    async def run(job):
        job.start()
        await asyncio.sleep(0)               # let the loop begin before reading the task name
        running, name = job.running, (started or [None])[0]
        await job.stop()
        return running, name, job.running

    assert asyncio.run(run(Job())) == (True, "daily-sync", False)

    monkeypatch.setattr(daily_scheduler, "_cfg", lambda: {"schedule.enabled": False})
    off = Job()
    off.start()
    assert started == ["daily-sync"] and off.running is False
