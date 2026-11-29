"""Publish the close-of-session signal list from the volume-price setups and market participation."""

from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, replace

import pandas as pd

from core.config import get_config
from core.local_state import read_json
from skills.quant.resonance_allocation import (
    CAMPAIGN_WEIGHT_LIMIT, SUPPORT_PRIORITY_PCT, allocation, prioritize_near_support, sector_strength,
)
from skills.quant.v4_bid_curve import declare_limits
from skills.quant.v4_native_patterns import native_orders
from skills.trend import RESONANCE_MIN_SCORE, family_risk_limit
from skills.trend.resonance import EXECUTION, MAX_ENTRY_RISK_PCT, MODE, RELEASE, describe, score_setup
from workflows.market.resonance import market_context
from skills.trend.release_screen import LABELS, VERSION
from skills.trend.volume_trend import _market_state
from tools.market.backtest_data import input_dates, quotes
from tools.market.queries import stock_industries
from tools.market.trend_data import scan_universe
from tools.market.universe import strategy_member
from workflows.quant.inputs.v4_context import build_v4_context, load_v4_context
from workflows.quant.inputs.v4_features import load_features, prepare_stock
from workflows.quant.inputs.v4_native_events import include_native
from workflows.quant.inputs.v4_universe import START, WARMUP, _context
from workflows.quant.studies.v4_bid_curve import _curve
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.volume_trend_30f import PLAN


def rated_signal(signal, context, *, minimum=RESONANCE_MIN_SCORE, maximum_risk_pct=4.0):
    evidence = signal["evidence"]
    if not signal["preferred"] or not any(evidence.get(key) for key in ("native_30f", "staircase", "spring")):
        return None
    ceiling = family_risk_limit(maximum_risk_pct, signal["family"]) if maximum_risk_pct > 4 else maximum_risk_pct
    score = score_setup(evidence, context, minimum=minimum, maximum_risk_pct=ceiling)
    if score is None:
        return None
    bid = "uncapped" if evidence.get("native_pattern") == "gap_recovery" else "market_bid"
    return {**signal, "score": score, "evidence": {
        **evidence, "resonance": context, "opening_bid_mode": bid,
    }}


def selected_signals(stocks, day, context):
    selected = []
    for stock in stocks:
        if stock.code not in context:
            continue
        signals = [rated for signal in stock.signals
                   if stock.times[signal["i"]].normalize() == day
                   and (rated := rated_signal(signal, context[stock.code], maximum_risk_pct=MAX_ENTRY_RISK_PCT)) is not None]
        if signals:
            selected.append(replace(stock, signals=signals))
    return selected


def closing_orders(selected, members, ctx):
    if not selected or len(ctx.clock) < 21:
        return {}
    codes = [m["ts_code"] for m in members]
    closes = []
    for stamp in ctx.clock[[-21, -6, -1]]:
        day = stamp.date().isoformat()
        frame = quotes(codes, day, day, "1D").set_index("ts_code")
        if frame.empty or not frame.index.is_unique:
            raise ValueError(f"{day} 行业强度缺少唯一的日K收盘")
        closes.append((frame.close * frame.adj_factor).astype(float))
    stats = sector_strength(pd.DataFrame(closes), stock_industries()["data"])
    orders = allocation(((s, s.signals) for s in selected), stats, ctx.clock[-1].normalize() in ctx.prior_entries)
    return prioritize_near_support(orders)


def _batch(args):
    members, end, market, days = args
    get_config()
    codes = [m["ts_code"] for m in members]
    frames = {
        period: quotes(codes, START, end, period) for period in ("1D", "60F", "30F")
    }
    counts = {}
    for period, frame in frames.items():
        on_day = (
            pd.to_datetime(frame.bar_end).dt.normalize().eq(pd.Timestamp(end))
            if not frame.empty
            else []
        )
        counts[period] = (
            frame.loc[on_day, "ts_code"].value_counts()
            if not frame.empty
            else pd.Series(dtype=int)
        )
    for period, expected in (("30F", 8), ("60F", 4)):
        if (
            not counts[period]
            .reindex(counts["1D"].index, fill_value=0)
            .eq(expected)
            .all()
        ):
            raise ValueError(f"目标日 {period} 原生行情缺根，等待采集重试")
    grouped = {
        p: dict(tuple(frame.groupby("ts_code"))) if not frame.empty else {}
        for p, frame in frames.items()
    }
    stocks, issues = [], {}
    for m in members:
        code = m["ts_code"]
        if not all(code in groups for groups in grouped.values()):
            issues[code] = "缺少原生行情"
            continue
        raw = {p: groups[code] for p, groups in grouped.items()}
        stock, issue = prepare_stock(m, raw, market, days, max_entry_risk_pct=MAX_ENTRY_RISK_PCT)
        if issue:
            issues[code] = issue
            continue
        stocks.append(stock)
    if stocks:
        dates = pd.DatetimeIndex(days)
        orders = native_orders(
            stocks, frames, dates, _market_state(pd.Series(dates), market),
            max_entry_risk_pct=MAX_ENTRY_RISK_PCT,
        )
        stocks = [replace(s, signals=[*s.signals, *orders[s.code]]) for s in stocks]
    return stocks, issues


def inputs(end, members, progress, panel):
    if panel is not None:
        manifest = read_json(panel / "manifest.json", strict=True)

        def identity(rows):
            return {r["ts_code"]: (r["name"], r["industry"], r["board"]) for r in rows}

        panel_members = [m for m in manifest["members"] if strategy_member(m)]
        if manifest["end"] != end or identity(panel_members) != identity(members):
            raise ValueError("Frozen replay panel differs from today's stock universe")
        codes = {m["ts_code"] for m in members}
        stocks, issues = load_features(panel, max_entry_risk_pct=MAX_ENTRY_RISK_PCT)
        stocks = [s for s in stocks if s.code in codes]
        issues = {code: reason for code, reason in issues.items() if code in codes}
        stocks, _ = include_native(stocks, panel, max_entry_risk_pct=MAX_ENTRY_RISK_PCT)
        return stocks, issues, load_v4_context(panel)
    dates, _, daily = input_dates(WARMUP, end)
    days = [d for d in dates if str(d) >= START]
    if not days or str(days[-1]) != end or days[-1] not in daily:
        raise ValueError("缺少目标交易日日线")
    payload, _ = _context(None, days, dates, end, None)
    ctx = build_v4_context(payload)
    if ctx.policies[pd.Timestamp(end)].state == "unknown":
        raise ValueError("目标日指数或市场情绪数据不完整")
    tasks = (
        (members[i : i + 32], end, payload["market"], days)
        for i in range(0, len(members), 32)
    )
    stocks, issues = [], {}
    with ProcessPoolExecutor(max_workers=6) as pool:
        for batch, excluded in pool.map(_batch, tasks):
            stocks.extend(batch)
            issues.update(excluded)
            if progress:
                progress(len(stocks) + len(issues), len(members))
    return stocks, issues, ctx


def screen_config():
    return dict(selection_mode=MODE, risk_setups=True, release_label=RELEASE, universe_scope="sh_sz_non_st",
                allocation_revision=EXECUTION, max_entry_risk_pct=MAX_ENTRY_RISK_PCT, position_weight=CAMPAIGN_WEIGHT_LIMIT,
                support_priority_pct=SUPPORT_PRIORITY_PCT, hourly_support=True,
                reservation_policy="proportional", strong_exit_weights=[.2, .3, .5])


def scan(target, progress=None, panel=None, *, frozen_members=None):
    end = target.isoformat()
    universe = frozen_members
    if universe is None:
        universe = scan_universe(end, listed=True, exact_listed=True) or scan_universe(end, listed=True)
        if any(str(member["membership_date"])[:10] > end for member in universe):
            raise ValueError("目标日股票池缺失，较晚采集的股票池不能用于历史收盘筛选")
    members = sorted(
        (m for m in universe if strategy_member(m)),
        key=lambda m: m["ts_code"],
    )
    if not members or not all(m.get("observed_at") for m in members):
        raise ValueError("目标日的非ST上市股票池缺失")
    stocks, issues, ctx = inputs(end, members, progress, panel)
    if (
        not stocks
        or len(stocks) + len(issues) != len(members)
        or str(ctx.clock[-1].date()) != end
    ):
        raise ValueError("策略行情覆盖或截止日不一致")
    policy_ctx, _ = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=MAX_ENTRY_RISK_PCT)
    day = pd.Timestamp(end)
    policy = policy_ctx.policies[day]
    context, breadth = market_context(members, ctx.clock[-1], closing_guard=True)
    if breadth.get("stress") or breadth.get("guard_paused"):
        policy = replace(policy, risk_multiplier=0.0, allow_add=False)
    selected = selected_signals(stocks, day, context)
    orders = closing_orders(selected, members, ctx)
    return snapshot_rows(ctx.clock[-1], members, selected, orders, policy, breadth, issues)


def snapshot_rows(cutoff, members, selected, orders, policy, breadth, issues, *, settings=None):
    settings = screen_config() if settings is None else settings
    max_risk = settings["max_entry_risk_pct"]
    end = cutoff.date().isoformat()
    executable = declare_limits([replace(s, signals=[orders[s.code]]) for s in selected if s.code in orders],
                                {cutoff.normalize(): policy}, _curve("original"))
    orders = {s.code: s.signals[0] for s in executable}
    signals = [(s, orders.get(s.code) or max(s.signals, key=lambda q: (q["score"], q["leg"]))) for s in selected]
    signals.sort(key=lambda pair: (pair[0].code not in orders, -pair[1]["score"], pair[0].code))
    stamp = str(cutoff)
    rows = {
        m["ts_code"]: {
            **m,
            "observed_at": str(m["observed_at"]),
            "membership_date": str(m["membership_date"]),
            "state": "数据不足" if m["ts_code"] in issues else "未入选",
            "reason": issues.get(m["ts_code"], ""),
            "eligible": False,
            "setup_watch": False,
            "score": 0,
            "checks": [],
        }
        for m in members
    }
    for stock in selected:
        rows[stock.code]["screen_events"] = [
            {"origin": sig["leg"], "at": stamp, "family": sig["family"],
             "entry": policy.risk_multiplier > 0 and orders.get(stock.code, {}).get("leg") == sig["leg"]
                      and orders[stock.code]["family"] == sig["family"]}
            for sig in stock.signals
        ]
    for rank, (stock, sig) in enumerate(signals):
        i, evidence = sig["i"], sig["evidence"]
        scale = stock.data["scale"][i]
        close = float(stock.data["adjusted_close"][i] / scale)
        stop = float(sig["stop"] / scale)
        family = sig["family"]
        allowed = policy.risk_multiplier > 0 and stock.code in orders
        state = "市场暂停新仓" if policy.risk_multiplier <= 0 else "次日开盘待核价" if allowed else "形态观察"
        reason = f"{LABELS[family]} · {describe(evidence['resonance'])} · {state}"
        if stock.code in orders:
            reason += " · " + ("行业领先" if evidence["opportunity_lane"] == "sector" else "深跌缺口守稳")
        bid = evidence.get("declared_auction_limit")
        if bid is not None:
            reason += f"，预挂上限 {bid:.2f} 元"
        rows[stock.code].update(
            state=state,
            eligible=allowed,
            setup_watch=True,
            bar_end=stamp,
            pattern=family,
            pattern_label=LABELS[family],
            reason=reason,
            opportunity_rank=rank + 1,
            score=evidence.get("screen_score", sig["score"]),
            trend60=dict(
                origin=sig["leg"], ready=allowed, fresh=True, state=LABELS[family]
            ),
            stop_price=stop,
            risk_pct=100 * (1 - stop / close),
            metrics={"close": close},
            auction_limit=bid,
            max_entry_risk_pct=min(policy.max_entry_risk_pct, family_risk_limit(max_risk, family)),
            evidence=evidence,
        )
    eligible = sum(r["eligible"] for r in rows.values())
    states = dict(Counter(r["state"] for r in rows.values()))
    stats = dict(
        as_of=stamp,
        data_latest=stamp,
        universe=len(rows),
        eligible=eligible,
        states=states,
    )
    metadata = dict(
        **stats,
        config=settings,
        start=START,
        factor_latest=end,
        price_basis="forward_asof",
        tracking_min_score=RESONANCE_MIN_SCORE,
        score_scale=100,
        market_breadth=breadth,
        strategy_version="60f-resonance-" + settings["release_label"],
        market_policy=asdict(policy),
        opportunity_watch=len(signals),
        boards=dict(Counter(m["board"] for m in members)),
        timeframes={"1D": stats, "60F": stats},
        opportunity_patterns=dict(
            Counter(r["pattern"] for r in rows.values() if r["eligible"])
        ),
        method=(f"60F双形态、原生30F、行业与市场情绪。趋势回调结构风险上限{family_risk_limit(max_risk, 'trend_pullback'):g}%，底部反转上限{max_risk:g}%，"
                f"量价共振分严格大于{RESONANCE_MIN_SCORE:g}分入选，无每日名额。"
                f"本期市场状态的开盘风险上限为{policy.max_entry_risk_pct:g}%，次日按竞价、仓位和可成交性核验。"),
    )
    return stamp, metadata, list(rows.values())
