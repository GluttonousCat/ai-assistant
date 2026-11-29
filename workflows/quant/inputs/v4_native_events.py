"""Prepare independent native hourly events using frozen quotes and execution units."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pandas as pd

from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.v4_native_patterns import native_orders
from skills.trend import family_risk_limit
from skills.trend.volume_trend import _market_state
from workflows.quant.inputs.v4_features import _version
from workflows.quant.studies.provenance import digest, freeze, source_hashes


logger = get_logger(__name__)
SOURCES = (
    "skills/quant/v4_native_patterns.py",
    "skills/trend/__init__.py",
    "workflows/quant/inputs/v4_native_events.py",
    "skills/trend/volume_trend.py",
)


def bank_directory(folder, max_entry_risk_pct=4.0):
    features = _version(folder, max_entry_risk_pct)
    decl = dict(
        code_sha256=source_hashes(project_root(), SOURCES),
        raw=digest(folder / "complete.json"),
        execution_bars=digest(features / "complete.json"),
        calendar=digest(folder / "context.pkl"),
        members=digest(folder / "manifest.json"),
        max_entry_risk_pct=float(max_entry_risk_pct),
        entry_risk_by_family={family: family_risk_limit(max_entry_risk_pct, family)
                              for family in ("trend_pullback", "base_rebound")},
    )
    version = sha256(json.dumps(decl, sort_keys=True).encode()).hexdigest()[:16]
    bank = folder / "native_events" / version
    freeze(bank / "declaration.json", decl, source_root=project_root())
    return bank, features


def _shard(task):
    folder, bank, features, chunk, max_entry_risk_pct = task
    source = folder / chunk["file"]
    frozen = features / (chunk["id"] + ".pkl")
    capture = read_json(source.with_suffix(".json"), strict=True)
    data = read_json(frozen.with_suffix(".json"), strict=True)
    target = bank / (chunk["id"] + ".pkl")
    receipt = target.with_suffix(".json")
    binding = dict(raw=capture["sha256"], features=data["sha256"], codes=chunk["codes"])
    if target.is_file() and receipt.is_file():
        meta = read_json(receipt, strict=True)
        if meta["inputs"] == binding and digest(target) == meta["sha256"]:
            return meta
    if digest(source) != binding["raw"] or digest(frozen) != binding["features"]:
        raise ValueError(f"Native bank input checksum failed for {chunk['id']}")
    ctx = pd.read_pickle(folder / "context.pkl")
    days = pd.DatetimeIndex(ctx["calendar"])
    market = _market_state(pd.Series(days), ctx["market"])
    stocks = pd.read_pickle(frozen)["stocks"]
    frames = pd.read_pickle(source)["frames"]
    orders = native_orders(stocks, frames, days, market, max_entry_risk_pct=max_entry_risk_pct) if stocks else {}
    if sorted(set(orders) | set(data["excluded"])) != sorted(chunk["codes"]):
        raise ValueError("Incomplete stock accounting in native bank")
    counts = Counter(
        sig["evidence"]["native_pattern"] for group in orders.values() for sig in group
    )
    existing = {s.code: {sig["leg"] for sig in s.signals} for s in stocks}
    additional = sum(
        sig["leg"] not in existing[code]
        for code, group in orders.items()
        for sig in group
    )
    tmp = target.with_suffix("." + uuid4().hex + ".pending")
    try:
        pd.to_pickle(orders, tmp)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    meta = dict(
        sha256=digest(target),
        inputs=binding,
        counts=dict(counts),
        events_outside_prior_trigger=additional,
    )
    write_json(receipt, meta)
    return meta


def prepare_native(folder, workers=1, *, max_entry_risk_pct=4.0):
    if not 1 <= workers <= 4:
        raise ValueError("Use one to four workers")
    bank, features = bank_directory(folder, max_entry_risk_pct)
    specs = read_json(folder / "manifest.json", strict=True)["chunks"]
    with file_lock(bank / "prepare.lock") as acquired:
        if not acquired:
            raise RuntimeError("Native event preparation is already active")
        counts = Counter()
        receipts = {}
        new_events = 0
        tasks = [(folder, bank, features, chunk, max_entry_risk_pct) for chunk in specs]
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for n, (chunk, meta) in enumerate(
                zip(specs, pool.map(_shard, tasks), strict=True), 1
            ):
                if meta["inputs"]["codes"] != chunk["codes"]:
                    raise ValueError(
                        "Native result does not match the declared stock shard"
                    )
                counts.update(meta["counts"])
                new_events += meta["events_outside_prior_trigger"]
                receipts[chunk["id"]] = digest(bank / (chunk["id"] + ".json"))
                if n % 10 == 0 or n == len(specs):
                    logger.info(
                        "Native event bank: %s/%s shards, %s hourly events",
                        n,
                        len(specs),
                        sum(counts.values()),
                    )
        freeze(
            bank / "complete.json",
            dict(
                shards=receipts,
                counts=dict(counts),
                events_outside_prior_trigger=new_events,
            ),
        )
    return bank


def include_native(series, folder, *, max_entry_risk_pct=4.0):
    bank, _ = bank_directory(folder, max_entry_risk_pct)
    complete = read_json(bank / "complete.json", strict=True)
    if not complete:
        raise ValueError("Incomplete native event bank")
    stock_orders = {}
    for chunk in read_json(folder / "manifest.json", strict=True)["chunks"]:
        target = bank / (chunk["id"] + ".pkl")
        receipt = target.with_suffix(".json")
        if digest(receipt) != complete["shards"][chunk["id"]]:
            raise ValueError("Native receipt differs from its frozen digest")
        meta = read_json(receipt, strict=True)
        if digest(target) != meta["sha256"]:
            raise ValueError("Native event shard differs from its receipt")
        orders = pd.read_pickle(target)
        if set(orders) - set(chunk["codes"]) or set(orders) & set(stock_orders):
            raise ValueError("Unexpected stock in native bank")
        stock_orders.update(orders)
    return [
        replace(s, signals=[*s.signals, *stock_orders[s.code]]) for s in series
    ], digest(bank / "complete.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--max-entry-risk-pct", type=float, default=4.0)
    args = parser.parse_args()
    print(prepare_native(args.folder.resolve(), args.workers, max_entry_risk_pct=args.max_entry_risk_pct))
