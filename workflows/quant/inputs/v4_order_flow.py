"""Freeze Tushare daily order flow and traded-float measures for a declared panel."""

import argparse
from datetime import date
from pathlib import Path
import time
from uuid import uuid4

import numpy as np
import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from workflows.quant.studies.provenance import digest, freeze


logger = get_logger(__name__)
FIELDS = dict(
    moneyflow=(
        "buy_lg_amount",
        "sell_lg_amount",
        "buy_elg_amount",
        "sell_elg_amount",
        "net_mf_amount",
    ),
    daily_basic=("circ_mv", "turnover_rate", "turnover_rate_f", "volume_ratio"),
)


def fetch_table(api, name, day):
    codes = set()
    pages = []
    columns = ["ts_code", "trade_date", *FIELDS[name]]
    while True:
        page = api.query(
            name,
            trade_date=day.replace("-", ""),
            fields=",".join(columns),
            limit=5900,
            offset=len(codes),
        )
        if page is None or (page.empty and not codes):
            raise ValueError(f"Missing {name} session: {day}")
        if page.empty:
            break
        if (
            page.ts_code.isna().any()
            or page.ts_code.duplicated().any()
            or codes.intersection(page.ts_code)
            or not pd.to_datetime(page.trade_date).eq(pd.Timestamp(day)).all()
        ):
            raise ValueError(f"Invalid dates or duplicate codes: {name} {day}")
        codes.update(page.ts_code)
        pages.append(page[columns])
        if len(page) < 5900:
            break
    frame = (
        pd.concat(pages, ignore_index=True)
        .drop(columns="trade_date")
        .set_index("ts_code")
    )
    return frame.apply(pd.to_numeric, errors="raise").astype(float)


def capture(panel):
    import core.net  # noqa: F401
    import tushare as ts

    spec = read_json(panel / "manifest.json", strict=True)
    shared = panel.parent / "v4_order_flow" / str(date.fromisoformat(spec["end"]).year)
    shared.mkdir(parents=True, exist_ok=True)
    provider = ts.pro_api(get_config().tushare_token, timeout=20)
    with file_lock(shared / "capture.lock") as acquired:
        if not acquired:
            raise RuntimeError("Another order flow capture is in progress")
        receipts = {}
        for n, day in enumerate(spec["calendar"], 1):
            file = shared / (day + ".pkl")
            receipt = read_json(file.with_suffix(".json"), strict=True)
            if not receipt:
                tables = {}
                for name in FIELDS:
                    for attempt in range(4):
                        try:
                            tables[name] = fetch_table(provider, name, day)
                            break
                        except Exception:
                            if attempt == 3:
                                raise
                            time.sleep(2**attempt)
                    time.sleep(0.35)
                frame = pd.concat(tables.values(), axis=1).sort_index()
                pending = shared / (uuid4().hex + ".pending")
                try:
                    frame.to_pickle(pending)
                    pending.replace(file)
                finally:
                    pending.unlink(missing_ok=True)
                receipt = dict(
                    rows={k: len(f) for k, f in tables.items()}, sha256=digest(file)
                )
                write_json(file.with_suffix(".json"), receipt)
            if digest(file) != receipt["sha256"]:
                raise ValueError(f"Changed order flow archive for {day}")
            receipts[day] = receipt
            if n % 30 == 0:
                logger.info(
                    "Captured daily order flow for %s/%s sessions",
                    n,
                    len(spec["calendar"]),
                )
        freeze(
            panel / "order_flow.json",
            dict(
                source="tushare.moneyflow + daily_basic",
                year=shared.name,
                panel=digest(panel / "manifest.json"),
                sessions=receipts,
            ),
        )


def load(panel):
    spec = read_json(panel / "manifest.json", strict=True)
    info = read_json(panel / "order_flow.json", strict=True)
    if info["panel"] != digest(panel / "manifest.json") or set(info["sessions"]) != set(
        spec["calendar"]
    ):
        raise ValueError("Order flow and quote dates differ")
    frames = {}
    for day, meta in info["sessions"].items():
        file = panel.parent / "v4_order_flow" / info["year"] / (day + ".pkl")
        if digest(file) != meta["sha256"]:
            raise ValueError(f"Changed order flow data: {day}")
        frames[pd.Timestamp(day)] = pd.read_pickle(file)
    return pd.concat(frames, names=["day", "code"]).replace([np.inf, -np.inf], np.nan)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panels", type=Path, nargs="+")
    for folder in parser.parse_args().panels:
        capture(folder)
