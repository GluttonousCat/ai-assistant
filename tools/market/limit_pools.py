"""Fetch and normalize closing stock pools and market breadth."""

import math
import re
from datetime import time

import requests

from tools.market.universe import board_of

_ENDPOINTS = {"up": "getTopicZTPool", "broken": "getTopicZBPool", "down": "getTopicDTPool"}
_BASE_URL = "https://push2ex.eastmoney.com"
_PAGE_SIZE = 5000


def _number(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _clock(value):
    if not isinstance(value, int) or not 0 < value <= 235959:
        return None
    try:
        return time(value // 10000, value // 100 % 100, value % 100).isoformat()
    except ValueError:
        return None


def _stock(row, kind):
    code = row["c"]
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("Invalid stock code in limit pool")
    exchange = "BJ" if code.startswith(("4", "8", "92")) else {0: "SZ", 1: "SH"}[row["m"]]
    ts_code = f"{code}.{exchange}"
    streak = row.get("days" if kind == "down" else "lbc")
    stat = row.get("zttj") or {}
    days, hits = stat.get("days"), stat.get("ct")
    price = _number(row["p"])
    pct = _number(row["zdp"])
    if not row["n"] or price is None or price <= 0 or pct is None:
        raise ValueError("Missing stock quote in limit pool")
    if kind == "up" and (not isinstance(streak, int) or streak < 1):
        raise ValueError("Missing consecutive-board count in limit-up pool")
    return {
        "ts_code": ts_code, "name": row["n"], "board": board_of(ts_code),
        "industry": row.get("hybk") or "未分类", "price": price / 1000, "change_pct": pct,
        "amount": _number(row.get("amount")), "float_mv": _number(row.get("ltsz")),
        "turnover_pct": _number(row.get("hs")), "seal_amount": _number(row.get("fund")),
        "first_seal": _clock(row.get("fbt")), "last_seal": _clock(row.get("lbt")),
        "open_count": _number(row.get("oc" if kind == "down" else "zbc")),
        "streak": streak, "recent_days": days if days else None, "recent_hits": hits if days else None,
    }


def fetch_pools(day):
    date_key = day.strftime("%Y%m%d")
    result = {}
    with requests.Session() as session:
        for kind, endpoint in _ENDPOINTS.items():
            response = session.get(f"{_BASE_URL}/{endpoint}", params={
                "ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt",
                "Pageindex": 0, "pagesize": _PAGE_SIZE, "date": date_key,
                "sort": "fund:asc" if kind == "down" else "fbt:asc",
            }, timeout=(5, 10))
            response.raise_for_status()
            payload = response.json()
            data = payload.get("data") or {}
            pool, count = data.get("pool"), data.get("tc")
            # qdate is the provider's latest date, even for historical requests.
            if (payload.get("rc") != 0 or str(data.get("qdate", "")) < date_key
                    or not isinstance(pool, list) or len(pool) != count or len(pool) >= _PAGE_SIZE):
                raise ValueError(f"Incomplete {kind} pool for {day}")
            rows = [_stock(row, kind) for row in pool]
            if len({row["ts_code"] for row in rows}) != len(rows):
                raise ValueError(f"Duplicate stocks in {kind} pool for {day}")
            result[kind] = rows
    up = {row["ts_code"] for row in result["up"]}
    if any(row["ts_code"] in up for kind in ("broken", "down") for row in result[kind]):
        raise ValueError(f"Inconsistent closing stock pools for {day}")
    return result


def fetch_market_summary(pro, day):
    date_key = day.strftime("%Y%m%d")
    frame = pro.daily(trade_date=date_key, fields="ts_code,trade_date,pct_chg,vol,amount")
    if (frame.empty or len(frame) >= 6000 or not frame["trade_date"].eq(date_key).all()
            or frame["ts_code"].duplicated().any()):
        raise ValueError(f"Incomplete market daily data for {day}")
    frame = frame[frame["vol"].gt(0)]
    if frame.empty or not (frame["pct_chg"].abs().lt(math.inf) & frame["amount"].between(0, math.inf, inclusive="left")).all():
        raise ValueError(f"Invalid market daily data for {day}")
    return {
        "turnover": round(float(frame["amount"].sum()) * 1000),
        "advancing": int(frame["pct_chg"].gt(0).sum()),
        "declining": int(frame["pct_chg"].lt(0).sum()),
        "flat": int(frame["pct_chg"].eq(0).sum()),
    }
