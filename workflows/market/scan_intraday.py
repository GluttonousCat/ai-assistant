"""Rank a collected closed prefix; official EOD scans and email state stay intact."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from html import escape
import json
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import pandas as pd

from core.config import get_config
from core.local_state import read_json, write_json, file_lock
from core.logger import get_logger
from core.observability import observed, task_progress
from workflows.market.collect_intraday import SLOTS
from skills.trend import RESONANCE_MIN_SCORE, family_risk_limit
from skills.trend.resonance import MODE, describe, entry_risk_limit, score_setup
from workflows.market.resonance import market_context
from skills.trend.screen_version import is_release_config
from skills.trend.intraday import mark_watch_entries, observe, rank_candidates
from skills.trend.intraday_half import attach_half_hour_evidence
from skills.trend.hourly_watch import WATCH_VERSION
from skills.trend.intraday_followup import apply_followup, build_followup
from skills.trend.chart_history import stock_chart
from skills.trend.digest import export_csv
from skills.trend.mtf import MtfConfig, minute_context
from skills.trend.parent_context import annotate_chart
from skills.trend.episode_support import market_timestamp
from storage.repositories.intraday_watch import publish_report
from tools.market.chart_image import render_pair
from tools.kline.calendar import get_last_trading_day
from tools.market.trend_data import intraday_report, load_dashboard, scan_inputs, scan_daily_inputs, adjust_prices
from tools.market.trend_data import scan_half_inputs, visible_close_snapshot

logger = get_logger(__name__)


def snapshot_for_round(source_id, cutoff):
    pinned = load_dashboard(source_id, False)
    published = market_timestamp((pinned or {}).get("created_at"))
    if (not pinned or (pinned.get("metadata") or {}).get("reconstructed")
            or published and published > cutoff):
        pinned = visible_close_snapshot(cutoff[:10], pd.Timestamp(cutoff, tz="Asia/Shanghai").to_pydatetime())
        if not pinned:
            raise ValueError("截止时没有已发布的盘后策略快照")
    return pinned


def _previous_rounds(day, clock, config):
    slots = [(str(get_last_trading_day(day)), "15:00")]
    slots.extend((day, slot) for slot in SLOTS if slot < clock)
    for date, slot in slots:
        report = intraday_report(f"{date}_{slot.replace(':', '')}")
        if report and not report.get("historical_replay") and report.get("as_of") == f"{date} {slot}:00" and report.get("config") == config:
            yield report


def batch(members, start, cutoff, daily_cutoff, config):
    get_config()  # spawned workers start with an empty config
    codes = [m["ts_code"] for m in members]
    minute = scan_inputs(codes, start, cutoff)
    daily = scan_daily_inputs(codes, start, daily_cutoff)
    mg = dict(tuple(minute.groupby("ts_code"))) if not minute.empty else {}
    dg = dict(tuple(daily.groupby("ts_code"))) if not daily.empty else {}
    results = []
    targets = defaultdict(list)
    for member in members:
        code = member["ts_code"]
        result = observe(mg.get(code, pd.DataFrame()), dg.get(code, pd.DataFrame()), cutoff, daily_cutoff, config)
        results.append({**member, **result})
        if config.get("selection_mode") == MODE:
            if result["status"] == "candidate":
                targets[code].append((result["trend60"]["origin"], results[-1]))
            if event := result.get("base_confirmation"):
                targets[code].append((event["confirmed_at"], event))
            for event in result.get("hourly_watches", []):
                targets[code].append((event["at"], event))
    enrich_half_hour(targets, cutoff, minute, allow_missing=True)
    return results


def report_half_targets(report):
    targets = defaultdict(list)
    for row in report["data"]:
        targets[row["ts_code"]].append((row["trend60"]["origin"], row))
    for group, field in (("base_confirmations", "confirmed_at"), ("hourly_watches", "at")):
        for event in report.get(group, []):
            targets[event["ts_code"]].append((event[field], event))
    return targets


def enrich_half_hour(targets, cutoff, hourly_frame, *, allow_missing=False):
    """Read enough earlier pairs for the 20-observation baseline of every time slot."""
    if not targets:
        return
    first = min(pd.Timestamp(at) for rows in targets.values() for at, _ in rows).normalize()
    hours = hourly_frame.loc[hourly_frame.ts_code.isin(targets)] if not hourly_frame.empty else hourly_frame
    start = first
    if not hours.empty:
        prior = hours.loc[pd.to_datetime(hours.bar_end).lt(first)]
        if not prior.empty:
            prior = prior.sort_values("bar_end")
            history = prior.groupby(["ts_code", pd.to_datetime(prior.bar_end).dt.time]).tail(20)
            start = pd.Timestamp(history.bar_end.min())
    try:
        half = scan_half_inputs(list(targets), str(start.date()), cutoff)
    except Exception as error:
        if not allow_missing:
            raise
        logger.warning("盘中原生30F读取失败 %s，只保留本批60F观察: %s", cutoff, type(error).__name__)
        half = pd.DataFrame()
    halves = dict(tuple(half.groupby("ts_code"))) if not half.empty else {}
    groups = dict(tuple(hours.groupby("ts_code"))) if not hours.empty else {}
    for code, rows in targets.items():
        attach_half_hour_evidence(groups.get(code, pd.DataFrame()), halves.get(code, pd.DataFrame()), cutoff, rows)


def annotate_half_report(report):
    if any("confirmation_30f" not in row for targets in report_half_targets(report).values()
           for _, row in targets):
        raise ValueError("Incomplete half-hour evidence for a displayed signal")
    report["half_hour_version"] = 1
    if report.get("historical_replay"):
        note = "本轮原生30F复核按各信号触发时点补算。"
        if note not in report.get("note", ""):
            report["note"] = report.get("note", "") + note
    else:
        report["note"] = (
            f"60F观察与原生30F量价复核截至{report['as_of'][11:16]}，日K背景截至上一完整日。"
            "各信号附触发时的30F结果，盘后再确认次日候选。"
        )
    for row in report["data"]:
        row["reason"] = row["reason"].replace("待盘后原生30F复核", "待盘后确认次日候选")


def confirmation_rows(results):
    rows = []
    for row in results:
        if event := row.get("base_confirmation"):
            rows.append({"ts_code": row["ts_code"], "name": row["name"], **event})
    return sorted(rows, key=lambda r: (r["state"] == "failed", r["confirmed_at"], r["ts_code"]))


def make_chart(row, snapshot, cutoff, daily_cutoff, folder):
    code, config = row["ts_code"], snapshot["metadata"]["config"]
    raw = scan_inputs([code], snapshot["metadata"]["start"], cutoff)
    minute, issue = adjust_prices(raw)
    daily = stock_chart(code, snapshot["metadata"]["start"], daily_cutoff, config, "1D")
    if issue or daily.get("issue"):
        raise ValueError("盘中图表所需真实行情或因子不完整")
    previous_factor = float(raw.loc[pd.to_datetime(raw.bar_end) <= pd.Timestamp(daily_cutoff), "adj_factor"].iloc[-1])
    current_factor = float(raw.adj_factor.iloc[-1])
    scale = previous_factor / current_factor
    for candle in daily["data"]:
        for field in ("open", "high", "low", "close", "ma8", "ma13", "ma21"):
            if candle.get(field) is not None:
                candle[field] *= scale
    if is_release_config(config):
        from skills.trend.release_screen import chart, chart_config
        detail = chart(minute, code, cutoff, "60F", chart_config(config, row), None)
    else:
        native, di = adjust_prices(scan_daily_inputs([code], snapshot["metadata"]["start"], daily_cutoff))
        if di:
            raise ValueError(di)
        native[["open", "high", "low", "close"]] *= scale
        m = annotate_chart(minute_context(minute, MtfConfig(**config)), native)
        m["eligible"] = False
        detail = {"data": json.loads(m.to_json(orient="records", date_format="iso"))}
    png = render_pair(daily, detail, stop=row["stop_price"])
    (folder / "charts").mkdir(exist_ok=True)
    target = folder / "charts" / (code + ".png")
    temporary = target.with_suffix(".png.tmp")
    temporary.write_bytes(png)
    temporary.replace(target)


def build_report(results, snapshot, manifest, audit, run_id, cutoff, daily_cutoff, bad, context, breadth, previous_reports):
    clock = cutoff[11:16]
    confirmations = confirmation_rows(results)
    watches = sorted(
        (dict(ts_code=r["ts_code"], name=r["name"], **event)
         for r in results for event in r.pop("hourly_watches", [])),
        key=lambda r: (r["at"], r["volume_ratio"], r["ts_code"]), reverse=True,
    )
    config = snapshot["metadata"]["config"]
    resonance = config.get("selection_mode") == MODE
    risk_limit = entry_risk_limit(config)
    for row in results:
        row.pop("base_confirmation", None)
        if row["status"] != "candidate":
            continue
        if resonance:
            peers = context.get(row["ts_code"])
            row["score"] = score_setup(row["evidence"], peers,
                                       maximum_risk_pct=family_risk_limit(risk_limit, row["pattern"]))
            if row["score"] is not None:
                row["evidence"]["resonance"] = peers
                row["reason"] = f"60F{row['pattern_label']} · {describe(peers)}，待盘后原生30F复核"
        if row["score"] is None or row["score"] <= RESONANCE_MIN_SCORE:
            row["status"] = "filtered"
    candidates = rank_candidates([r for r in results if r["status"] == "candidate"])
    mark_watch_entries(candidates, previous_reports, cutoff)
    report = {"run_id": run_id, "as_of": cutoff, "daily_as_of": daily_cutoff,
        "start": snapshot["metadata"]["start"],
        "created_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(), "source": "akshare-sina",
        "source_snapshot_run_id": snapshot["run_id"], "collection_snapshot_run_id": manifest["snapshot_run_id"],
        "config": snapshot["metadata"]["config"],
        "strategy_version": snapshot.get("version"),
        "score_scale": 100 if resonance else 80,
        "market_breadth": breadth,
        "score_scope": ("60F结构、量价与截至本轮的市场和同行参与度评分，满分100" if resonance else
                        "v1.0盘中观察按60F结构风险排序，原生30F与全池排名在盘后确认"
                        if is_release_config(snapshot["metadata"]["config"])
                        else "盘中观察最高80分；未计完整日K确认20分，不等同盘后100分评分"),
        "universe": audit["total"], "collected": audit["complete"], "collection_failed": len(bad),
        "minimum_score": RESONANCE_MIN_SCORE,
        "statuses": dict(Counter(r["status"] for r in results)), "data": candidates,
        "base_confirmations": confirmations, "base_confirmation_version": 1,
        **({"hourly_watches": watches, "hourly_watch_version": WATCH_VERSION}
           if is_release_config(snapshot["metadata"]["config"]) else {}),
        "slots": [slot for slot in SLOTS if slot <= clock],
        "note": f"仅使用今天截至{clock}已收盘60F；日K背景截至上一完整日。eligible均为false，等待盘后复核。"}
    report["scan_status"] = {**dict.fromkeys(bad, "data_missing"),
                             **{row["ts_code"]: row["status"] for row in results}}
    return report


def save_files(report, folder, snapshot=None, render_static=False):
    cutoff, daily_cutoff = report["as_of"], report["daily_as_of"]
    candidates = report["data"]
    write_json(folder / "report.json", report)
    (folder / "candidates.csv").write_text(export_csv(candidates), encoding="utf-8-sig")
    if render_static:
        for i, row in enumerate(candidates, 1):
            make_chart(row, snapshot, cutoff, daily_cutoff, folder)
            if i % 10 == 0 or i == len(candidates):
                logger.info("盘中候选图表 %s/%s", i, len(candidates))
    links = ''.join(f'<tr><td>{escape(r["name"])}</td><td>{r["ts_code"]}</td><td>{r["score"]}</td><td>{escape(r.get("context_pattern") or r["pattern"])}</td><td>{r["risk_pct"]:.2f}%</td></tr>' for r in candidates)
    charts = ''.join(f'<section><h2>{escape(r["name"])} · {r["score"]}分</h2><p>{escape(r["reason"])}</p><img src="charts/{r["ts_code"]}.png" style="width:100%;height:auto"></section>' for r in candidates) if render_static else '<p>交互K线请打开项目「股票行情 → 盘中观察」。</p>'
    html = f'<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="background:#11100f;color:#e6dac5;font-family:Microsoft YaHei,Arial;max-width:1100px;margin:30px auto;padding:20px"><h1>盘中60F观察 · {escape(cutoff)}</h1><p>{escape(report["note"])}</p><p>股票池{report["universe"]}，已完成前缀{report["collected"]}，候选{len(candidates)}。{escape(report["score_scope"])}</p><table cellpadding="10">{links}</table>{charts}</body></html>'
    (folder / "report.html").write_text(html, encoding="utf-8")


@observed("intraday_scan", "盘中趋势扫描")
def run(day, clock="11:30", wait=False, render_static=False):
    if clock not in SLOTS:
        raise ValueError("不支持的60F截止时点")
    cfg = get_config()
    task_progress(f"准备扫描 {day} {clock} 的60F趋势")
    folder = Path(cfg.root_dir) / "output" / "market" / "intraday_watch" / f"{day}_{clock.replace(':', '')}"
    if wait:
        deadline = time.monotonic() + 1800
        while not (folder / "audit.json").is_file():
            if time.monotonic() >= deadline:
                raise TimeoutError("等待盘中采集超过30分钟，请先检查采集进度")
            time.sleep(10)
    with file_lock(folder / "analysis.lock") as acquired:
        if not acquired:
            raise RuntimeError("已有同批盘中扫描在运行")
        audit = read_json(folder / "audit.json", strict=True)
        manifest = read_json(folder / "collection.json", strict=True)
        if manifest.get("limited"):
            raise ValueError("限量采集仅供抽查，盘中发布需要全池采集")
        if not audit or not audit["total"] or audit["complete"] < .95 * audit["total"]:
            raise ValueError("今日60F采集覆盖不足95%，不发布看似完整的推荐")
        cutoff = f"{day} {clock}:00"
        snapshot = snapshot_for_round(manifest["snapshot_run_id"], cutoff)
        daily_cutoff = snapshot["metadata"].get("timeframes", {}).get("1D", {}).get("as_of", snapshot["as_of"])
        if pd.Timestamp(daily_cutoff) >= pd.Timestamp(day):
            raise ValueError("盘中母趋势只能沿用之前完整日K")
        bad = {r["ts_code"] for r in audit["failed"]}
        members = [m for m in manifest["universe"] if m["ts_code"] not in bad]
        results = []
        # observe() is pure CPU, so threads serialize on the GIL; batches run in processes.
        with ProcessPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(batch, members[i:i+50], snapshot["metadata"]["start"], cutoff, daily_cutoff, snapshot["metadata"]["config"]) for i in range(0, len(members), 50)]
            for future in as_completed(futures):
                results.extend(future.result())
                write_json(folder / "analysis_progress.json", {"completed": len(results), "total": len(members)})
                task_progress(completed=len(results), total=len(members))
                if len(results) % 250 == 0 or len(results) == len(members):
                    logger.info("盘中扫描进度 %s/%s", len(results), len(members))
        config = snapshot["metadata"]["config"]
        resonance = config.get("selection_mode") == MODE
        context, breadth = market_context(manifest["universe"], cutoff,
            config.get("release_label") in {"v1.3", "v1.4", "v1.5", "v1.6"}) if resonance else ({}, {})
        report = build_report(results, snapshot, manifest, audit, folder.name, cutoff, daily_cutoff,
                              bad, context, breadth, _previous_rounds(day, clock, config))
        if resonance:
            annotate_half_report(report)
        try:
            apply_followup(report, build_followup(report))
        except Exception as error:
            message = "历史信号审核未完成，等待重试"
            write_json(folder / "analysis_progress.json", {
                "completed": len(results), "total": len(members), "status": "followup_pending",
                "reason": message, "error_type": type(error).__name__,
            })
            task_progress(warning=message)
            raise RuntimeError(message) from error
        report["followup_status"] = "complete"
        save_files(report, folder, snapshot, render_static)
        candidates = report["data"]
        publish_report(report)
        return {"run_id": report["run_id"], "collected": audit["complete"], "candidates": len(candidates), "new_today": sum(r["new_today"] for r in candidates), "statuses": report["statuses"]}


def main():
    parser = argparse.ArgumentParser(description="已完成60F前缀的独立盘中观察，不覆盖盘后看板")
    parser.add_argument("--day", default=str(datetime.now(ZoneInfo("Asia/Shanghai")).date()))
    parser.add_argument("--cutoff", default="11:30", choices=SLOTS)
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--render-static", action="store_true", help="额外导出静态PNG；前端使用可交互K线")
    args = parser.parse_args()
    print(json.dumps(run(args.day, args.cutoff, args.wait, args.render_static)))


if __name__ == "__main__":
    main()
