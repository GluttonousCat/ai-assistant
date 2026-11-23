"""Append newly closed sessions to a frozen V4 panel without revising its history."""

import argparse
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from tools.market.backtest_data import (
    benchmarks,
    input_dates,
    market_breadth_inputs,
    quotes,
)
from workflows.quant.inputs.v4_universe import _pickle, audit_frames, summarize_capture
from workflows.quant.studies.provenance import digest

logger = get_logger(__name__)


def append_tail(previous, tail, codes, cutoff):
    frames = {}
    for period, earlier in previous["frames"].items():
        new = tail[period].loc[tail[period].ts_code.isin(codes)]
        if list(earlier.columns) != list(new.columns):
            raise ValueError(f"Extension schema changed for {period}")
        if (pd.to_datetime(new.bar_end).dt.date <= cutoff).any():
            raise ValueError("Forward tape contains previously frozen dates")
        if new.empty:
            frames[period] = earlier
        else:
            # An all-missing vendor limit column can arrive as object on a later session.
            limit_types = {
                name: earlier[name].dtype
                for name in ("up_limit", "down_limit")
                if name in new
                and pd.api.types.is_float_dtype(earlier[name])
                and new[name].dtype != earlier[name].dtype
                and new[name].isna().all()
            }
            if limit_types:
                new = new.astype(limit_types)
            frames[period] = pd.concat([earlier, new], ignore_index=True).sort_values(
                ["ts_code", "bar_end"], ignore_index=True
            )
    return {"members": previous["members"], "frames": frames}


def _freeze_tail(base, target, old, end):
    start = date.fromisoformat(old["end"]) + timedelta(days=1)
    dates, _, daily = input_dates(str(start), str(end))
    if not dates or dates[-1] != end or set(dates) - daily:
        raise ValueError("Forward period lacks daily observations")
    source = base / old["context"]["file"]
    if digest(source) != old["context"]["sha256"]:
        raise ValueError("Prior market context changed")
    context = pd.read_pickle(source)
    index = pd.DataFrame(benchmarks(str(start), str(end)))
    index = index.loc[index.ts_code.eq("000300.SH")].sort_values("trade_date")
    breadth = market_breadth_inputs(str(start), str(end))
    if (
        list(index.trade_date) != dates
        or list(pd.to_datetime(breadth.trade_date).dt.date) != dates
    ):
        raise ValueError("Forward index or breadth has incomplete sessions")
    codes = [m["ts_code"] for m in old["members"]]
    tail = {p: quotes(codes, str(start), str(end), p) for p in ("1D", "60F", "30F")}
    audit = audit_frames(old["members"], tail)
    if any(s["last_date"] != str(end) for s in audit.values()):
        raise ValueError("Forward tape stops before the requested end")
    _pickle(target / "tail.pkl", tail)
    _pickle(
        target / "context.pkl",
        dict(
            market=pd.concat([context["market"], index], ignore_index=True),
            breadth=pd.concat([context["breadth"], breadth], ignore_index=True),
            calendar=[*context["calendar"], *dates],
            sentiment_calendar=[*context["sentiment_calendar"], *dates],
        ),
    )
    spec = {
        **old,
        "end": str(end),
        "expected_close": str(end),
        "calendar": old["calendar"] + [str(d) for d in dates],
        "context": {
            "file": "context.pkl",
            "sha256": digest(target / "context.pkl"),
            "breadth_source": "frozen prior + warehouse tail",
        },
        "extension": {
            "base_manifest_sha256": digest(base / "manifest.json"),
            "base_end": old["end"],
            "tail_sha256": digest(target / "tail.pkl"),
            "periods": audit,
            "limits": "Historical warehouse plus separately verified full-market price-limit sidecar.",
        },
    }
    write_json(target / "manifest.json", spec)
    return spec, tail


def extend(base, end):
    old = read_json(base / "manifest.json", strict=True)
    if end <= date.fromisoformat(old["end"]):
        raise ValueError("Forward end must be later than the original cutoff")
    target = base.parent / f"v4_universe_{end}"
    target.mkdir(exist_ok=True)
    with file_lock(target / "extension.lock") as acquired:
        if not acquired:
            raise BlockingIOError("Another forward extension is active")
        if (target / "manifest.json").exists():
            spec = read_json(target / "manifest.json", strict=True)
            if (
                spec["extension"]["base_manifest_sha256"]
                != digest(base / "manifest.json")
                or spec["extension"]["tail_sha256"] != digest(target / "tail.pkl")
                or spec["context"]["sha256"] != digest(target / "context.pkl")
            ):
                raise ValueError("Forward snapshot or its original history changed")
            tail = pd.read_pickle(target / "tail.pkl")
        else:
            spec, tail = _freeze_tail(base, target, old, end)
        (target / "chunks").mkdir(exist_ok=True)
        receipts = []
        for c in old["chunks"]:
            source = base / c["file"]
            base_sha = read_json(source.with_suffix(".json"), strict=True)["sha256"]
            if digest(source) != base_sha:
                raise ValueError(f"Prior chunk changed: {c['id']}")
            dest = target / c["file"]
            mark = dest.with_suffix(".json")
            if mark.exists():
                receipt = read_json(mark, strict=True)
                if receipt["base_sha256"] != base_sha or receipt["sha256"] != digest(
                    dest
                ):
                    raise ValueError(f"Forward chunk changed: {c['id']}")
            else:
                payload = append_tail(
                    pd.read_pickle(source),
                    tail,
                    c["codes"],
                    date.fromisoformat(old["end"]),
                )
                stats = audit_frames(payload["members"], payload["frames"])
                _pickle(dest, payload)
                receipt = dict(
                    id=c["id"],
                    codes=c["codes"],
                    base_sha256=base_sha,
                    sha256=digest(dest),
                    periods=stats,
                )
                write_json(mark, receipt)
                logger.info("Extended V4 chunk %s", c["id"])
            receipts.append(receipt)
        write_json(target / "complete.json", summarize_capture(target, spec, receipts))
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    get_config()
    print(extend(args.base.resolve(), args.end))
