"""Replay v1.5 from native candles and compare with the audited v1.4 account."""

import argparse
from datetime import date
from functools import partial
from math import isclose, isfinite
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from skills.quant.progressive_exit import ProgressiveExit
from tools.market.backtest_data import publish_run
from workflows.market.rebuild_history import capture_day
from workflows.quant.inputs.v4_context import load_v4_context
from workflows.quant.inputs.v4_features import prepare as prepare_features
from workflows.quant.inputs.v4_native_events import bank_directory, prepare_native
from workflows.quant.studies.hourly_drawdown import run as audit_drawdown
from workflows.quant.studies.hourly_participation import account
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.resonance_swing_exit import guarded_context, prepare
from workflows.quant.studies.v4_benchmark_chart import comparison
from workflows.quant.studies.v4_exit_windows import exit_terms
from workflows.quant.studies.v4_portfolio_audit import run as audit_ledger
from workflows.quant.studies.volume_trend_30f import PLAN


VERSION = "v1.5"
EXECUTION = "proportional-runner-risk8-1"
MAX_RISK = 8.0
FOLDER = "entry_distance_v1_5"
logger = get_logger(__name__)


def run(panel, reference, workers, *, prepared=False):
    control = reference / "runner_allocation"
    name = "shared_runner_full.json"
    original = control / name
    receipt = read_json(control / "ledger_audit.json", strict=True)[name]
    inputs = read_json(control / "results.json", strict=True)["inputs"]
    for path, checksum in (
        (original, receipt["report_sha256"]),
        (panel / "manifest.json", inputs["panel"]),
        (reference / "inputs.json", inputs["reference"]),
        (reference / "sector_gap/summary.json", inputs["breadth"]),
    ):
        if digest(path) != checksum:
            raise ValueError(f"Frozen comparison input changed: {path.name}")
    cap = MAX_RISK
    if not prepared:
        prepare_features(panel, workers=workers, max_entry_risk_pct=cap)
        prepare_native(panel, workers=workers, max_entry_risk_pct=cap)
    native, features = bank_directory(panel, cap)
    output = reference / FOLDER
    policy_ctx, _ = exit_terms(load_v4_context(panel), "keep_tail", PLAN, max_entry_risk_pct=cap)
    policy_ctx, paused = guarded_context(reference, reference / "sector_gap", policy_ctx)
    capture = partial(capture_day, folder=output / "screens", paused_days=set(paused[paused].index),
                      policies=policy_ctx.policies)
    logger.info("Rebuilding v1.5 daily screens for %d trading sessions", len(policy_ctx.clock))
    stocks, ctx, eligible = prepare(panel, reference, hourly_rotation=True, max_entry_risk_pct=cap,
                                    inspect_portfolio=capture)
    ctx, plan = exit_terms(ctx, "keep_tail", PLAN, max_entry_risk_pct=cap)
    ctx, _ = guarded_context(reference, reference / "sector_gap", ctx)
    rule = ProgressiveExit(**read_json(original, strict=True)["swing_exit"])
    market = pd.read_pickle(panel / "context.pkl")["market"]
    logger.info("Matching the v1.5 portfolio for %d stocks with qualified orders", len(stocks))
    report, metrics = account(stocks, ctx, eligible, plan, rule, market, share_budget=True)
    report.update(strategy_version=VERSION, execution_version=EXECUTION)
    path = output / "v1_5_full.json"
    write_json(path, report)
    logger.info("Auditing v1.5 cash, fills and hourly drawdown")
    audit_ledger(panel, [path])
    audit_drawdown(panel, output)
    hourly = read_json(output / "hourly_drawdown.json", strict=True)[path.name]
    write_json(output / "results.json", {
        "inputs": inputs, "control_sha256": receipt["report_sha256"],
        "features_sha256": digest(features / "complete.json"),
        "native_sha256": digest(native / "complete.json"),
        "limits_sha256": digest(panel / "limits/manifest.json"),
        "v1_4_net_pct": receipt["verified_net_pct"], "v1_5": metrics,
        "v1_5_hourly_drawdown_pct": hourly["drawdown_pct"],
    })
    return output


def checked_extension(folder, through, original, base_ledger, *, filename="v1_5_full.json",
                      release=(VERSION, EXECUTION)):
    path = folder / f"tail_to_{through}" / filename
    report = read_json(path, strict=True)
    ledger = read_json(path.parent / "ledger_audit.json", strict=True)[path.name]
    receipt = read_json(path.parent / "results.json", strict=True)
    hourly = read_json(path.parent / "hourly_drawdown.json", strict=True)[path.name]["drawdown_pct"]
    equity, prefix = report["equity"], original["equity"]
    if (digest(path) != ledger["report_sha256"] or receipt["base_report_sha256"] != base_ledger["report_sha256"]
            or (report["strategy_version"], report["execution_version"]) != release
            or equity[-1]["date"] != str(through) or len(equity) <= len(prefix) or len(equity) != ledger["sessions"]
            or report["trades"][:len(original["trades"])] != original["trades"]):
        raise ValueError("The extended account does not continue its audited base")
    for before, after in zip(prefix, equity[:len(prefix)], strict=True):
        if (any(after.get(k) != v for k, v in before.items() if k != "benchmarks") or
                not isclose(before["benchmarks"]["000300.SH"], after["benchmarks"]["000300.SH"], abs_tol=1e-10)):
            raise ValueError(f"Extension changed the audited account on {before['date']}")
    benchmark = 100 * (equity[-1]["benchmarks"]["000300.SH"] - 1)
    net = 100 * (equity[-1]["equity"] / report["config"]["base"]["initial_cash"] - 1)
    if (not isclose(hourly, receipt["hourly_drawdown_pct"], abs_tol=1e-8) or
            not isclose(benchmark, receipt["benchmark_pct"], abs_tol=1e-8) or
            any(not isclose(net, v, abs_tol=1e-8) for v in (
                receipt["verified_net_pct"], ledger["verified_net_pct"], report["metrics"]["total_return_pct"]))):
        raise ValueError("The extended portfolio and benchmark disagree with the receipt")
    return report, ledger, benchmark, receipt["guard_seed"], hourly


def publish_verified(panel, reference, *, through=None):
    get_config()
    output = reference / FOLDER
    path = output / "v1_5_full.json"
    ledger = read_json(output / "ledger_audit.json", strict=True)[path.name]
    summary = read_json(output / "results.json", strict=True)
    report = read_json(path, strict=True)
    version, execution = report["strategy_version"], report["execution_version"]
    bank_receipts = (("features", summary["features_sha256"]), ("native_events", summary["native_sha256"]))
    if ((version, execution) != (VERSION, EXECUTION) or
            digest(path) != ledger["report_sha256"] or
            digest(panel / "manifest.json") != summary["inputs"]["panel"] or
            digest(panel / "limits/manifest.json") != summary["limits_sha256"] or
            any(not any(digest(p) == expected for p in (panel / group).glob("*/complete.json"))
                for group, expected in bank_receipts) or
            digest(reference / "sector_gap/summary.json") != summary["inputs"]["breadth"] or
            digest(panel / "context.pkl") != read_json(panel / "manifest.json", strict=True)["context"]["sha256"]):
        raise ValueError("Unverified release, portfolio or benchmark")
    curve = comparison(report, pd.read_pickle(panel / "context.pkl")["market"])
    last = curve.iloc[-1]
    if abs(last.strategy - ledger["verified_net_pct"]) > 1e-8:
        raise ValueError("Benchmark series and audited ledger disagree")
    for row, value in zip(report["equity"], curve.hs300, strict=True):
        row["benchmarks"] = {"000300.SH": 1 + value / 100}
    observations = read_json(reference / "sector_gap/summary.json", strict=True)["daily"][-10:]
    recent = {item["date"]: item["day"]["advance"] for item in observations}
    hourly = read_json(output / "hourly_drawdown.json", strict=True)[path.name]["drawdown_pct"]
    if abs(hourly - summary["v1_5_hourly_drawdown_pct"]) > 1e-8:
        raise ValueError("Hourly drawdown differs from the audited account")
    benchmark = last.hs300
    if through:
        report, ledger, benchmark, recent, hourly = checked_extension(output, through, report, ledger)
    return publish_account(report, ledger, benchmark, recent, hourly)


def publish_account(report, ledger, benchmark, recent, hourly, **diagnostics):
    if (list(recent) != [r["date"] for r in report["equity"][-10:]]
            or not all(isfinite(v) and 0 <= v <= 1 for v in recent.values())):
        raise ValueError("Incomplete market protection history")
    execution = report["execution_version"]
    suite = str(uuid5(NAMESPACE_URL, execution + ledger["report_sha256"]))
    run_id = str(uuid5(NAMESPACE_URL, suite + "/combined"))
    publish_run(dict(report, run_id=run_id, suite_id=suite, timeframe="60F", strategy_id="dual_volume_release",
                     universe_mode="combined", start=report["equity"][0]["date"], end=report["equity"][-1]["date"],
                     guard_seed=recent, diagnostics=dict(
                         group_label="沪深合并", allocation_revision=execution, benchmark_pct=benchmark,
                         excess_pp=ledger["verified_net_pct"] - benchmark, proposals=report["execution_audit"]["signals"],
                         reservations=sum(r["probes"] for r in report["reservations"]), hourly_drawdown_pct=hourly,
                         entry_risk_by_family=ledger["entry_risk_by_family"],
                         input_source="按当日有效行业及名称筛选，固定期末股票池样本内回放，存在存续偏差。",
                         **diagnostics)))
    return run_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--workers", default=2, type=int)
    parser.add_argument("--prepared", action="store_true", help="Use the completed v1.5 feature and order banks.")
    parser.add_argument("--publish-verified", action="store_true", help="Publish the existing audited account.")
    parser.add_argument("--through", type=date.fromisoformat, help="Publish a verified continuation ending on this date.")
    args = parser.parse_args()
    if args.through and not args.publish_verified:
        parser.error("--through requires --publish-verified")
    with file_lock(args.reference / FOLDER / "replay.lock") as acquired:
        if not acquired:
            raise RuntimeError("The v1.5 replay is already running")
        print(publish_verified(args.panel, args.reference, through=args.through) if args.publish_verified else
              run(args.panel, args.reference, args.workers, prepared=args.prepared))
