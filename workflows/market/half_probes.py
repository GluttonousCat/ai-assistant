"""Publish independent half-hour observations without changing the hourly release clock."""
import argparse
import asyncio
from datetime import datetime, timedelta
from functools import lru_cache

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.observability import observed
from skills.trend.half_probe import HALF_SLOTS, half_hour_probes
from skills.trend.probe_sentiment import PROBE_POLICY_REVISION, probe_market_tape
from storage.repositories.intraday_watch import root
from storage.repositories.trend import save_adjustments
from tools.kline.calendar import get_last_trading_day, is_trading_day
from tools.market.adjustments import fetch_adjustments
from tools.market.refresh_clock import market_now
from tools.market.trend_data import load_dashboard, scan_half_inputs, scan_inputs, tracking_days, visible_close_snapshot
from workflows.market.collect_intraday import SLOTS, _collect_halves, session_manifest
from workflows.runtime.scheduled_task import ScheduledTask

logger = get_logger(__name__)


def _prior_policy(day, previous, replay):
    opened = pd.Timestamp(f"{day} 09:30", tz="Asia/Shanghai")
    snapshot = visible_close_snapshot(day, opened.to_pydatetime())
    if replay and (not snapshot or str(snapshot["as_of"])[:10] != previous):
        days = tracking_days(f"{previous} 15:00")
        if days and str(days[0]["as_of"])[:10] == previous:
            snapshot = load_dashboard(days[0]["run_id"], False)
    if snapshot and str(snapshot["as_of"])[:10] == previous:
        return snapshot["metadata"].get("market_policy", {}), snapshot["run_id"]
    return {}, None


@observed("intraday_half_probe", "30F提前观察与试仓评估")
def publish(day, slot, *, replay=False):
    now = market_now()
    if slot not in HALF_SLOTS or not is_trading_day(pd.Timestamp(day).date()):
        raise ValueError("Invalid half-hour session")
    if pd.Timestamp(f"{day} {slot}", tz="Asia/Shanghai") > now or not replay and day != str(now.date()):
        raise ValueError("Expected a completed live half-hour")
    base = root()
    folder = base / "half_probes"
    stamp = f"{day} {slot}:00"
    path = folder / f"{day}_{slot.replace(':', '')}.json"
    with file_lock(folder / "publish.lock") as acquired:
        if not acquired:
            return
        latest = read_json(folder / "latest.json")
        if not replay and latest.get("as_of", "") >= stamp and path.exists():
            return
        if replay and path.exists() and not read_json(path, strict=True).get("historical_replay"):
            raise ValueError("Historical replay cannot overwrite a live observation")
        if replay:
            manifest = read_json(base / f"{day}_1500" / "collection.json", strict=True)
        else:
            manifest = session_manifest(base, day)
        members = manifest["universe"]
        if not replay:
            if slot in SLOTS:
                if not (base / f"{day}_{slot.replace(':', '')}" / "audit.json").exists():
                    return
            else:
                factors = fetch_adjustments(day=day)
                if factors.empty:
                    raise ValueError("Missing current adjustment factors")
                save_adjustments(factors)
                with _collect_halves(members, day, slot, now, set(factors.ts_code), 4, timeout=None):
                    pass
        previous = str(get_last_trading_day(day))
        policy, source = _prior_policy(day, previous, replay)
        start = str((pd.Timestamp(day) - pd.Timedelta(days=55)).date())
        names = {m["ts_code"]: m["name"] for m in members}
        codes = list(names)
        tape = probe_market_tape(scan_half_inputs(codes, previous, stamp), members, previous,
                                 [f"{day} {s}" for s in HALF_SLOTS if s <= slot])
        events, covered = [], 0
        anchor = f"{previous} 15:00" if slot == "10:00" else f"{day} {max(s for s in SLOTS if s <= slot)}"
        for i in range(0, len(codes), 200):
            batch = codes[i:i+200]
            half = scan_half_inputs(batch, start, stamp)
            hour = scan_inputs(batch, start, stamp)
            if hour.empty or half.empty:
                continue
            valid = set(half.loc[half.bar_end.eq(pd.Timestamp(stamp)), "ts_code"]) & set(
                hour.loc[hour.bar_end.eq(pd.Timestamp(anchor)), "ts_code"])
            covered += len(valid)
            events.extend(half_hour_probes(hour[hour.ts_code.isin(valid)], half[half.ts_code.isin(valid)],
                                           day, slot, previous, policy, tape))
        if not members or covered < .90 * len(members):
            raise ValueError(f"30F行情覆盖不足 {covered}/{len(members)}")
        for event in events:
            event["name"] = names[event["ts_code"]]
        report = dict(as_of=stamp, daily_as_of=f"{previous} 15:00", run_id=path.stem, start=start,
                      historical_replay=replay, policy_source=source, market_tape=tape,
                      prior_policy_state=policy.get("state"), probe_policy_revision=PROBE_POLICY_REVISION,
                      covered=covered, universe=len(members), data=events)
        write_json(path, report)
        if stamp >= latest.get("as_of", ""):
            write_json(folder / "latest.json", report)
        return len(events)


class ProbeScheduler(ScheduledTask):
    def __init__(self):
        super().__init__("intraday-half-probes")

    @property
    def enabled(self):
        cfg = get_config()
        return str(cfg.env("INTRADAY_WATCH_ENABLED", cfg.get("intraday_watch.enabled", True))).lower() in ("true", "1", "yes")

    async def _loop(self):
        done = None
        while not self._stop.is_set():
            now = market_now()
            day = str(now.date())
            settled = now - timedelta(seconds=120)
            slots = [s for s in HALF_SLOTS if s <= settled.strftime("%H:%M")] if settled.date() == now.date() else []
            delay = 30
            if slots and is_trading_day(now.date()) and done != (day, slots[-1]):
                slot = slots[-1]
                try:
                    await asyncio.to_thread(publish, day, slot)
                    if (root() / "half_probes" / f"{day}_{slot.replace(':', '')}.json").exists():
                        done = (day, slot)
                except Exception as error:
                    logger.warning("30F观察更新失败 %s %s: %s", day, slot, type(error).__name__)
                    delay = 120
            await self._wait(delay)


@lru_cache(maxsize=1)
def get_probe_scheduler():
    return ProbeScheduler()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("day", type=lambda s: datetime.strptime(s, "%Y-%m-%d").date().isoformat())
    parser.add_argument("--slot", choices=HALF_SLOTS, default="15:00")
    args = parser.parse_args()
    print(publish(args.day, args.slot, replay=True))
