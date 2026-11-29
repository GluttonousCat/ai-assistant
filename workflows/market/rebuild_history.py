"""Stage causal end-of-day screens alongside the audited portfolio replay."""

import gzip
import json
from dataclasses import replace
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from core.config import get_config
from skills.trend import RESONANCE_MIN_SCORE, family_risk_limit
from storage.repositories.trend import replace_official_history
from tools.market.trend_data import tracking_calendar
from workflows.market.release_screen import snapshot_rows


RELEASE = "v1.5"
VERSION = "60f-resonance-" + RELEASE
EXECUTION = "proportional-runner-risk8-1"
MAX_ENTRY_RISK_PCT = 8.0


def frozen_config():
    return dict(selection_mode="resonance", risk_setups=True, release_label=RELEASE, universe_scope="sh_sz_non_st",
                allocation_revision=EXECUTION, max_entry_risk_pct=MAX_ENTRY_RISK_PCT, position_weight=.15,
                hourly_support=True, reservation_policy="proportional", strong_exit_weights=[.2, .3, .5])


def capture_day(stamp, stocks, eligible, industries, audit, setups, orders, policy, spec,
                *, folder, paused_days, policies):
    day = stamp.normalize()
    paused = day in paused_days
    policy = policies[day]
    if paused or audit["stress"]:
        policy = replace(policy, risk_multiplier=0.0, allow_add=False)
    members = [dict(m, name=spec["names_as_of"][m["ts_code"]], industry=industries.get(m["ts_code"]) or "未分类")
               for m in spec["members"]
               if m["ts_code"] in eligible]
    selected = [replace(stocks[c], signals=signals) for c, signals in setups.items() if signals]
    missing = {c: "原生行情不足" for c in eligible.difference(stocks)}
    cutoff, metadata, rows = snapshot_rows(stamp, members, selected, orders, policy,
                                         dict(audit, guard_paused=paused), missing, settings=frozen_config())
    metadata.update(frozen_through=spec["end"], universe_as_of=max(m["membership_date"] for m in members),
                    replay_note="按触发日行业与名称资格重筛，固定冻结股票池；历史复盘。")
    save_day(folder, cutoff, metadata, rows)


def save_day(folder, cutoff, metadata, rows):
    metadata = dict(metadata, reconstructed=True, stored_rows="observations",
                    config=dict(metadata["config"], reconstructed=True))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (cutoff[:10] + ".json.gz")
    pending = path.with_suffix(".pending")
    with gzip.open(pending, "wt", encoding="utf-8", compresslevel=1) as stream:
        json.dump({"as_of": cutoff, "metadata": metadata,
                   "data": [r for r in rows if r["setup_watch"]]}, stream, ensure_ascii=False,
                  allow_nan=False, default=lambda x: x.item() if hasattr(x, "item") else str(x))
    pending.replace(path)


def staged_screens(folder, dates):
    for day in dates:
        with gzip.open(folder / (day + ".json.gz"), "rt", encoding="utf-8") as stream:
            snapshot = json.load(stream)
        cutoff, meta, rows = snapshot["as_of"], snapshot["metadata"], snapshot["data"]
        if (cutoff != day + " 15:00:00" or meta.get("strategy_version") != VERSION or
                meta["config"]["release_label"] != RELEASE or meta["config"]["allocation_revision"] != EXECUTION or
                not meta["config"].get("reconstructed") or meta["opportunity_watch"] != len(rows) or
                meta["eligible"] != sum(bool(r["eligible"]) for r in rows) or
                len({r["ts_code"] for r in rows}) != len(rows) or not 0 < meta["universe"]):
            raise ValueError(f"Inconsistent snapshot for {day}")
        for row in rows:
            cap = family_risk_limit(MAX_ENTRY_RISK_PCT, row["pattern"])
            if (not row["setup_watch"] or row["score"] <= RESONANCE_MIN_SCORE or row["bar_end"] != cutoff
                    or not 0 < row["risk_pct"] <= cap + 1e-8):
                raise ValueError(f"Invalid candidate on {day}: {row['ts_code']}")
        yield str(uuid5(NAMESPACE_URL, f"trend-replay/{VERSION}/{day}")), cutoff, meta, rows


def install(folder, first, last):
    dates = tracking_calendar(first, last)
    if not dates or dates[0] != first or dates[-1] != last:
        raise ValueError("Expected trading sessions at both ends of the rebuild")
    previous = ["v1.0", "v1.1", "v1.2", "v1.3", "v1.4"]
    codes = ["60f-v4-dual-volume-regime-1", "60f-dual-volume-v1.0",
             *["60f-resonance-" + v for v in previous[1:]]]
    return replace_official_history(staged_screens(folder, dates), version=VERSION, release=RELEASE,
                                    execution=EXECUTION, old_screens=codes, old_releases=previous)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--first", required=True)
    parser.add_argument("--last", required=True)
    args = parser.parse_args()
    get_config()
    print(json.dumps(install(args.folder, args.first, args.last)))
