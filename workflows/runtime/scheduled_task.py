"""Async task lifecycle shared by the market, report and mail schedules."""
import asyncio
from abc import ABC, abstractmethod

from core.logger import get_logger

logger = get_logger(__name__)


def report_dead_task(label: str, task: asyncio.Future) -> None:
    """Log a background task that ended with an exception.

    The task object stays referenced by its owner, so asyncio never reports the
    exception on its own; until 2026-11-30 a scheduler that died this way left
    no trace at all."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error("%s 异常终止: %s: %s", label, type(error).__name__, error,
                     exc_info=error)


class ScheduledTask(ABC):
    def __init__(self, name):
        self._name = name
        self._task = None
        self._stop = asyncio.Event()
        self.next_run = None
        self.last_result = None

    @property
    @abstractmethod
    def enabled(self) -> bool: ...

    @abstractmethod
    async def _loop(self): ...

    @property
    def running(self):
        return self._task is not None and not self._task.done()

    def start(self):
        if self.enabled and not self.running:
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name=self._name)
            self._task.add_done_callback(self._loop_ended)

    def _loop_ended(self, task):
        report_dead_task(f"{self._name} 调度循环", task)
        if not task.cancelled() and task.exception() is None and not self._stop.is_set():
            logger.error("%s 调度循环意外返回, 不再触发", self._name)

    async def _wait(self, seconds):
        if self._stop.is_set():
            return True
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=max(0, seconds))
            return True
        except asyncio.TimeoutError:
            return False

    async def stop(self):
        self._stop.set()
        try:
            if self.running:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=5)
        except asyncio.TimeoutError:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        finally:
            self.next_run = None
        logger.info("%s调度已停止", self._name)
