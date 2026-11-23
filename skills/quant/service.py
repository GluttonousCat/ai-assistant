"""Read-only quant application service; simulations stay in offline jobs."""

from tools.market.backtest_data import list_runs, load_run


def strategies():
    return [{"id": "dual_volume_release", "name": "60F 双形态", "version": "v1.0", "timeframes": ["60F"]}]


def results(limit=50):
    return list_runs(limit, strategy_id="dual_volume_release")


def result(run_id, offset=0, limit=100):
    report = load_run(run_id, offset, limit)
    return report if report and report["strategy_id"] == "dual_volume_release" else None
