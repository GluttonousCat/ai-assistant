"""Summarize participation in dated closing universes for the post-close review."""

from collections import defaultdict
from math import isfinite
from statistics import median

from tools.market.trend_data import closing_review_days, closing_review_rows
from tools.market.universe import strategy_member


def sector_review(industry, members):
    rows = [r for r in members if r["move"] is not None and isfinite(r["move"])]
    count = len(rows)
    middle = median(r["move"] for r in rows) if count else None
    weighted = [r for r in rows if r["weight"] and r["weight"] > 0 and isfinite(r["weight"])]
    known = [r for r in rows if r["new_low"] is not None]
    result = dict(industry=industry, members=len(members), count=count, median=middle,
                  advances=sum(r["move"] > 0 for r in rows), lows=sum(r["new_low"] for r in known),
                  history=len(known), weights=len(weighted), weighted=None, leader=None,
                  ex_leader=None, state="样本不足")
    if len(weighted) != count or count < 5 or count < .9 * len(members):
        return result
    total = sum(r["weight"] for r in rows)
    change = sum(r["weight"] * r["move"] for r in rows)
    leader = max(rows, key=lambda r: r["weight"] * r["move"])
    without = (change - leader["weight"] * leader["move"]) / (total - leader["weight"])
    avg = change / total
    if avg >= 0 and middle < 0:
        state = "单股撑盘" if without < 0 else "权重与多数背离"
    elif avg > 0 and result["advances"] > count / 2:
        state = "多数共涨"
    elif avg < 0 and sum(r["move"] < 0 for r in rows) > count / 2:
        state = "多数共跌"
    else:
        state = "分化"
    result.update(weighted=avg, state=state)
    if leader["move"] > 0:
        result.update(leader=leader["name"], ex_leader=without)
    return result


def closing_review(day=None):
    days = closing_review_days()
    if not days or (day is not None and day not in days):
        raise LookupError("该日期暂无可复盘的收盘快照和股票池")
    day = day or days[0]
    groups = defaultdict(list)
    pool = [row for row in closing_review_rows(day) if strategy_member(row)]
    for row in pool:
        if row["industry"]:
            groups[row["industry"]].append(row)
    sectors = [sector_review(name, members) for name, members in groups.items()]
    order = ["单股撑盘", "权重与多数背离", "多数共涨", "多数共跌", "分化", "样本不足"]
    sectors.sort(key=lambda s: (order.index(s["state"]), -(s["weighted"] or 0), s["industry"]))
    return dict(day=day, dates=days, sectors=sectors, universe=len(pool),
                unclassified=sum(not row["industry"] for row in pool))
