"""
Daily incremental data-sync scheduler (asyncio background task; scheduler lives as
long as the backend does).

Schedule rules:
- Runs on every trading day at 17:00 Asia/Shanghai.
- Incremental: last 5 trading days of quotes (daily/daily_basic/adj_factor) + current
  week's financials
- Native 60F gap repair, coverage audit and atomic trend snapshot publication
- Idempotent overlap upserts; failures retry every 30 minutes, up to three times

Design:
- asyncio task attached to the FastAPI lifespan
- Pure standard library, no external deps (no APScheduler, avoiding network-install
  failures)
- Manual trigger endpoint supported: /admin/sync-today
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Optional

from core.config import get_config as _cfg
from core.logger import get_logger
from core.observability import observed
from tools.kline.calendar import is_trading_day
from tools.market.refresh_clock import SHANGHAI as SHANGHAI, market_time as _market_time

logger = get_logger(__name__)

# Configurable local-market clock, independent of the host operating-system zone.
SYNC_HOUR = int(_cfg().get("schedule.sync_hour", 17))
SYNC_MINUTE = int(_cfg().get("schedule.sync_minute", 0))
if not 0 <= SYNC_HOUR <= 23 or not 0 <= SYNC_MINUTE <= 59:
    raise ValueError("schedule.sync_hour/sync_minute超出合法范围")
# Financial-report announcement lookback (calendar days; covers weekend/holiday
# announcement pile-ups)
FIN_BACKFILL_DAYS = 10


@observed("financial_sync", "财务报表增量同步")
def _run_financial_incremental(days: int) -> dict:
    """Thread-pool entry: incremental financial-statement sync (blocking)."""
    from tools.market.sync_financial import run_financial_incremental

    return run_financial_incremental(days=days)


@observed("dividend_sync", "分红送转增量同步")
def _run_dividend_daily(days: int) -> int:
    """Thread-pool entry: per-day incremental dividends/bonus shares
    (3 channels x days days = 3*days calls)."""
    from tools.market.sync_financial import run_dividend_daily

    return run_dividend_daily(days=days)


@observed("disclosure_sync", "财报披露日期同步")
def _run_disclosure_daily(days: int) -> int:
    """Thread-pool entry: per-day incremental report disclosure dates
    (2 channels x days days)."""
    from tools.market.sync_financial import run_disclosure_daily

    return run_disclosure_daily(days=days)


@observed("index_daily_sync", "指数日K增量同步")
def _run_index_incremental(target: date) -> dict:
    from tools.market.sync_index import refresh_index_bars

    return refresh_index_bars(target)


def _run_intraday_30f(target: date) -> dict:
    """Thread-pool entry: audited 30F gap repair, isolated from the 60F pipeline."""
    from workflows.market.sync_intraday_30f import run_incremental

    return run_incremental(target)


def _run_intraday_15f_index(target: date) -> dict:
    """Thread-pool entry: audited 15F index windows, isolated from the stock pipelines."""
    from workflows.market.sync_intraday_15f_index import run

    return run(target)


class DailySyncScheduler:
    """Daily incremental-sync scheduler."""

    def __init__(self):
        self._task: Optional[asyncio.Task] = None
        self._manual_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self.last_run: Optional[datetime] = None
        self.last_result: Optional[dict] = None
        self._run_lock = asyncio.Lock()
        self._retry_at: Optional[datetime] = None
        self._retry_count = 0
        self._retry_target: Optional[date] = None

    def _next_run_time(self, now: Optional[datetime] = None) -> datetime:
        """Next trading-day slot in Shanghai time, including weekends/holidays."""
        now = _market_time(now)
        target = now.replace(
            hour=SYNC_HOUR, minute=SYNC_MINUTE, second=0, microsecond=0
        )
        if now >= target:
            target += timedelta(days=1)
        while not is_trading_day(target.date()):
            target += timedelta(days=1)
        if self._retry_at is not None:
            return min(target, self._retry_at)
        return target

    def _seconds_until(self, target: datetime) -> float:
        return max(0.0, (_market_time(target) - _market_time()).total_seconds())

    async def _run_sync(
        self,
        include_financial: bool = True,
        start: Optional[date] = None,
        end: Optional[date] = None,
        refresh_quotes: bool = True,
    ) -> dict:
        """Serialize scheduled/manual runs; IO stays off the HTTP event loop."""
        async with self._run_lock:
            return await self._run_sync_locked(include_financial, start, end, refresh_quotes)

    def _record_retry(self, end, result):
        if self._retry_target != end:
            self._retry_target, self._retry_count = end, 0
        self._retry_at = None
        if (result.get("status") != "complete"
                or result.get("index_daily", {}).get("status", "complete") != "complete"
                or result.get("intraday_15f_index", {}).get("status", "complete") != "complete"
                or result.get("intraday_30f", {}).get("status", "complete") != "complete"):
            self._retry_count += 1
            if self._retry_count <= 3:
                self._retry_at = _market_time() + timedelta(minutes=30)
                logger.warning("股票、指数日K、15F指数或30F行情未完成，30分钟后第%s次重试", self._retry_count)
        else:
            self._retry_count = 0

    async def _run_sync_locked(self, include_financial=True, start=None, end=None, refresh_quotes=True):
        from workflows.market.refresh import refresh

        end = end or self._expected_latest_trade_date()
        if end is None:
            raise ValueError("无法确定已完成交易日")
        result = {"status": "complete", "target": end.isoformat()}
        if refresh_quotes:
            try:
                result = await asyncio.to_thread(refresh, end, start=start)
            except Exception as error:
                logger.exception("行情更新异常")
                result = {"status": "error", "error": str(error)}
        for key, label, run_stage in (
            ("index_daily", "指数日K同步", _run_index_incremental),
            ("intraday_15f_index", "指数15F分钟线增量", _run_intraday_15f_index),
            ("intraday_30f", "30F分钟线增量", _run_intraday_30f),
        ):
            try:
                result[key] = await asyncio.to_thread(run_stage, end)
            except Exception as error:
                logger.warning("%s异常: %s", label, type(error).__name__)
                result[key] = {"status": "error", "error_type": type(error).__name__}
        self._record_retry(end, result)

        # On an incomplete market refresh, return to the retry loop immediately.
        # Financial backfills must not consume the 30-minute retry window.
        if include_financial and result.get("status") == "complete":
            try:
                fin_result = await asyncio.to_thread(
                    _run_financial_incremental, FIN_BACKFILL_DAYS
                )
                if isinstance(result, dict):
                    result["financial"] = fin_result
            except Exception as e:
                logger.error(f"财报增量同步异常: {e}")
                if isinstance(result, dict):
                    result["financial"] = {"error": str(e)}

            # Dividend/bonus-share increment: per-day batch over three channels
            # (ann_date/imp_ann_date/ex_date), 6 calls per day
            try:
                div_rows = await asyncio.to_thread(_run_dividend_daily, 2)
                if isinstance(result, dict):
                    result["dividend"] = div_rows
            except Exception as e:
                logger.error(f"分红增量同步异常: {e}")
                if isinstance(result, dict):
                    result["dividend"] = {"error": str(e)}

            # Disclosure-date increment: per-day over two channels (ann_date =
            # planned announcement/changes, actual_date = actual disclosure)
            try:
                dis_rows = await asyncio.to_thread(_run_disclosure_daily, 2)
                if isinstance(result, dict):
                    result["disclosure_date"] = dis_rows
            except Exception as e:
                logger.error(f"披露日期增量同步异常: {e}")
                if isinstance(result, dict):
                    result["disclosure_date"] = {"error": str(e)}

        # A slow startup catch-up or financial sync may cross today's slot.
        # Catch the newly due session now instead of sleeping until tomorrow.
        due = self._expected_latest_trade_date()
        if due is not None and due > end:
            self._retry_at = _market_time()
            self._retry_target, self._retry_count = due, 0
        self.last_run = _market_time()
        self.last_result = result
        logger.info(f"每日增量同步完成: {result}")
        return result

    @staticmethod
    def _expected_latest_trade_date(now: Optional[datetime] = None) -> Optional[date]:
        """
        Compute the latest trading date whose data 'should already be ingested':
        - At/after the configured market slot on a trading day -> today
        - Otherwise                     -> previous trading day
        """
        from tools.market.refresh_clock import expected_date

        return expected_date(_market_time(now), SYNC_HOUR, SYNC_MINUTE)

    async def _catchup_if_missed(self):
        """Check stocks, published snapshots and index coverage after a restart."""
        expected = self._expected_latest_trade_date()
        if expected is None:
            logger.warning("无法计算应有最新交易日, 跳过启动自检")
            return

        try:
            await self._resume_market(expected)
        except Exception as error:
            logger.exception("启动行情自检失败")
            self._record_retry(expected, {"status": "error", "error": str(error)})

    async def _resume_market(self, expected):
        from workflows.market.refresh import needs_refresh
        from workflows.market.sync_intraday_30f import needs_sync as needs_30f
        from workflows.market.sync_intraday_15f_index import needs_sync as needs_index_15f
        from tools.market.sync_index import pending_index_days

        missing = await asyncio.to_thread(needs_refresh, expected)
        missing_30f = await asyncio.to_thread(needs_30f, expected)
        missing_index_15f = await asyncio.to_thread(needs_index_15f, expected)
        if (missing or missing_30f or missing_index_15f
                or await asyncio.to_thread(pending_index_days, expected)):
            logger.info("行情自检: 补齐行情至 %s，需更新股票快照=%s，需补30F=%s，需补15F指数=%s",
                        expected, missing, missing_30f, missing_index_15f)
            await self._run_sync(include_financial=False, end=expected, refresh_quotes=missing)
        else:
            logger.info("行情自检: 股票日K/60F/30F/快照与指数日K/15F已完成至 %s", expected)
            self._record_retry(expected, {"status": "complete"})

    async def _loop(self):
        """Scheduling loop."""
        logger.info(f"增量同步调度器已启动 (每日 {SYNC_HOUR}:{SYNC_MINUTE:02d})")

        # Check all market stages; a fresh daily MAX cannot hide stale minutes.
        await self._catchup_if_missed()

        while not self._stop_event.is_set():
            next_run = self._next_run_time()
            wait = self._seconds_until(next_run)
            logger.info(f"下次增量同步: {next_run} (等待 {wait:.0f}s)")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
                break
            except asyncio.TimeoutError:
                try:
                    retry = self._retry_at is not None and next_run == self._retry_at
                    self._retry_at = None
                    if retry:
                        expected = self._expected_latest_trade_date()
                        if expected:
                            await self._resume_market(expected)
                    else:
                        await self._run_sync()
                except Exception:
                    logger.exception("定时增量同步失败；保留调度任务")
                    self._record_retry(
                        self._expected_latest_trade_date(), {"status": "error"}
                    )

    def status(self):
        return {
            "running": self._task is not None and not self._task.done(),
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "last_result": self.last_result,
            "next_run": self._next_run_time().isoformat(),
            "time_zone": "Asia/Shanghai",
            "updating": self._run_lock.locked(),
            "retry_count": self._retry_count,
        }

    def start(self):
        """Start the scheduler task."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())
            logger.info("每日增量调度器已启动")

    async def stop(self):
        """Stop the scheduler task."""
        self._stop_event.set()
        if self._task and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except asyncio.TimeoutError:
                self._task.cancel()
        logger.info("每日增量调度器已停止")

    async def trigger_now(self) -> dict:
        """Queue a background job; the admin HTTP request never fetches minutes."""
        if self._run_lock.locked() or (
            self._manual_task and not self._manual_task.done()
        ):
            return {"status": "busy"}
        self._manual_task = asyncio.create_task(self._run_sync())
        return {"status": "queued"}


# Singleton
_scheduler: Optional[DailySyncScheduler] = None


def get_scheduler() -> DailySyncScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = DailySyncScheduler()
    return _scheduler


def get_digest_scheduler():
    """Lifecycle composition entry; mail runs independently of quote/finance IO."""
    from workflows.market.digest_scheduler import get_digest_scheduler as get_digest

    return get_digest()


def get_intraday_scheduler():
    """Lifecycle composition entry for the independent closed-60F observer."""
    from workflows.market.intraday_scheduler import get_intraday_scheduler as get_intraday

    return get_intraday()
