"""Local, date-keyed closing snapshots shared by the collector and HTTP API."""

from datetime import date

from core.local_state import read_json, write_json
from core.paths import project_root
from tools.market.refresh_clock import expected_date, overlap_start

HISTORY_SESSIONS = 10
PUBLISH_HOUR = 17


def snapshot_root():
    return project_root() / "output" / "market" / "limit_board"


def load_snapshot(day):
    return read_json(snapshot_root() / f"{day.isoformat()}.json", strict=True)


def save_snapshot(day, payload):
    write_json(snapshot_root() / f"{day.isoformat()}.json", payload)


def load_concepts(day):
    return read_json(snapshot_root() / "concepts" / f"{day.isoformat()}.json")


def save_concepts(day, payload):
    write_json(snapshot_root() / "concepts" / f"{day.isoformat()}.json", payload)


def _session_dates():
    days = []
    for path in snapshot_root().glob("????-??-??.json"):
        try:
            days.append(date.fromisoformat(path.stem))
        except ValueError:
            continue
    return sorted(days, reverse=True)


def _recap(snapshot):
    pools = snapshot["pools"]
    highest = max((row["streak"] for row in pools["up"]), default=0)
    return {
        "trade_date": snapshot["trade_date"], "highest": highest,
        "counts": {kind: len(rows) for kind, rows in pools.items()},
        "leaders": [row["name"] for row in pools["up"] if row["streak"] == highest],
        "turnover": snapshot["market"]["turnover"],
    }


def limit_dashboard(day=None):
    days = _session_dates()
    target = expected_date(hour=PUBLISH_HOUR, minute=0)
    result = {"dates": [d.isoformat() for d in days], "expected_date": target, "snapshot": None}
    if day is None and not days:
        return result
    selected = day or days[0]
    snapshot = load_snapshot(selected)
    if not snapshot:
        raise LookupError("所选交易日尚未发布涨停快照")
    previous = overlap_start(selected, 2)
    recaps = {d: _recap(snapshot if d == selected else load_snapshot(d)) for d in days[:HISTORY_SESSIONS]}
    prior = recaps.get(previous)
    if prior is None and previous in days:
        prior = _recap(load_snapshot(previous))
    result.update(snapshot=snapshot, history=list(recaps.values()), previous=prior,
                  concepts=load_concepts(selected) or None)
    return result
