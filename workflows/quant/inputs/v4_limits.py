"""Freeze full-market Tushare price limits by session for local portfolio replays."""

import argparse
from io import BytesIO
import json
from pathlib import Path
import time
from uuid import uuid4

import numpy as np
import pandas as pd

from core.config import get_config
from core.local_state import file_lock, write_json
from core.logger import get_logger
from tools.market.backtest_data import input_dates
from workflows.quant.studies.provenance import digest, freeze

logger = get_logger(__name__)
FIELDS = ["ts_code", "trade_date", "up_limit", "down_limit"]


def fetch_session(provider, day):
    pages = []
    seen = set()
    offset = 0
    while True:
        frame = provider.stk_limit(
            trade_date=day.strftime("%Y%m%d"),
            fields=",".join(FIELDS),
            limit=5800,
            offset=offset,
        )
        if frame is None:
            raise ValueError("Empty price limit response")
        codes = set(frame.ts_code)
        if seen & codes or frame.ts_code.duplicated().any():
            raise ValueError(f"Overlapping price limit pages for {day}")
        seen.update(codes)
        pages.append(frame)
        if len(frame) < 5800:
            break
        offset += len(frame)
    rows = pd.concat(pages, ignore_index=True)[FIELDS].copy()
    if (
        rows.empty
        or rows.ts_code.isna().any()
        or rows.ts_code.duplicated().any()
        or not pd.to_datetime(rows.trade_date.astype(str)).eq(pd.Timestamp(day)).all()
    ):
        raise ValueError(f"Incomplete or misaligned real price limits for {day}")
    for k in ("up_limit", "down_limit"):
        rows[k] = pd.to_numeric(rows[k], errors="raise")
    rows["trade_date"] = day.isoformat()
    return rows.sort_values("ts_code")


def capture(folder, start, end):
    import tushare as ts
    import core.net  # noqa: F401

    provider = ts.pro_api(get_config().tushare_token, timeout=20)
    calendar, _, _ = input_dates(start, end)
    if not calendar or str(calendar[-1]) != end:
        raise ValueError("End must be an exchange session")
    out = Path(folder) / "limits"
    out.mkdir(parents=True, exist_ok=True)
    with file_lock(out / "capture.lock") as acquired:
        if not acquired:
            raise BlockingIOError("Another price limit capture is active")
        files = {}
        for n, day in enumerate(calendar, 1):
            name = f"{day}.csv.gz"
            dest, receipt = out / name, out / f"{day}.json"
            if receipt.exists():
                entry = json.loads(receipt.read_text(encoding="utf-8"))
                if digest(dest) != entry["sha256"]:
                    raise ValueError(f"Frozen price limit capture changed on {day}")
            else:
                for attempt in range(4):
                    try:
                        rows = fetch_session(provider, day)
                        break
                    except Exception:
                        if attempt == 3:
                            raise
                        time.sleep(2**attempt)
                temporary = out / f"{uuid4().hex}.tmp"
                try:
                    rows.to_csv(temporary, index=False, compression="gzip")
                    temporary.replace(dest)
                finally:
                    temporary.unlink(missing_ok=True)
                entry = dict(sha256=digest(dest), rows=len(rows))
                write_json(receipt, entry)
                time.sleep(0.4)
            files[name] = entry
            if n % 20 == 0 or n == len(calendar):
                logger.info("Full-market daily limits %s/%s", n, len(calendar))
        freeze(
            out / "manifest.json",
            dict(source="tushare.stk_limit", start=start, end=end, files=files),
        )


def load_limits(folder):
    from hashlib import sha256

    import gzip

    out = Path(folder) / "limits"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    frames = []
    for name, meta in manifest["files"].items():
        content = (out / name).read_bytes()
        if sha256(content).hexdigest() != meta["sha256"]:
            raise ValueError(f"Unverified price limits: {name}")
        frame = pd.read_csv(
            BytesIO(gzip.decompress(content)), parse_dates=["trade_date"]
        )
        if len(frame) != meta["rows"]:
            raise ValueError(f"Price limit row count changed: {name}")
        frames.append(frame)
    limits = pd.concat(frames, ignore_index=True)
    valid = (
        np.isfinite(limits.up_limit)
        & np.isfinite(limits.down_limit)
        & limits.up_limit.gt(limits.down_limit)
        & limits.down_limit.gt(0)
    )
    return (
        limits.loc[valid]
        .set_index(["ts_code", "trade_date"], verify_integrity=True)
        .sort_index()
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--start", default="2026-01-01")
    parser.add_argument("--end", required=True)
    args = parser.parse_args()
    capture(args.folder, args.start, args.end)
