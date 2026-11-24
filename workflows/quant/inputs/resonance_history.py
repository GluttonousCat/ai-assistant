"""Freeze dated name changes, sector membership and board closes for a replay."""
import argparse
from pathlib import Path

import pandas as pd
import tushare as ts

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from skills.trend.resonance import BENCHMARKS
from tools.market.sina_transport import fetch_sina_history
from workflows.quant.studies.provenance import digest


def pages(api, **params):
    frames = []
    limit = 1000
    while True:
        frame = api(limit=limit, offset=len(frames) * limit, **params)
        if frame is None:
            raise ValueError("Missing reference data page")
        if len(frame):
            if frames and frame.equals(frames[-1]):
                raise ValueError("Reference data pagination repeated")
            frames.append(frame)
        if len(frame) < limit:
            break
    if not frames:
        raise ValueError("Empty reference dataset")
    return pd.concat(frames, ignore_index=True).drop_duplicates()


def _capture(folder, start, end):
    folder.mkdir(parents=True, exist_ok=True)
    api = ts.pro_api(get_config().tushare_token, timeout=30)
    names = pages(api.namechange)
    sectors = pd.concat([pages(api.index_member_all, is_new=flag) for flag in ("Y", "N")])
    for label, frame, first, last in (
        ("names", names, "start_date", "end_date"), ("sectors", sectors, "in_date", "out_date")
    ):
        frame = frame[frame.ts_code.str.endswith((".SH", ".SZ"))]
        first_day = pd.to_datetime(frame[first], errors="raise")
        last_day = pd.to_datetime(frame[last], errors="raise")
        keep = first_day.le(end) & (last_day.isna() | last_day.ge(start))
        frame.loc[keep].to_csv(folder / f"{label}.csv.gz", index=False)
    frames = [fetch_sina_history(c, start, end, 60) for c in BENCHMARKS if not c.endswith(".BJ")]
    pd.concat(frames).to_pickle(folder / "indices.pkl")
    write_json(folder / "inputs.json", dict(start=start, end=end, files={
        name: digest(folder / name) for name in ("names.csv.gz", "sectors.csv.gz", "indices.pkl")
    }))


def capture(folder, start, end):
    with file_lock(folder / "capture.lock") as acquired:
        if not acquired:
            raise RuntimeError("Reference capture is already running")
        receipt = read_json(folder / "inputs.json", strict=True)
        if receipt:
            if (receipt["start"] != start or receipt["end"] != end
                    or any(digest(folder / name) != value for name, value in receipt["files"].items())):
                raise ValueError("Frozen reference inputs differ from the requested capture")
            return
        _capture(folder, start, end)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    args = parser.parse_args()
    capture(args.folder, args.start, args.end)
