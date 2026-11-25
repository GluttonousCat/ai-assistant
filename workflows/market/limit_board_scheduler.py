"""Refresh closing stock pools independently of strategy and email jobs."""

import asyncio
from datetime import datetime, time, timedelta

from core.config import get_config
from core.logger import get_logger
from tools.kline.calendar import is_trading_day
from tools.market.limit_snapshots import PUBLISH_HOUR
from tools.market.refresh_clock import SHANGHAI, expected_date, market_now
from workflows.market.sync_limit_board import refresh_limit_board
from workflows.runtime.scheduled_task import ScheduledTask

logger = get_logger(__name__)


def _next_close(now):
    slot = datetime.combine(now.date(), time(PUBLISH_HOUR), SHANGHAI)
    while slot <= now or not is_trading_day(slot.date()):
        slot += timedelta(days=1)
    return slot


class LimitBoardScheduler(ScheduledTask):
    def __init__(self):
        super().__init__("涨停看板")

    @property
    def enabled(self):
        return get_config().get("schedule.enabled", True)

    async def _loop(self):
        current = None
        attempts = 0
        while not self._stop.is_set():
            now = market_now()
            target = expected_date(now, hour=PUBLISH_HOUR, minute=0)
            if target != current:
                current, attempts = target, 0
            if target and attempts < 4:
                try:
                    self.last_result = await asyncio.to_thread(refresh_limit_board, target)
                except Exception as error:
                    logger.warning("涨停看板调度失败: %s", type(error).__name__)
                    self.last_result = {"status": "error"}
                attempts = 4 if self.last_result["status"] == "complete" else attempts + 1
            now = market_now()
            self.next_run = _next_close(now)
            if target and attempts < 4:
                self.next_run = min(self.next_run, now + timedelta(minutes=30))
            await self._wait((self.next_run - now).total_seconds())


_scheduler = LimitBoardScheduler()


def get_limit_board_scheduler():
    return _scheduler
