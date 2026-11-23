"""Freeze the local listed non-ST universe and daily/native intraday inputs by chunk."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
import time
from uuid import uuid4

import pandas as pd
from psycopg2 import InterfaceError, OperationalError

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from tools.market.backtest_data import (
    benchmarks,
    input_dates,
    market_breadth_inputs,
    quotes,
    workspace_availability,
)
from tools.market.refresh_clock import expected_date
from tools.market.trend_data import scan_universe
from tools.market.universe import board_of, risk_name
from workflows.quant.studies.provenance import digest

logger = get_logger(__name__)
START = "2026-01-01"
WARMUP = "2025-12-01"
FIVE = {"000300.SH", "000016.SH", "000905.SH", "000852.SH", "932000.CSI"}
CHUNK_SIZE = 32


def _pickle(path, value):
    temporary = path.with_suffix(f".{uuid4().hex}.pending")
    try:
        pd.to_pickle(value, temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _context(root, calendar, dates, end, reference):
    market = pd.DataFrame(benchmarks("2025-11-01", end))
    market = market.loc[market.ts_code.eq("000300.SH")].sort_values("trade_date")
    if set(calendar) - set(market.trade_date):
        raise ValueError("Benchmark is missing sessions in the evaluation period")
    if reference is None:
        breadth = market_breadth_inputs(WARMUP, end)
        source = "warehouse"
    else:
        spec = read_json(reference, strict=True)
        capture = reference.parent.parent.parent / spec["breadth_file"]
        if digest(capture) != spec["breadth_sha256"]:
            raise ValueError("Breadth differs from the frozen research input")
        breadth = pd.read_pickle(capture)
        source = str(reference.relative_to(root))
    if list(pd.to_datetime(breadth.trade_date).dt.date) != dates:
        raise ValueError("L1 calendar and requested input dates disagree")
    return dict(
        market=market, calendar=calendar, sentiment_calendar=dates, breadth=breadth
    ), source


def initialize(root, end, target, available, reference):
    folder = root / "output" / "quant" / f"v4_universe_{end}"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "manifest.json"
    with file_lock(folder / "manifest.lock") as acquired:
        if not acquired:
            raise BlockingIOError(
                "Another process is initializing this universe capture"
            )
        if manifest.exists():
            declaration = read_json(manifest, strict=True)
            if (
                digest(folder / declaration["context"]["file"])
                != declaration["context"]["sha256"]
            ):
                raise ValueError("Frozen index or L1 context changed")
            return folder, declaration
        dates, limits, daily = input_dates(WARMUP, end)
        calendar = [d for d in dates if d.isoformat() >= START]
        if not calendar or str(calendar[-1]) != end or set(calendar) - (daily & limits):
            raise ValueError("Requested dates lack daily or price-limit inputs")
        members = []
        for row in scan_universe(end, listed=True):
            if "observed_at" not in row:
                raise ValueError("Listed-universe snapshot is unavailable")
            if risk_name(row["name"]):
                continue
            code = row["ts_code"]
            members.append(
                dict(
                    ts_code=code,
                    name=row["name"],
                    board=board_of(code, row["board"]),
                    industry=row["industry"],
                    indices=list(row["indices"]),
                    five_index=bool(set(row["indices"]) & FIVE),
                    membership_date=str(row["membership_date"]),
                    observed_at=str(row["observed_at"]),
                )
            )
        members.sort(key=lambda m: m["ts_code"])
        codes = [m["ts_code"] for m in members]
        if not members or len(set(codes)) != len(codes):
            raise ValueError("Listed universe is empty or contains duplicate symbols")
        context, source = _context(root, calendar, dates, end, reference)
        _pickle(folder / "context.pkl", context)
        chunks = []
        for offset in range(0, len(codes), CHUNK_SIZE):
            key = f"{offset // CHUNK_SIZE:04d}"
            chunks.append(
                dict(
                    id=key,
                    codes=codes[offset : offset + CHUNK_SIZE],
                    file=f"chunks/{key}.pkl",
                )
            )
        declaration = dict(
            version=1,
            start=START,
            end=end,
            expected_close=str(target),
            availability=available,
            members=members,
            boards=dict(Counter(m["board"] for m in members)),
            five_index_count=sum(m["five_index"] for m in members),
            calendar=[str(d) for d in calendar],
            chunks=chunks,
            context=dict(
                file="context.pkl",
                sha256=digest(folder / "context.pkl"),
                breadth_source=source,
            ),
            source="akshare-sina",
            adjustment="none",
            selection="Fixed latest observed listed non-ST snapshot; membership and survival bias.",
        )
        write_json(manifest, declaration)
    return folder, declaration


def audit_frames(members, frames):
    fields = {}
    for period, expected in (("1D", 1), ("60F", 4), ("30F", 8)):
        frame = frames[period]
        codes = [m["ts_code"] for m in members]
        if (
            not set(frame.ts_code.unique()) <= set(codes)
            or frame.duplicated(["ts_code", "bar_end"]).any()
        ):
            raise ValueError(f"Unexpected or duplicate {period} quotes")
        days = pd.to_datetime(frame.bar_end).dt.normalize()
        counts = frame.groupby([frame.ts_code, days]).size()
        starts = days.groupby(frame.ts_code).min()
        ends = days.groupby(frame.ts_code).max()
        complete = counts.eq(expected)
        fields[period] = dict(
            rows=len(frame),
            complete_days=int(complete.sum()),
            partial_days=int((~complete).sum()),
            empty_codes=sorted(set(codes) - set(starts.index)),
        )
        if period == "1D":
            upper = pd.to_numeric(frame.up_limit, errors="coerce")
            lower = pd.to_numeric(frame.down_limit, errors="coerce")
            known_limits = (lower.gt(0) & upper.gt(lower)).fillna(False)
            fields[period]["missing_limits"] = int((~known_limits).sum())
            fields[period]["missing_factors"] = int(
                (~frame.adj_factor.gt(0).fillna(False)).sum()
            )
            traded_days = counts.index
        else:
            fields[period]["daily_sessions_without_complete_bars"] = len(
                traded_days.difference(complete[complete].index)
            )
            fields[period]["minute_only_sessions"] = len(
                counts.index.difference(traded_days)
            )
        fields[period]["last_date"] = None if ends.empty else str(ends.max().date())
    return fields


def capture_chunk(folder, chunk, members, end):
    path = folder / chunk["file"]
    receipt = path.with_suffix(".json")
    with file_lock(path.with_suffix(".lock")) as acquired:
        if not acquired:
            raise BlockingIOError(f"Chunk {chunk['id']} is already running")
        if receipt.exists():
            saved = read_json(receipt, strict=True)
            if saved["codes"] != chunk["codes"] or saved["sha256"] != digest(path):
                raise ValueError(f"Frozen chunk failed verification: {chunk['id']}")
            return saved
        frames = {}
        for period in ("1D", "60F", "30F"):
            for attempt in range(3):
                try:
                    frames[period] = quotes(chunk["codes"], START, end, period)
                    break
                except (OperationalError, InterfaceError):
                    if attempt == 2:
                        raise
                    logger.warning("Retrying V4 capture %s %s", chunk["id"], period)
                    time.sleep(attempt + 1)
        part = [members[code] for code in chunk["codes"]]
        audit = audit_frames(part, frames)
        _pickle(path, dict(members=part, frames=frames))
        saved = dict(
            id=chunk["id"], codes=chunk["codes"], sha256=digest(path), periods=audit
        )
        write_json(receipt, saved)
        logger.info("V4 full-universe capture %s: %s stocks", chunk["id"], len(part))
        return saved


def summarize_capture(folder, spec, results):
    if [r["id"] for r in results] != [c["id"] for c in spec["chunks"]]:
        raise ValueError("Incomplete or misordered capture receipts")
    totals = {}
    for period in ("1D", "60F", "30F"):
        slices = [r["periods"][period] for r in results]
        observed_end = max(
            (s["last_date"] for s in slices if s["last_date"]), default=None
        )
        if observed_end != spec["end"]:
            raise ValueError(f"{period} ends on {observed_end}, expected {spec['end']}")
        totals[period] = {
            key: sum(s[key] for s in slices)
            for key in slices[0]
            if key not in ("empty_codes", "last_date")
        }
        totals[period]["empty_codes"] = sorted(
            code for s in slices for code in s["empty_codes"]
        )
    return dict(
        manifest_sha256=digest(folder / "manifest.json"),
        rows={p: t["rows"] for p, t in totals.items()},
        periods=totals,
        stocks=len(spec["members"]),
        chunks={r["id"]: r["sha256"] for r in results},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--end", type=date.fromisoformat, help="Use a YYYY-MM-DD close date"
    )
    parser.add_argument("--workers", type=int, default=2, choices=range(1, 5))
    parser.add_argument(
        "--breadth-manifest", type=Path, help="Existing validated L1 declaration"
    )
    options = parser.parse_args()
    root = Path(get_config().root_dir)
    target = expected_date()
    available = workspace_availability()
    if not target or not available or any(v is None for v in available.values()):
        raise ValueError("Warehouse lacks a required date watermark")
    latest = min(target, *(pd.Timestamp(v).date() for v in available.values()))
    end = str(options.end or latest)
    if end < START or end > str(latest):
        raise ValueError("Requested end exceeds available warehouse inputs")
    folder, spec = initialize(
        root,
        end,
        target,
        available,
        options.breadth_manifest.resolve() if options.breadth_manifest else None,
    )
    members = {m["ts_code"]: m for m in spec["members"]}
    with ThreadPoolExecutor(max_workers=options.workers) as pool:
        results = list(
            pool.map(
                lambda chunk: capture_chunk(folder, chunk, members, end), spec["chunks"]
            )
        )
    write_json(folder / "complete.json", summarize_capture(folder, spec, results))
    print(folder)


if __name__ == "__main__":
    main()
