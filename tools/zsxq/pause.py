# -*- encoding: utf-8 -*-
"""Leaves the group's servers alone once they have refused the account.

Every crawler and downloader, in the service or on the command line, shares one
small file under output/. While it records a pause no request leaves; the pause
lifts when the cookie has changed, when its time is up, or by ``resume()``.
The cookie itself is never written down, only a digest of it.
"""
import hashlib
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

from core.config import get_config
from core.local_state import read_json, write_json
from core.logger import get_logger
from core.offpeak import local_time
from core.paths import PathManager

logger = get_logger(__name__)

REFUSED = (401, 403, 405)     # the cookie is not accepted, or the account or endpoint is refused
HOST = "zsxq.com"


class Paused(RuntimeError):
    """Raised in place of a request while a pause is in force."""


def _file() -> Path:
    return Path(PathManager().output_dir) / "zsxq-paused.json"


def _digest() -> str:
    return hashlib.sha256(get_config().zsxq_cookie.encode("utf-8")).hexdigest()[:16]


def _over(until) -> bool:
    try:
        return local_time() >= local_time(datetime.fromisoformat(until))
    except (TypeError, ValueError):
        return True               # a time that cannot be read never holds the pause


def state() -> dict | None:
    """The pause in force, or None; one that has run out is cleared here."""
    record = read_json(_file())
    if not record:
        return None
    changed = record.get("cookie") is not None and record["cookie"] != _digest()
    if not changed and not (record.get("until") and _over(record["until"])):
        return record
    logger.info("cookie 已更新, 恢复星球请求" if changed else f"星球请求的暂停已到期 {record['until']}, 恢复")
    _file().unlink(missing_ok=True)
    return None


def pause(reason: str, until: str | None = None) -> dict:
    """Record why the group's servers are being left alone; when it began stays."""
    record = state() or {"since": local_time().isoformat(timespec="seconds")}
    record.update(reason=reason, cookie=_digest(), until=until or record.get("until"))
    write_json(_file(), record)
    logger.warning(f"星球请求已暂停: {reason}。更新 cookie、暂停到期或手动恢复之前不再发送任何星球请求")
    return record


def resume() -> dict | None:
    """Lift the pause by hand; returns what it was."""
    record = read_json(_file())
    _file().unlink(missing_ok=True)
    if record:
        logger.info("星球请求已恢复 (手动)")
    return record or None


class ZSXQSession(requests.Session):
    """The one door to the group's servers. It stays shut while a pause is in force
    and shuts itself the moment a response says the account is refused."""

    def request(self, method, url, **kwargs):
        host = urlsplit(str(url)).hostname or ""
        ours = host == HOST or host.endswith("." + HOST)
        if ours and state():
            raise Paused("星球请求已暂停, 未发送")
        response = super().request(method, url, **kwargs)
        if ours and response.status_code in REFUSED:
            pause(f"HTTP {response.status_code} {method.upper()} {urlsplit(str(url)).path}")
        return response
