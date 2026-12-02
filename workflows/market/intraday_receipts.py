"""Retire per-stock restart receipts, never the published intraday archive."""
from datetime import date, datetime, timedelta
from pathlib import Path
import re
import stat

from core.local_state import file_lock, read_json
from core.logger import get_logger
from tools.market.refresh_clock import market_time
from workflows.market.collect_intraday import SLOTS

logger = get_logger(__name__)
_RUN = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})")
_STOCK_FILE = re.compile(r"(\d{6}\.(?:SH|SZ|BJ))\.json")
_RECEIPT_FIELDS = {"ts_code", "status", "rows", "last_bar", "discarded_later", "error_type"}


def _plain(path, kind):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # On Windows a directory junction need not be reported as a symlink.
    return kind(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _archived_json(path):
    if not _plain(path, stat.S_ISREG):
        return {}
    value = read_json(path, strict=True)
    return value if isinstance(value, dict) else {}


def _stamp(value):
    return market_time(datetime.fromisoformat(value))


def _prune_round(folder, now, end, latest, retry_delay, stopping):
    bars = folder / "bars"
    lock = folder / "collection.lock"
    if not _plain(bars, stat.S_ISDIR) or not _plain(lock, stat.S_ISREG):
        return 0
    with file_lock(lock) as acquired:
        if not acquired or not _plain(bars, stat.S_ISDIR):
            return 0
        scheduled = _archived_json(folder / "scheduled.json")
        if scheduled.get("status") != "complete" or scheduled.get("run_id") != folder.name:
            return 0
        updated = _stamp(scheduled.get("updated_at", ""))
        retry_at = scheduled.get("retry_at")
        if not end <= updated <= now - retry_delay or (retry_at and _stamp(retry_at) > now):
            return 0
        report = _archived_json(folder / "report.json")
        if report.get("run_id") != folder.name or _stamp(report.get("as_of", "")) != end or end > latest:
            return 0
        audit = _archived_json(folder / "audit.json")
        manifest = _archived_json(folder / "collection.json")
        identity = end.date().isoformat(), end.strftime("%H:%M")
        if manifest.get("limited") or any((row.get("day"), row.get("cutoff")) != identity for row in (audit, manifest)):
            return 0
        universe = manifest["universe"]
        members = {row["ts_code"] for row in universe}
        failed = audit["failed"]
        failures = {row["ts_code"] for row in failed}
        complete = audit["complete"]
        if (
            not members or len(members) != len(universe) or audit.get("total") != len(members)
            or len(failures) != len(failed) or not failures <= members
            or type(complete) is not int or complete + len(failures) != len(members)
            or complete * 100 < 95 * len(members)
        ):
            return 0
        receipts = []
        for path in bars.iterdir():
            if stopping():
                return 0
            match = _STOCK_FILE.fullmatch(path.name)
            if not match or match[1] not in members or not _plain(path, stat.S_ISREG):
                return 0  # Unexpected files, nested directories or links: leave the round intact.
            code = match[1]
            receipt = read_json(path, strict=True)
            if not isinstance(receipt, dict):
                return 0
            rows = receipt.get("rows")
            if (
                receipt.keys() - _RECEIPT_FIELDS or receipt.get("ts_code") != code
                or receipt.get("status") != ("error" if code in failures else "ok")
                or type(rows) is not int or not 0 <= rows <= 4
            ):
                return 0
            receipts.append(path)
        removed = 0
        for path in receipts:
            if stopping():
                return removed  # An interrupted pass is safe to resume; archives stay in place.
            path.unlink()
            removed += 1
        bars.rmdir()
        return removed


def prune_expired_receipts(root, now, *, retry_seconds, stopping=lambda: False):
    """Delete only cache files from completed, published rounds of an earlier Shanghai date."""
    root = Path(root)
    now = market_time(now)
    if not _plain(root, stat.S_ISDIR):
        return 0
    latest = _archived_json(root / "latest.json").get("as_of")
    if not latest:
        return 0
    latest = _stamp(latest)
    retry_delay = timedelta(seconds=retry_seconds)
    removed = 0
    for folder in root.iterdir():
        if stopping():
            break
        match = _RUN.fullmatch(folder.name)
        if not match or f"{match[2]}:{match[3]}" not in SLOTS:
            continue
        try:
            day = date.fromisoformat(match[1])
            if day >= now.date() or not _plain(folder, stat.S_ISDIR):
                continue
            end = _stamp(f"{day} {match[2]}:{match[3]}:00")
            removed += _prune_round(folder, now, end, latest, retry_delay, stopping)
        except (OSError, ValueError, TypeError, KeyError) as error:
            logger.warning("盘中采集回执清理跳过 %s: %s", folder.name, type(error).__name__)
    return removed
