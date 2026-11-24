"""Align completed half-hours and native hourly support to each stock session."""
from dataclasses import replace

import numpy as np
import pandas as pd

from core.local_state import read_json
from skills.quant.swing_exit import BAR_END_MINUTES
from workflows.quant.studies.provenance import digest


def blocks(stock, halves, hours):
    days = stock.times.normalize()
    ends = pd.DatetimeIndex((days.values[:, None] + np.asarray(BAR_END_MINUTES, dtype="timedelta64[m]")).ravel())
    raw = halves.set_index("bar_end").reindex(ends)
    bars = {k: raw[k].to_numpy(dtype=float).reshape(-1, 8) for k in ("open", "high", "low", "close", "volume")}
    hourly = hours.set_index("bar_end").reindex(ends[1::2])
    low = hourly.low.to_numpy(float) * hourly.adj_factor.to_numpy(float)
    close = hourly.close.to_numpy(float) * hourly.adj_factor.to_numpy(float)
    failed = (close < np.r_[np.nan, low[:-1]]).reshape(-1, 4)
    v = pd.DataFrame(bars["volume"])
    usual = v.shift().rolling(5, min_periods=3).median().to_numpy()
    weak = (bars["close"] - bars["low"]) <= .4 * (bars["high"] - bars["low"])
    stalls = weak & (bars["high"] > bars["low"]) & (bars["volume"] >= 1.5 * usual)
    stalls[:, 1::2] |= failed
    bars["stall"] = stalls
    return {"swing_" + k: a for k, a in bars.items()}


def attach_bars(panel, stocks):
    by_code = {s.code: s for s in stocks}
    result = {}
    for shard in read_json(panel / "manifest.json", strict=True)["chunks"]:
        codes = by_code.keys() & set(shard["codes"])
        if not codes:
            continue
        path = panel / shard["file"]
        if digest(path) != read_json(path.with_suffix(".json"), strict=True)["sha256"]:
            raise ValueError(f"Changed bar shard: {path.name}")
        raw = pd.read_pickle(path)["frames"]
        frames = {k: dict(tuple(raw[k].loc[raw[k].ts_code.isin(codes)].groupby("ts_code")))
                  for k in ("30F", "60F")}
        for code in codes:
            s = by_code[code]
            result[code] = replace(s, data={**s.data, **blocks(s, frames["30F"][code], frames["60F"][code])})
    return [result[s.code] for s in stocks]
