"""Publish the verified v1.6 support-priority account with its CSI 300 comparison."""

import argparse
from copy import deepcopy
from math import isclose, isfinite
from pathlib import Path

import pandas as pd

from core.config import get_config
from core.local_state import file_lock, read_json
from tools.market.backtest_data import load_run
from workflows.quant.studies.entry_distance_replay import checked_extension, publish_account
from workflows.quant.studies.entry_distance_tail import extend_verified_cash
from workflows.quant.studies.provenance import digest
from workflows.quant.studies.v4_benchmark_chart import comparison


VERSION = "v1.6"
EXECUTION = "support-priority-20-1"
NAME = "support_first_20_full.json"


def audited_account(path):
    ledger = read_json(path.parent / "ledger_audit.json", strict=True)[path.name]
    hourly = read_json(path.parent / "hourly_drawdown.json", strict=True)[path.name]
    if digest(path) != ledger["report_sha256"] or hourly["stale_position_marks"] != 0:
        raise ValueError(f"Account or hourly marks failed verification: {path.name}")
    report = read_json(path, strict=True)
    metrics = report["metrics"]
    if (len(report["equity"]) != ledger["sessions"] or len(report["trades"]) != metrics["closed_trades"]
            or metrics["buy_fills"] + metrics["sell_fills"] != ledger["fills"]
            or not isclose(metrics["total_return_pct"], ledger["verified_net_pct"], abs_tol=1e-8)
            or not isclose(metrics["ending_equity"], ledger["ending_nav"], abs_tol=.01)
            or not isclose(metrics["total_fees"], sum(
                fill["fee"] for pos in report["trades"] + report["open_positions"] for fill in pos["fills"]
            ), abs_tol=.01)):
        raise ValueError(f"Account and independent ledger disagree: {path.name}")
    return report, ledger, hourly["drawdown_pct"]


def validate_target(net, benchmark, daily, hourly):
    if (not all(isfinite(v) for v in (net, benchmark, daily, hourly))
            or net < 10 or net - benchmark < 5 or min(daily, hourly) < 0 or max(daily, hourly) > 3.5):
        raise ValueError("Combined account failed its return or drawdown target")


def verify_configuration(report, prior):
    config = deepcopy(prior["config"])
    config["base"]["position_weight"] = .2
    if (report["config"] != config or config["base"]["max_entry_risk_pct"] != 8
            or config["base"]["risk_budget_pct"] != .35
            or report["swing_exit"] != dict(prior["swing_exit"], name_cap=.2, early_add=False)
            or report["execution_audit"]["signals"] != prior["execution_audit"]["signals"]):
        raise ValueError("Incorrect support-priority release configuration")


def sensitivities(folder):
    summary = read_json(folder / "results.json", strict=True)
    result = {}
    for name in ("double_slippage", "fresh_july"):
        _, ledger, hourly = audited_account(folder / (name + "_full.json"))
        if (not isclose(ledger["verified_net_pct"], summary[name]["net"], abs_tol=1e-8)
                or not isclose(hourly, summary[name]["hourly_drawdown_pct"], abs_tol=1e-8)):
            raise ValueError(f"Stress results disagree with independent checks: {name}")
        result[name + "_net_pct"] = ledger["verified_net_pct"]
    return result


def publish_verified(panel, reference, *, through=None):
    get_config()
    folder = reference / "support_priority"
    path = folder / NAME
    report, ledger, hourly = audited_account(path)
    prior = reference / "entry_distance_v1_5"
    prior_report, _, _ = audited_account(prior / "v1_5_full.json")
    verify_configuration(report, prior_report)
    receipt = read_json(prior / "results.json", strict=True)
    manifest = read_json(panel / "manifest.json", strict=True)
    if (digest(panel / "manifest.json") != receipt["inputs"]["panel"]
            or digest(panel / "context.pkl") != manifest["context"]["sha256"]
            or digest(reference / "sector_gap/summary.json") != receipt["inputs"]["breadth"]):
        raise ValueError("Incorrect frozen release inputs")
    report.update(strategy_version=VERSION, execution_version=EXECUTION)
    summary = read_json(folder / "results.json", strict=True)["support_first_20"]
    curve = comparison(report, pd.read_pickle(panel / "context.pkl")["market"])
    benchmark = float(curve.hs300.iloc[-1])
    for row, value in zip(report["equity"], curve.hs300, strict=True):
        row["benchmarks"] = {"000300.SH": 1 + value / 100}
    if not all(isclose(v, expected, abs_tol=1e-8) for v, expected in (
            (benchmark, summary["benchmark"]), (ledger["verified_net_pct"], summary["net"]),
            (curve.strategy.iloc[-1], ledger["verified_net_pct"]), (hourly, summary["hourly_drawdown"]))):
        raise ValueError("Account differs from the strategy comparison")
    recent = {row["date"]: row["day"]["advance"]
              for row in read_json(reference / "sector_gap/summary.json", strict=True)["daily"][-10:]}
    if through:
        source = read_json(prior / f"tail_to_{through}/results.json", strict=True)
        extension = folder / f"tail_to_{through}"
        if not (extension / "results.json").exists():
            extend_verified_cash(path, deepcopy(report), ledger, prior / "screens", through,
                                 panel=panel, source_sessions=source["source_sessions"])
        tail = read_json(extension / "results.json", strict=True)
        if any(tail[k] != source[k] for k in ("source_sessions", "guard_seed", "csi300_closes")):
            raise ValueError("Forward evidence differs from the independently archived market")
        base_ledger = ledger
        report, ledger, benchmark, recent, hourly = checked_extension(
            folder, through, report, ledger, filename=NAME, release=(VERSION, EXECUTION))
        audited_account(extension / NAME)
        if (tail["report_sha256"] != ledger["report_sha256"] or base_ledger["fills"] != ledger["fills"]
                or not isclose(base_ledger["ending_nav"], ledger["ending_nav"], abs_tol=.01)
                or not isclose(source["benchmark_pct"], benchmark, abs_tol=1e-8)):
            raise ValueError("Cash-only extension changed portfolio or benchmark")
    validate_target(ledger["verified_net_pct"], benchmark, report["metrics"]["max_drawdown_pct"], hourly)
    sensitivity = sensitivities(reference / "entry_cost_stress")
    run_id = publish_account(report, ledger, benchmark, recent, hourly,
                             quarterly_returns_pct=summary["quarters"], **sensitivity)
    stored = load_run(run_id, limit=len(report["trades"]) + 1)
    if (not stored or stored["strategy_version"] != VERSION or stored["execution_version"] != EXECUTION
            or stored["metrics"] != report["metrics"] or stored["equity"] != report["equity"]
            or stored["trades"] != report["trades"] or stored["guard_seed"] != recent
            or any(stored["diagnostics"].get(key) != value for key, value in sensitivity.items())):
        raise ValueError("Stored account differs from the audited report")
    return run_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--through")
    args = parser.parse_args()
    with file_lock(args.reference / "support_priority/publish.lock") as acquired:
        if not acquired:
            raise RuntimeError("The v1.6 publication is already running")
        print(publish_verified(args.panel, args.reference, through=args.through))
