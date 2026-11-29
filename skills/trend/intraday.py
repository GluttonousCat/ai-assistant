"""Closed 60F observations; daily-entry confirmation is never manufactured."""
import math
import json
from datetime import timedelta
from functools import lru_cache

import pandas as pd

from core.logger import get_logger
from skills.trend.screen_version import is_release_config
from skills.trend.resonance import entry_risk_limit
from skills.trend import RESONANCE_MIN_SCORE, family_risk_limit
from skills.trend.base_confirmation import confirmation_today
from skills.trend.intraday_followup import build_followup, visible_followup
from skills.trend.mtf import MtfConfig, minute_context
from skills.trend.parent_context import annotate_summary
from skills.trend.chart_history import five_year_start
from tools.market.trend_data import adjust_prices, intraday_report, intraday_schedule, scan_inputs, scan_daily_inputs, scan_half_inputs

logger = get_logger(__name__)


def rank_candidates(rows):
    return sorted(rows, key=lambda row: (-row["score"], row["ts_code"]))


def mark_watch_entries(rows, previous_rounds, cutoff):
    """Date the current watch using only confirmed observations available at the cutoff."""
    day = cutoff[:10]
    state = {}
    codes = {row["ts_code"] for row in rows}

    def record(row, stamp):
        code = row["ts_code"]
        if row["score"] <= RESONANCE_MIN_SCORE:
            state[code] = ("below_threshold", None, None)
            return
        origin = str((row.get("trend60") or {}).get("origin") or "").replace("T", " ")
        prior, _, old_origin = state.get(code, ("unknown", None, None))
        if origin and origin == old_origin:
            return
        if origin[:10] == stamp[:10]:
            state[code] = ("new_structure", stamp, origin)
        elif prior == "below_threshold":
            state[code] = ("newly_qualified", stamp, origin)
        else:
            state[code] = ("continued" if stamp[:10] < day else "unknown", None, origin)

    for report in previous_rounds:
        stamp = report["as_of"]
        if stamp >= cutoff:
            continue
        statuses = report.get("scan_status", {})
        for code in codes:
            if statuses.get(code) == "filtered":
                state[code] = ("below_threshold", None, None)
        for row in report["data"]:
            if row["ts_code"] in codes:
                record(row, stamp)
    for row in rows:
        record(row, cutoff)
        status, since, _ = state[row["ts_code"]]
        new_today = bool(since and since[:10] == day)
        row.update(new_today=new_today, watch_since=since,
                   watch_status="continued" if since and not new_today else status)


@lru_cache(maxsize=4)
def _legacy_followup(run_id, created_at):
    report = intraday_report(run_id)
    if not report or report.get("created_at") != created_at:
        return None
    return visible_followup(build_followup(report), report["as_of"])


def dashboard():
    from tools.market.trend_data import latest_half_probes
    report = intraday_report()
    if not report:
        probes = latest_half_probes()
        return {"data": [], "as_of": None, "half_probes": probes} if probes else None
    public = {key: value for key, value in report.items() if key != "scan_status"}
    public["half_probes"] = latest_half_probes()
    config = report.get("config") or {}
    if is_release_config(config):
        public["max_entry_risk_pct"] = entry_risk_limit(config)
        public["pullback_risk_limit_pct"] = family_risk_limit(public["max_entry_risk_pct"], "trend_pullback")
    if "follow_up" not in public and all(report.get(key) for key in ("run_id", "created_at", "as_of", "daily_as_of")):
        try:
            public["follow_up"] = _legacy_followup(report["run_id"], report["created_at"])
        except Exception as error:
            logger.warning("历史轮次跟踪暂缺: %s", type(error).__name__)
    candidates = rank_candidates([r for r in report["data"] if r["score"] > RESONANCE_MIN_SCORE])
    statuses = dict(report.get("statuses", {}))
    removed = len(report["data"]) - len(candidates)
    if removed and "candidate" in statuses:
        statuses["candidate"] -= removed
        statuses["filtered"] = statuses.get("filtered", 0) + removed
    return {**public, "data": candidates, "statuses": statuses,
            "minimum_score": RESONANCE_MIN_SCORE, "schedule": intraday_schedule()}


def half_probe_chart(code, run_id, at):
    from tools.market.trend_data import half_probe_report
    report = half_probe_report(run_id)
    event = next((e for e in report.get("data", []) if e["ts_code"] == code and e["at"] == at), None)
    if not event:
        raise LookupError("该轮没有对应的30F信号")
    chart = chart_at_snapshot(code, report, "30F", at)
    for bar in chart["data"]:
        stamp = bar["bar_end"].replace("T", " ")[:19]
        if stamp == at:
            bar["probe_label"] = "放量上试"
        elif event.get("price") and stamp == event.get("confirmed_at"):
            bar["probe_label"] = "收盘确认"
        elif stamp == event.get("invalidated_at"):
            bar["probe_label"] = "支撑失守"
    return chart


def chart(code, run_id=None, timeframe="60F"):
    if timeframe not in ("1D", "60F", "30F"):
        raise ValueError("仅支持日K、60F与30F")
    # Read the requested archive even while the next session is being published.
    report = intraday_report(run_id)
    if not report:
        raise LookupError("该股票不在已发布盘中观察名单中")
    candidate = next((r for r in report["data"] if r["ts_code"] == code), None)
    confirmation = next((r for r in report.get("base_confirmations", ()) if r["ts_code"] == code), None)
    watch = next((r for r in report.get("hourly_watches", ()) if r["ts_code"] == code), None)
    if candidate is None and confirmation is None and watch is None:
        raise LookupError("该股票不在已发布盘中观察名单中")
    marker = (candidate.get("trend60") or {}).get("origin") if candidate else (
        confirmation["confirmed_at"] if confirmation else watch["at"])
    return chart_at_snapshot(code, report, timeframe, marker)


def chart_at_snapshot(code, report, timeframe="60F", origin=None):
    """Build display bars against the supplied published cutoffs."""
    cutoff, daily_cutoff = pd.Timestamp(report["as_of"]), pd.Timestamp(report["daily_as_of"])
    if daily_cutoff >= cutoff.normalize():
        raise ValueError("盘中日K背景必须早于当天")
    start = report.get("start", "2026-01-01")
    read_bars = scan_half_inputs if timeframe == "30F" else scan_inputs
    raw = read_bars([code], start, str(cutoff))
    raw = raw[pd.to_datetime(raw.bar_end) <= cutoff].copy() if not raw.empty else raw
    minute, issue = adjust_prices(raw, require_amount=timeframe != "30F")
    if issue or pd.Timestamp(minute.bar_end.max()) != cutoff:
        return {"data": [], "issue": issue or f"该时点{'30F' if timeframe == '30F' else '60F'}不完整"}
    frame = minute
    if timeframe == "1D":
        begin = five_year_start(str(daily_cutoff))
        raw_daily = scan_daily_inputs([code], str(begin - timedelta(days=70)), str(daily_cutoff))
        raw_daily = raw_daily[pd.to_datetime(raw_daily.bar_end) <= daily_cutoff].copy() if not raw_daily.empty else raw_daily
        frame, issue = adjust_prices(raw_daily)
        if issue or pd.Timestamp(frame.bar_end.max()) != daily_cutoff:
            return {"data": [], "issue": issue or "此前完整日K背景不足"}
        # Native daily and minute bars share today's genuine ex-rights anchor.
        scale = float(frame.adj_factor.iloc[-1]) / float(minute.adj_factor.iloc[-1])
        frame[["open", "high", "low", "close"]] *= scale
    if timeframe == "60F" and is_release_config(report.get("config") or {}):
        from skills.trend.release_screen import chart as release_chart, chart_config, chart_evidence
        from tools.market.trend_data import load_dashboard

        source_id = report.get("source_snapshot_run_id")
        snapshot = load_dashboard(source_id, code=code) if source_id else None
        settings = dict(report["config"])
        if snapshot and pd.Timestamp(snapshot["as_of"]) < cutoff.normalize():
            settings = chart_config(settings, next(iter(snapshot["data"]), {}), source_id)
        settings = chart_evidence(settings, code, str(cutoff))
        detail = release_chart(frame, code, str(cutoff), timeframe, settings, None)
        for bar in detail["data"]:
            bar["tracking_signal"] = bool(origin) and pd.Timestamp(bar["bar_end"]) == pd.Timestamp(origin)
        return {**detail, "config": report["config"], "run_id": report["run_id"], "daily_as_of": str(daily_cutoff)}
    for window in (8, 13, 21):
        frame[f"ma{window}"] = frame.close.rolling(window, min_periods=window).mean()
    if timeframe == "1D":
        frame = frame[pd.to_datetime(frame.bar_end).dt.date >= begin]
    else:
        frame = frame.tail(1000)
    fields = ["bar_end", "open", "high", "low", "close", "volume", "amount", "ma8", "ma13", "ma21"]
    bars = json.loads(frame[fields].to_json(orient="records", date_format="iso"))
    for bar in bars:
        bar["eligible"] = False
        bar["tracking_signal"] = bool(origin) and (pd.Timestamp(bar["bar_end"]) == pd.Timestamp(origin)
                                                   if timeframe != "1D" else str(bar["bar_end"])[:10] == str(origin)[:10])
    return {"run_id": report["run_id"], "code": code, "as_of": str(cutoff),
            "daily_as_of": str(daily_cutoff), "timeframe": timeframe, "data": bars,
            "config": {"selection_mode": "tracking"}, "history_years": 5 if timeframe == "1D" else None}


def _possible_breakout(minute, cutoff):
    # Only today's four closed bars can contain a new event.
    tail = minute.tail(12)
    ceilings = tail.high.shift().rolling(8).max()
    return bool(((pd.to_datetime(tail.bar_end) >= cutoff.normalize()) & (tail.close > ceilings)).any())


def observe(minute, daily, cutoff, daily_cutoff, config):
    minute, mi = adjust_prices(minute)
    daily, di = adjust_prices(daily)
    if mi or di:
        return {"status": "data_missing", "issue": mi or di}
    # Use today's common factor anchor when an ex-rights event separates the
    # last complete daily bar from today's minute prices.
    scale = float(daily.adj_factor.iloc[-1]) / float(minute.adj_factor.iloc[-1])
    daily[["open", "high", "low", "close"]] *= scale
    if pd.Timestamp(minute.bar_end.max()) != pd.Timestamp(cutoff) or pd.Timestamp(daily.bar_end.max()) != pd.Timestamp(daily_cutoff):
        return {"status": "data_missing", "issue": "60F或完整日K截止不符（含停牌/复牌）"}
    if pd.Timestamp(daily.bar_end.max()) >= pd.Timestamp(cutoff).normalize():
        raise ValueError("盘中观察只能使用此前已完成的日K背景")
    if is_release_config(config):
        from skills.trend.release_screen import observe_prefix
        risk_limit = entry_risk_limit(config)
        result = observe_prefix(minute, daily, cutoff, max_entry_risk_pct=risk_limit)
        if (len(daily) >= 20 and daily.amount.tail(20).mean() >= 30_000_000
                and _possible_breakout(minute, pd.Timestamp(cutoff))):
            # Earlier base-confirmation archives used the MTF observation limit.
            cap = risk_limit if "max_entry_risk_pct" in config or config.get("release_label") in {"v1.5", "v1.6"} else MtfConfig.max_risk_pct
            cfg = MtfConfig(fresh_reversal=True, reversal_cycle_reset=True, max_risk_pct=cap)
            event = confirmation_today(minute_context(minute, cfg), cfg)
            if event:
                result["base_confirmation"] = event
        return result
    cfg = MtfConfig(**config)
    liquidity = float(daily.amount.tail(20).mean()) if len(daily) >= 20 else 0.
    check_confirmation = (cfg.fresh_reversal and liquidity >= cfg.min_daily_amount
                          and minute.bar_end.is_unique and _possible_breakout(minute, pd.Timestamp(cutoff)))
    # A rising M8 is mandatory for a fresh reversal. Its one-bar change equals
    # (close[t] - close[t-8]) / 8. Skip full state reconstruction on clear declines.
    if cfg.fresh_reversal and len(minute) > cfg.fast:
        recent = minute.tail(cfg.fast + 1)
        prior_close = float(recent.close.iloc[0])
        if not check_confirmation and minute.bar_end.is_unique and recent.close.iloc[-1] < prior_close * (1 - 1e-10):
            return {"status": "filtered", "issue": "60F短均线尚未转升"}
    evaluated = minute_context(minute, cfg)
    result = _candidate(evaluated, daily, cutoff, daily_cutoff, cfg, liquidity)
    if check_confirmation:
        event = confirmation_today(evaluated, cfg)
        if event:
            result["base_confirmation"] = event
    return result


def _candidate(evaluated, daily, cutoff, daily_cutoff, cfg, liquidity):
    last = evaluated.iloc[-1]
    if not cfg.fresh_reversal or not bool(last.get("reversal_fresh", False)):
        return {"status": "filtered", "issue": "没有现行规则的低位早期60F结构"}
    close, atr, floor = float(last.close), float(last.atr), float(last.reversal_floor)
    if not all(math.isfinite(v) and v > 0 for v in (close, atr, floor)):
        return {"status": "data_missing", "issue": "结构或波动预热不足"}
    stop = min(floor - .15 * atr, close - cfg.stop_atr * atr)
    risk = (close - stop) / close * 100
    trend_ok = bool(last.trend_ready)
    risk_ok = stop > 0 and 0 < risk <= cfg.max_risk_pct
    extension = (close - float(last[f"ma{cfg.mid}"])) / atr
    extension_ok = extension <= cfg.max_extension_atr
    if not trend_ok or not risk_ok or not extension_ok or liquidity < cfg.min_daily_amount:
        return {"status": "filtered", "issue": "60F修复/结构风险/偏离/昨日流动性尚未通过"}
    origin = pd.Timestamp(last.reversal_start)
    today = evaluated[pd.to_datetime(evaluated.bar_end).dt.date == pd.Timestamp(cutoff).date()]
    summary = {"status": "candidate", "eligible": False, "setup_watch": True,
        "state": "盘中观察 · 待盘后复核", "pattern": "base_rebound",
        "score": round(40 + 20 + 10 + 10 * max(0., 1 - risk / cfg.max_risk_pct), 1),
        "score_scope": "盘中观察最高80分，未计未完成日K的20分",
        "signal_date": str(origin)[:10], "new_today": origin.date() == pd.Timestamp(cutoff).date(),
        "bar_end": str(last.bar_end), "stop_price": round(stop, 6), "risk_pct": round(risk, 4),
        "metrics": {"close": close, "atr": atr, "ma8": float(last.ma8), "ma13": float(last.ma13),
                    "ma21": float(last.ma21), "volume_ratio": float(last.volume_ratio) if pd.notna(last.volume_ratio) else None,
                    "daily_amount": liquidity},
        "trend60": {"ready": trend_ok, "fresh": True, "origin": origin.isoformat(),
                    "age_bars": int(last.reversal_age), "bullish_count": int(last.reversal_bulls),
                    "gain_atr": float(last.reversal_gain_atr), "state": str(last.reversal_state)},
        "today_bars": [{"bar_end": str(r.bar_end), "open": float(r.open), "close": float(r.close),
                        "high": float(r.high), "low": float(r.low), "volume": float(r.volume)} for r in today.itertuples()],
        "reason": f"60F早期结构第{int(last.reversal_age)}根，推进{int(last.reversal_bulls)}阳；M8转升且收于M8上方，结构风险{risk:.2f}%，仅作盘中观察",
        "checks": [{"label": "已完成60F修复", "passed": True}, {"label": "结构止损与风险距离", "passed": True},
                   {"label": "昨日20日平均成交额", "passed": True}, {"label": "完整日K入场确认", "passed": False}]}
    return annotate_summary(summary, daily, daily_cutoff)
