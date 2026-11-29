"""Read-only quant application service; simulations stay in offline jobs."""

from tools.market.backtest_data import list_runs, load_run
from skills.quant.resonance_allocation import CAMPAIGN_WEIGHT_LIMIT, SUPPORT_PRIORITY_PCT
from skills.trend import family_risk_limit
from skills.trend.resonance import EXECUTION, MAX_ENTRY_RISK_PCT, RELEASE


RETURN_TARGET = {"minimum_net_pct": 8, "minimum_excess_pp": 5}
RUNNER_TARGET = {"minimum_net_pct": 12, "minimum_excess_pp": 5, "maximum_drawdown_pct": 3.5}
CURRENT_TARGET = {**RUNNER_TARGET, "minimum_net_pct": 10}


def return_target(net_pct, benchmark_pct):
    if net_pct is None or benchmark_pct is None:
        return None
    return {**RETURN_TARGET, "met": net_pct >= RETURN_TARGET["minimum_net_pct"]
            and net_pct - benchmark_pct >= RETURN_TARGET["minimum_excess_pp"]}


def strategies():
    return [{"id": "dual_volume_release", "name": "60F 双形态", "version": RELEASE, "timeframes": ["60F"],
             "allocation_revision": EXECUTION, "max_entry_risk_pct": MAX_ENTRY_RISK_PCT,
             "position_weight": CAMPAIGN_WEIGHT_LIMIT, "support_priority_pct": SUPPORT_PRIORITY_PCT,
             "family_max_entry_risk_pct": {f: family_risk_limit(MAX_ENTRY_RISK_PCT, f)
                                           for f in ("trend_pullback", "base_rebound")},
             "return_target": dict(CURRENT_TARGET)}]


def results(limit=50):
    return list_runs(limit, strategy_id="dual_volume_release")


def result(run_id, offset=0, limit=100):
    report = load_run(run_id, offset, limit)
    if not report or report["strategy_id"] != "dual_volume_release":
        return None
    if report.get("execution_version") in {"proportional-runner-1", "proportional-runner-risk8-1", "support-priority-20-1"}:
        net = report["metrics"]["total_return_pct"]
        diagnostics = report["diagnostics"]
        target = RUNNER_TARGET if report["execution_version"] == "proportional-runner-1" else CURRENT_TARGET
        return {**report, "current_target": {**target, "met": (
            net >= target["minimum_net_pct"] and diagnostics["excess_pp"] >= target["minimum_excess_pp"]
            and max(report["metrics"]["max_drawdown_pct"], diagnostics["hourly_drawdown_pct"]) <= target["maximum_drawdown_pct"]
        )}}
    return {**report, "current_target": return_target(
        report.get("metrics", {}).get("total_return_pct"),
        report.get("diagnostics", {}).get("benchmark_pct"),
    )}
