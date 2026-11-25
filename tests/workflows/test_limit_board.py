from datetime import date, datetime

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.market_api import market_router
from tools.market import limit_concepts, limit_pools, limit_snapshots
from workflows.market import sync_limit_board


def test_fetch_distinguishes_empty_pool_from_incomplete_payload(monkeypatch):
    row = {"c": "002579", "m": 0, "n": "中京电子", "p": 16200, "zdp": 9.98,
           "lbc": 4, "fbt": 92500, "lbt": 92501, "fund": 197213389, "zbc": 0,
           "zttj": {"days": 4, "ct": 4}}
    count = 0

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, *, params, timeout):
            assert params["date"] == "20261124" and timeout == (5, 10)
            self.up = url.endswith("getTopicZTPool")
            return self

        def raise_for_status(self):
            pass

        def json(self):
            return {"rc": 0, "data": {"qdate": 20261125,
                                     "tc": 1 if self.up else count, "pool": [row] if self.up else []}}

    monkeypatch.setattr(limit_pools.requests, "Session", Session)
    pools = limit_pools.fetch_pools(date(2026, 11, 24))
    leader = pools["up"][0]
    assert (leader["price"], leader["first_seal"], leader["open_count"], leader["streak"]) == (16.2, "09:25:00", 0, 4)
    assert not pools["broken"] and not pools["down"]
    count = 1
    with pytest.raises(ValueError, match="Incomplete broken pool"):
        limit_pools.fetch_pools(date(2026, 11, 24))


def test_market_summary_units_and_session_match():
    day = date(2026, 11, 24)
    quotes = pd.DataFrame({"trade_date": ["20261124"] * 3, "ts_code": ["A", "B", "C"],
                           "pct_chg": [0.1, -0.1, 0.0], "vol": [2, 4, 0], "amount": [13.1, 22.0, 0]})

    class Provider:
        def daily(self, **params):
            return quotes

    assert limit_pools.fetch_market_summary(Provider(), day) == {"turnover": 35100, "advancing": 1, "declining": 1, "flat": 0}
    with pytest.raises(ValueError, match="Incomplete market daily"):
        limit_pools.fetch_market_summary(Provider(), date(2026, 11, 25))


def test_failed_session_does_not_replace_published_history(tmp_path, monkeypatch):
    target = date(2026, 11, 24)
    prior = date(2026, 11, 23)
    monkeypatch.setattr(limit_snapshots, "snapshot_root", lambda: tmp_path)
    monkeypatch.setattr(sync_limit_board, "snapshot_root", lambda: tmp_path)
    monkeypatch.setattr(limit_snapshots, "expected_date", lambda **kwargs: target)
    monkeypatch.setattr(sync_limit_board, "expected_date", lambda **kwargs: target)
    monkeypatch.setattr(sync_limit_board.tushare, "pro_api", lambda *args, **kwargs: object())
    monkeypatch.setattr(sync_limit_board, "fetch_market_summary", lambda *args: {"turnover": 1})

    def fetch(day):
        if day == target:
            raise ValueError("incomplete")
        return {"up": [{"name": "示例", "streak": 2}], "broken": [], "down": []}

    monkeypatch.setattr(sync_limit_board, "fetch_pools", fetch)
    result = sync_limit_board.publish_recent.__wrapped__(target, 2)
    assert result["failed"] == [target.isoformat()]
    assert result["published"] == [prior.isoformat()]
    app = FastAPI()
    app.include_router(market_router)
    client = TestClient(app)
    data = client.get("/api/v1/market/limit-board").json()
    assert data["expected_date"] == target.isoformat()
    assert data["snapshot"]["trade_date"] == prior.isoformat()
    assert data["history"][0]["leaders"] == ["示例"]
    assert client.get(f"/api/v1/market/limit-board?trade_date={target}").status_code == 404


def test_concepts_require_catalog_membership_and_correct_symbol():
    payload = {"ssbk": [{"SECUCODE": "002579.SZ", "BOARD_NAME": name}
                        for name in ("元件", "广东板块", "PCB", "人形机器人", "PCB")]}
    assert limit_concepts.profile_concepts(payload, "002579.SZ", {"PCB", "人形机器人"}) == ["PCB", "人形机器人"]
    with pytest.raises(ValueError, match="mismatched"):
        limit_concepts.profile_concepts(payload, "603690.SH", {"PCB"})
    assert limit_concepts.is_theme("近期摘帽")
    assert not any(limit_concepts.is_theme(name) for name in ("最近多板", "专精特新", "融资融券"))


def test_concept_backfill_reuses_sample_and_preserves_closing_snapshot(tmp_path, monkeypatch):
    target = date(2026, 11, 24)
    previous = date(2026, 11, 23)
    monkeypatch.setattr(limit_snapshots, "snapshot_root", lambda: tmp_path)
    monkeypatch.setattr(sync_limit_board, "snapshot_root", lambda: tmp_path)
    monkeypatch.setattr(limit_snapshots, "expected_date", lambda **kwargs: target)
    monkeypatch.setattr(sync_limit_board, "market_now", lambda: datetime(2026, 11, 25, 10))
    for day, codes in [(target, ["002579.SZ", "603690.SH"]), (previous, ["002579.SZ"])]:
        rows = [{"ts_code": code, "name": code, "streak": 1} for code in codes]
        limit_snapshots.save_snapshot(day, {"trade_date": day.isoformat(), "market": {"turnover": 10},
                                           "pools": {"up": rows, "broken": [], "down": []}})
    original = (tmp_path / f"{target}.json").read_text(encoding="utf-8")
    calls = []

    def memberships(codes):
        calls.append(codes)
        return {"002579.SZ": ["PCB"]} if len(calls) == 1 else {"603690.SH": []}

    monkeypatch.setattr(sync_limit_board, "fetch_memberships", memberships)
    publish = sync_limit_board.publish_concepts.__wrapped__
    assert publish(target, 2) == {"status": "partial", "unresolved": 1}
    assert publish(target, 2) == {"status": "complete", "unresolved": 0}
    assert calls == [{"002579.SZ", "603690.SH"}, {"603690.SH"}]
    assert (tmp_path / f"{target}.json").read_text(encoding="utf-8") == original
    assert limit_snapshots.limit_dashboard()["concepts"] == {
        "observed_on": "2026-11-25", "by_stock": {"002579.SZ": ["PCB"], "603690.SH": []},
    }
