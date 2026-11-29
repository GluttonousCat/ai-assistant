"""Align frozen V4 portfolio decisions and real price limits to exchange sessions."""

from dataclasses import dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import pickle

import numpy as np
import pandas as pd

from core.local_state import write_json
from skills.quant.adaptive_policy import SessionPolicy, session_policies
from skills.quant.sentiment_cycle import sentiment_cycle
from workflows.quant.inputs.v4_limits import load_limits
from workflows.quant.studies.sentiment_volume_30f import align_sentiment


@dataclass(frozen=True)
class V4Context:
    clock: pd.DatetimeIndex
    policies: dict[pd.Timestamp, SessionPolicy]
    prior_entries: frozenset[pd.Timestamp]


def build_v4_context(payload, *, sentiment_context=False):
    calendar = pd.DatetimeIndex(payload["sentiment_calendar"])
    days = pd.DatetimeIndex(payload["calendar"])
    if days.empty or not days.equals(
        calendar[(calendar >= days.min()) & (calendar <= days.max())]
    ):
        raise ValueError("Portfolio dates differ from sentiment sessions")
    scored = sentiment_cycle(payload["breadth"])
    prior = align_sentiment(scored, calendar, "prior")
    final = align_sentiment(scored, calendar, "after-close")
    policies = session_policies(payload["market"], final, calendar, "v4", "after-close",
                                sentiment_context=sentiment_context)
    allowed = prior.sentiment_score.gt(7) & prior.risk_off.eq(False)
    return V4Context(
        days + pd.Timedelta(hours=15),
        {d: policies[d] for d in days},
        frozenset(prior.index[allowed.fillna(False)].intersection(days)),
    )


def load_v4_context(folder, *, sentiment_context=False):
    folder = Path(folder)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    meta = manifest["context"]
    if meta["file"] != "context.pkl":
        raise ValueError("Invalid V4 context filename")
    content = (folder / meta["file"]).read_bytes()
    if sha256(content).hexdigest() != meta["sha256"]:
        raise ValueError("V4 market context changed after capture")
    ctx = build_v4_context(pickle.loads(content), sentiment_context=sentiment_context)
    if not ctx.clock.normalize().equals(pd.DatetimeIndex(manifest["calendar"])):
        raise ValueError("Frozen V4 portfolio sessions disagree")
    return ctx


def stock_limits(stock, official):
    index = stock.times.normalize()
    limits = official.reindex(index)
    new = limits[["up_limit", "down_limit"]].to_numpy(dtype=float)
    old = np.column_stack((stock.data["up_limit"], stock.data["down_limit"]))
    known = np.isfinite(new).all(axis=1) & (new[:, 0] > new[:, 1]) & (new[:, 1] > 0)
    existing = np.isfinite(old).all(axis=1) & (old[:, 0] > old[:, 1]) & (old[:, 1] > 0)
    if np.any(known & existing & (np.abs(new - old) > 0.00001).any(axis=1)):
        raise ValueError(f"Vendor and warehouse price limits disagree: {stock.code}")
    both = np.where(known[:, None], new, old)
    return (
        replace(
            stock, data={**stock.data, "up_limit": both[:, 0], "down_limit": both[:, 1]}
        ),
        dict(
            rows=len(index),
            added=int((known & ~existing).sum()),
            missing=int((~known & ~existing).sum()),
        ),
    )


def apply_execution_limits(series, folder):
    folder = Path(folder)
    panel = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    receipts = json.loads((folder / "limits/manifest.json").read_text(encoding="utf-8"))
    if set(receipts["files"]) != {f"{day}.csv.gz" for day in panel["calendar"]}:
        raise ValueError(
            "The all-market limit snapshot does not cover the portfolio sessions"
        )
    limits = load_limits(folder)
    available_codes = set(limits.index.get_level_values("ts_code").unique())
    empty = pd.DataFrame(columns=["up_limit", "down_limit"])
    result, audit = [], {}
    for stock in series:
        actual = limits.loc[stock.code] if stock.code in available_codes else empty
        updated, audit[stock.code] = stock_limits(stock, actual)
        result.append(updated)
    key = sha256("\n".join(sorted(audit)).encode()).hexdigest()[:12]
    write_json(folder / "limits" / f"coverage_{key}.json", audit)
    return result
