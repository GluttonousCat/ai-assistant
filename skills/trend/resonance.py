"""Absolute scores on completed hourly setups and their contemporaneous market context."""
from collections import defaultdict
from math import isfinite
from statistics import median

from skills.trend import RESONANCE_MIN_SCORE

RELEASE = "v1.6"
VERSION = "60f-resonance-" + RELEASE
EXECUTION = "support-priority-20-1"
MAX_ENTRY_RISK_PCT = 8.0
MODE = "resonance"
BENCHMARKS = {
    "000001.SH": "上证指数", "399001.SZ": "深证成指", "399006.SZ": "创业板指",
    "000688.SH": "科创50", "899050.BJ": "北证50",
}


def benchmark_for(code):
    if code.endswith(".BJ"):
        return "899050.BJ"
    if code.startswith(("688", "689")):
        return "000688.SH"
    if code.startswith(("300", "301")):
        return "399006.SZ"
    return "000001.SH" if code.endswith(".SH") else "399001.SZ"


def breadth(values):
    if not values:
        return {}
    return {"advance": sum(v > 0 for v in values) / len(values), "median_pct": median(values)}


def sector_context(members, returns, industries, index_returns, *, hourly_rotation=False):
    groups = defaultdict(list)
    boards = defaultdict(list)
    for m in members:
        code = m["ts_code"]
        boards[benchmark_for(code)].append(code)
        sector = industries.get(code)
        if sector and sector not in ("未分类", "未知"):
            groups[sector].append(code)
    valid = {}
    for member in members:
        code = member["ts_code"]
        values = returns.get(code)
        if values is not None and all(isfinite(x) for x in values):
            valid[code] = values
    daily = breadth([v[0] for v in valid.values()])
    hourly = breadth([v[1] for v in valid.values()])
    if not members or len(valid) < .90 * len(members):
        raise ValueError("当日、前收与前一根60F共同覆盖不足90%")
    sector_rows = []
    for codes in groups.values():
        rows = [valid[c] for c in codes if c in valid]
        if len(rows) >= max(4, .8 * len(codes)):
            sector_rows.append((median(row[0] for row in rows), median(row[1] for row in rows)))
    participation = None
    if len(sector_rows) >= 5 and len(sector_rows) >= .8 * len(groups):
        participation = dict(count=len(sector_rows), day=breadth([v[0] for v in sector_rows])["advance"],
                             hour=breadth([v[1] for v in sector_rows])["advance"])
    reason = None
    if daily["advance"] <= .30 and daily["median_pct"] <= -1:
        reason = "日内个股普跌"
    elif hourly["advance"] <= .25 and hourly["median_pct"] <= -.6:
        reason = "最近60F个股普跌"
    elif (participation and max(daily["advance"], hourly["advance"]) <= .40
          and max(daily["median_pct"], hourly["median_pct"]) < 0
          and max(participation["day"], participation["hour"]) <= 1 / 3):
        reason = "日内与最近60F个股、行业同步走弱"
    stress = reason is not None
    board_stats = {}
    for key, codes in boards.items():
        rows = [valid[c] for c in codes if c in valid]
        if rows and len(rows) >= .8 * len(codes):
            board_day = breadth([v[0] for v in rows])
            idx = index_returns.get(key)
            divergence = (idx is not None and isfinite(idx) and idx >= -.30
                          and board_day["advance"] <= .40 and board_day["median_pct"] < 0)
            board_stats[key] = dict(day=board_day, hour=breadth([v[1] for v in rows]),
                                    index_pct=idx, divergence=divergence)
    audit = dict(day=daily, hour=hourly, stress=stress, boards=board_stats,
                 stress_reason=reason, sectors=participation, observed_returns=len(valid), universe=len(members))
    context = {}
    if stress:
        return context, audit
    for sector, codes in groups.items():
        observed = [c for c in codes if c in valid]
        peers = len(observed) - 1
        if peers < 3 or peers < .8 * (len(codes) - 1):
            continue
        advances = sum(valid[c][0] > 0 for c in observed)
        hour_advances = sum(valid[c][1] > 0 for c in observed) if hourly_rotation else 0
        for c in observed:
            benchmark = benchmark_for(c)
            idx = index_returns.get(benchmark)
            board = board_stats.get(benchmark)
            if idx is None or not isfinite(idx) or not board:
                continue
            advancing = (advances - int(valid[c][0] > 0)) / peers
            # A falling index needs stronger confirmation from individual stocks.
            strong_recovery = (advancing >= .65 and board["day"]["advance"] >= .70
                               and board["hour"]["advance"] >= .60 and board["hour"]["median_pct"] > 0)
            rotation = False
            if advancing <= .5 and hourly_rotation:
                hour_peers = (hour_advances - int(valid[c][1] > 0)) / peers
                rotation = hour_peers > .5 and board["hour"]["advance"] > .5 and board["hour"]["median_pct"] > 0
                if rotation:
                    daily_peers, advancing = advancing, hour_peers
            if (advancing <= .5 or board["day"]["advance"] <= .5 or board["day"]["median_pct"] <= 0
                    or (board["hour"]["advance"] <= .30 and board["hour"]["median_pct"] <= -.4)
                    or (idx < -.3 and board["day"]["advance"] < .65)
                    or (idx <= -1 and not strong_recovery)):
                continue
            context[c] = dict(sector=sector, peers=peers, breadth=advancing, benchmark=benchmark,
                              board_advance=board["day"]["advance"], index_change_pct=idx)
            if rotation:
                context[c].update(breadth_period="60F", daily_peer_breadth=daily_peers)
    return context, audit


def entry_risk_limit(config):
    return config.get("max_entry_risk_pct", 8.0 if config.get("release_label") in {"v1.5", "v1.6"} else 4.0)


def score_setup(evidence, context, *, minimum=RESONANCE_MIN_SCORE, maximum_risk_pct=4.0):
    if not context:
        return None
    risk, location, effort = (evidence.get(k) for k in ("closing_risk_pct", "close_location", "effort_60f"))
    if not all(x is not None and isfinite(x) for x in (risk, location, effort)):
        return None
    tolerance = 1e-12 if maximum_risk_pct > 4 else 0.0
    if not 0 < risk <= maximum_risk_pct + tolerance or not 0 <= location <= 1 or effort <= 0:
        return None
    # Widen admission without awarding extra points to an existing setup.
    score = round(60 + 10 * max(0, 1 - risk / 4) + 10 * location
                  + 10 * min(1, max(0, effort - .5)) + 5 * context["breadth"]
                  + 3 * context["board_advance"] + 2 * min(1, max(0, context["index_change_pct"] / 2)), 2)
    return score if score > minimum else None


def describe(ctx):
    period = "最近60F" if ctx.get("breadth_period") == "60F" else "日内"
    return (f"{ctx['sector']}{period}同行上涨 {ctx['breadth']:.0%}（{ctx['peers']}只），"
            f"{BENCHMARKS[ctx['benchmark']]} {ctx['index_change_pct']:+.2f}%，对应市场上涨 {ctx['board_advance']:.0%}")


def weak_market_sessions(index, advance):
    ma = index.rolling(21).mean()
    falling = (index.lt(ma) & ma.diff(5).lt(0)).all(axis=1)
    weak_days = advance.lt(.5).where(advance.notna()).rolling(10).sum()
    return falling & weak_days.ge(6)
