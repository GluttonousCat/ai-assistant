"""Publish the official hourly screen from completed local data."""
import argparse
from datetime import date
import json

from core.config import get_config
from tools.market.refresh_clock import expected_date
from tools.market.refresh_state import read_state, refresh_lock, write_state
from workflows.market.refresh import publish_snapshot


def main():
    parser = argparse.ArgumentParser(description="发布正式60F筛选名单")
    parser.add_argument("--as-of", type=date.fromisoformat)
    args = parser.parse_args()
    get_config()
    latest = expected_date()
    target = args.as_of or latest
    if not latest or target > latest:
        raise ValueError("需要完整的盘后行情")
    with refresh_lock() as acquired:
        if not acquired:
            raise RuntimeError("行情更新进行中")
        state = read_state()
        snapshot = publish_snapshot(target, {})
        if state.get("status") == "complete" and state.get("target") == target.isoformat():
            write_state({**state, "snapshot": snapshot})
        print(json.dumps(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
