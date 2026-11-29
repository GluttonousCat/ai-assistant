"""Prepare the frozen full-universe V4 signal bank in bounded, resumable shards."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import time
from uuid import uuid4

import numpy as np
import pandas as pd

from core.local_state import file_lock, write_json
from core.logger import get_logger
from core.paths import project_root
from skills.quant.prepare import MarketSeries, _normalized, swing_frame
from skills.quant.tranche_prepare import attach_confirmations
from skills.quant.v4_signal_features import (
    RANK_FIELDS,
    alternative_setups,
    rank_features,
)
from skills.trend import family_risk_limit
from skills.trend.mtf import features as mtf_features
from skills.trend.volume_trend import hourly_trend_signals
from workflows.quant.studies.provenance import digest, freeze, source_hashes
from workflows.quant.studies.volume_trend_30f import daily_orders

logger = get_logger(__name__)
SOURCES = (
    "skills/quant/v4_signal_features.py",
    "skills/quant/prepare.py",
    "skills/quant/tranche_prepare.py",
    "skills/trend/__init__.py",
    "skills/trend/swing.py",
    "skills/trend/mtf.py",
    "skills/trend/wyckoff.py",
    "skills/trend/volume_trend.py",
    "workflows/quant/studies/volume_trend_30f.py",
    "workflows/quant/studies/mainboard_60f.py",
    "workflows/quant/studies/tranches.py",
    "workflows/quant/inputs/v4_features.py",
)


def prepare_stock(member, raw, market, calendar, *, max_entry_risk_pct=4.0):
    daily, data, issue = _normalized(raw["1D"])
    if issue:
        return None, issue
    stock = MarketSeries(
        member["ts_code"],
        member["name"],
        pd.NaT,
        pd.DatetimeIndex(daily.bar_end),
        data,
        [],
    )
    hour, issue = swing_frame(raw["60F"], stock)
    if issue:
        return None, issue
    half, issue = swing_frame(raw["30F"], stock)
    if issue:
        return None, issue.replace("60F", "30F")
    evidence = hourly_trend_signals(hour, half, market, max_entry_risk_pct=max_entry_risk_pct)
    # The old V8 setup detector only supplied its trailing MA and ATR to V4.
    indicators = mtf_features(hour)
    closing = indicators[indicators.bar_end.dt.time == pd.Timestamp("15:00").time()]
    aligned = closing.set_index("bar_end").reindex(stock.times)
    stock.data["trail_a"] = aligned.ma21.to_numpy(dtype=float, copy=True)
    stock.data["trail_b"] = stock.data["trail_a"].copy()
    stock.data["atr"] = aligned.atr.to_numpy(dtype=float, copy=True)
    stock = attach_confirmations(raw["60F"], stock)
    original = daily_orders(evidence, stock, max_entry_risk_pct=max_entry_risk_pct)
    ranking = rank_features(evidence, stock, market, calendar)
    alternate = evidence.assign(setup=alternative_setups(ranking))
    extensions = daily_orders(alternate, stock, max_entry_risk_pct=max_entry_risk_pct)["hourly"].signals
    selected = {}
    for flag, signals in (
        ("native_30f", original["hourly_30f"].signals),
        ("baseline", original["hourly_30f_market"].signals),
        ("extension", extensions),
    ):
        for sig in signals:
            key = sig["leg"], sig["family"]
            if key not in selected:
                row = ranking.loc[pd.Timestamp(sig["leg"])]
                factors = {
                    k: float(row[k]) if np.isfinite(row[k]) else None
                    for k in RANK_FIELDS
                }
                selected[key] = {
                    **sig,
                    "evidence": dict(
                        sig["evidence"],
                        **factors,
                        half_pattern=row.half_pattern,
                        board=member.get("board"),
                        native_30f=False,
                        baseline=False,
                        staircase=False,
                        spring=False,
                    ),
                }
            label = flag
            if flag == "extension":
                label = "staircase" if sig["family"] == "trend_pullback" else "spring"
            selected[key]["evidence"][label] = True
    return replace(stock, signals=[selected[k] for k in sorted(selected)]), None


def _json(path):
    return json.loads(path.read_text(encoding="utf8"))


def _version(folder, max_entry_risk_pct=4.0):
    if not 0 < max_entry_risk_pct <= 10:
        raise ValueError("Expected an entry risk cap in (0, 10]")
    hashes = source_hashes(project_root(), SOURCES)
    decl = dict(
        code_sha256=hashes,
        manifest=digest(folder / "manifest.json"),
        context=digest(folder / "context.pkl"),
        max_entry_risk_pct=float(max_entry_risk_pct),
        entry_risk_by_family={family: family_risk_limit(max_entry_risk_pct, family)
                              for family in ("trend_pullback", "base_rebound")},
    )
    version = sha256(json.dumps(decl, sort_keys=True).encode()).hexdigest()[:12]
    path = folder / "features" / version
    freeze(path / "declaration.json", decl, source_root=project_root())
    return path


def _cache_valid(target, source_hash, codes):
    receipt = target.with_suffix(".json")
    if not (receipt.is_file() and target.is_file()):
        return False
    meta = _json(receipt)
    return (
        meta["input_sha256"] == source_hash
        and meta["codes"] == codes
        and meta["sha256"] == digest(target)
    )


def _build(task):
    folder, destination, chunk, max_entry_risk_pct = task
    source = folder / chunk["file"]
    source_hash = _json(source.with_suffix(".json"))["sha256"]
    target = destination / (chunk["id"] + ".pkl")
    if _cache_valid(target, source_hash, chunk["codes"]):
        return chunk["id"]
    if digest(source) != source_hash:
        raise ValueError(f"Raw shard checksum failed: {source.name}")
    inputs = pd.read_pickle(source)
    if [m["ts_code"] for m in inputs["members"]] != chunk["codes"]:
        raise ValueError(f"Stock order differs from the declared shard: {source.name}")
    ctx = pd.read_pickle(folder / "context.pkl")
    groups = {
        period: dict(tuple(f.groupby("ts_code", sort=False))) if not f.empty else {}
        for period, f in inputs["frames"].items()
    }
    stocks, excluded = [], {}
    for member in inputs["members"]:
        code = member["ts_code"]
        missing = [k for k in ("1D", "60F", "30F") if code not in groups[k]]
        if missing:
            excluded[code] = f"Missing {'/'.join(missing)}"
            continue
        raw = {p: by_code[code] for p, by_code in groups.items()}
        try:
            stock, issue = prepare_stock(member, raw, ctx["market"], ctx["calendar"],
                                         max_entry_risk_pct=max_entry_risk_pct)
        except ValueError as error:
            # Malformed bars remain visible in coverage and never enter matching.
            stock, issue = None, str(error)
        if issue:
            excluded[code] = issue
        else:
            stocks.append(stock)
    temp = target.with_suffix(f".{uuid4().hex}.pending")
    try:
        pd.to_pickle(dict(stocks=stocks, excluded=excluded), temp)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    write_json(
        target.with_suffix(".json"),
        dict(
            sha256=digest(target),
            input_sha256=source_hash,
            codes=chunk["codes"],
            usable=len(stocks),
            excluded=excluded,
            signals=sum(len(s.signals) for s in stocks),
        ),
    )
    return chunk["id"]


def prepare(folder, workers=2, follow=False, *, max_entry_risk_pct=4.0):
    folder = Path(folder)
    destination = _version(folder, max_entry_risk_pct)
    chunks = _json(folder / "manifest.json")["chunks"]
    if not 1 <= workers <= 8:
        raise ValueError("Use one to eight shard workers")
    with file_lock(destination / "prepare.lock") as acquired:
        if not acquired:
            raise RuntimeError("Another V4 preparation is active")
        with ProcessPoolExecutor(max_workers=workers) as pool:
            pending = {c["id"]: c for c in chunks}
            active = {}
            while pending or active:
                for future in list(active):
                    if future.done():
                        completed = future.result()
                        del active[future]
                        logger.info(
                            "Prepared V4 shard %s; %s/%s",
                            completed,
                            len(chunks) - len(pending) - len(active),
                            len(chunks),
                        )
                for key in list(pending):
                    if len(active) >= workers:
                        break
                    c = pending[key]
                    if (folder / c["file"]).with_suffix(".json").is_file():
                        active[pool.submit(_build, (folder, destination, c, max_entry_risk_pct))] = key
                        del pending[key]
                if pending and not active and not follow:
                    raise FileNotFoundError(
                        "Raw shards are pending; use --follow to consume them as they arrive"
                    )
                if pending or active:
                    time.sleep(0.5 if active else 3)
        receipts = {c["id"]: digest(destination / (c["id"] + ".json")) for c in chunks}
        freeze(destination / "complete.json", dict(shards=receipts))
    return destination


def load_features(root, *, require_complete=True, max_entry_risk_pct=4.0):
    folder = Path(root)
    destination = _version(folder, max_entry_risk_pct)
    chunks = _json(folder / "manifest.json")["chunks"]
    complete = destination / "complete.json"
    if require_complete and not complete.is_file():
        raise ValueError("Incomplete V4 feature preparation")
    declared = _json(complete)["shards"] if complete.is_file() else {}
    stocks, excluded = [], {}
    for chunk in chunks:
        target = destination / (chunk["id"] + ".pkl")
        receipt = (folder / chunk["file"]).with_suffix(".json")
        if declared and declared.get(chunk["id"]) != digest(
            target.with_suffix(".json")
        ):
            raise ValueError(
                f"Feature receipt differs from the frozen run: {chunk['id']}"
            )
        if not receipt.is_file() or not _cache_valid(
            target, _json(receipt)["sha256"], chunk["codes"]
        ):
            if require_complete:
                raise ValueError(f"Missing or damaged V4 feature shard: {chunk['id']}")
            continue
        batch = pd.read_pickle(target)
        members = [s.code for s in batch["stocks"]] + list(batch["excluded"])
        if sorted(members) != sorted(chunk["codes"]):
            raise ValueError(f"Incomplete V4 feature accounting: {chunk['id']}")
        stocks.extend(batch["stocks"])
        excluded.update(batch["excluded"])
    return stocks, excluded


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--max-entry-risk-pct", type=float, default=4.0)
    args = parser.parse_args()
    print(prepare(args.folder.resolve(), args.workers, args.follow, max_entry_risk_pct=args.max_entry_risk_pct))
