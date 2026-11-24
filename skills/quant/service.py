"""Read-only quant application service; simulations stay in offline jobs."""

from tools.market.backtest_data import list_runs, load_run
from skills.trend.resonance import EXECUTION, RELEASE


RETURN_TARGET = {"minimum_net_pct": 8, "minimum_excess_pp": 5}
RUNNER_TARGET = {"minimum_net_pct": 12, "minimum_excess_pp": 5, "maximum_drawdown_pct": 3.5}


def return_target(net_pct, benchmark_pct):
    if net_pct is None or benchmark_pct is None:
        return None
    return {**RETURN_TARGET, "met": net_pct >= RETURN_TARGET["minimum_net_pct"]
            and net_pct - benchmark_pct >= RETURN_TARGET["minimum_excess_pp"]}


def strategies():
    return [{"id": "dual_volume_release", "name": "60F 双形态", "version": RELEASE, "timeframes": ["60F"],
             "allocation_revision": EXECUTION, "return_target": dict(RUNNER_TARGET)}]


def results(limit=50):
    return list_runs(limit, strategy_id="dual_volume_release")


def result(run_id, offset=0, limit=100):
    report = load_run(run_id, offset, limit)
    if not report or report["strategy_id"] != "dual_volume_release":
        return None
    if report.get("execution_version") == "proportional-runner-1":
        net = report["metrics"]["total_return_pct"]
        diagnostics = report["diagnostics"]
        return {**report, "current_target": {**RUNNER_TARGET, "met": (
            net >= RUNNER_TARGET["minimum_net_pct"] and diagnostics["excess_pp"] >= RUNNER_TARGET["minimum_excess_pp"]
            and max(report["metrics"]["max_drawdown_pct"], diagnostics["hourly_drawdown_pct"]) <= RUNNER_TARGET["maximum_drawdown_pct"]
        )}}
    return {**report, "current_target": return_target(
        report.get("metrics", {}).get("total_return_pct"),
        report.get("diagnostics", {}).get("benchmark_pct"),
    )}
