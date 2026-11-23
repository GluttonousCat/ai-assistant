"""Join the two frozen candidate lists to the same midday chart cutoff."""
from math import isclose

from core.logger import get_logger
from skills.trend.digest import select_stocks
from skills.trend.intraday import chart_at_snapshot
from tools.market.chart_image import render_digest_chart
from tools.market.trend_data import load_dashboard

logger = get_logger(__name__)


def intraday_candidates(report, minimum):
    return sorted((r for r in report["data"] if r.get("score") is not None and float(r["score"]) >= minimum),
                  key=lambda r: (-float(r["score"]), r["ts_code"]))


def prepare_charts(report, minimum):
    current = intraday_candidates(report, minimum)
    source_id = report.get("source_snapshot_run_id")
    try:
        snapshot = load_dashboard(source_id) if source_id else None
    except Exception as error:
        logger.warning("午间来源快照读取失败: %s", type(error).__name__)
        snapshot = None
    previous, issue = [], ""
    if (snapshot and snapshot.get("run_id") == source_id
            and str(snapshot.get("as_of")).replace("T", " ")[:19] == report["daily_as_of"].replace("T", " ")[:19]):
        previous = sorted(select_stocks(snapshot, minimum), key=lambda r: (-float(r["score"]), r["ts_code"]))
        previous = [{**row, "source_version": snapshot.get("version")} for row in previous]
    else:
        issue = "上一交易日的来源快照待核验。"

    codes = {r["ts_code"]: r for r in previous}
    codes.update((r["ts_code"], r) for r in current)
    follow = {r["ts_code"]: r for r in report.get("follow_up") or []}
    current_by_code = {r["ts_code"]: r for r in current}
    charts = {}
    for code, row in codes.items():
        frozen_row = current_by_code.get(code, {})
        fallback = [bar for bar in frozen_row.get("today_bars") or []
                    if report["as_of"][:10] == str(bar.get("bar_end"))[:10]
                    and str(bar["bar_end"]).replace("T", " ")[:19] <= report["as_of"]]
        try:
            detail = chart_at_snapshot(code, report, "60F", (row.get("trend60") or {}).get("origin"))
            bars = detail.get("data") or []
            if not bars or detail.get("issue") or str(bars[-1]["bar_end"]).replace("T", " ")[:19] != report["as_of"]:
                charts[code] = {"issue": "11:30 的 60F 行情或复权因子待核验", "bars": fallback}
                continue
            frozen = (frozen_row.get("metrics") or {}).get("close")
            if frozen is None:
                frozen = follow.get(code, {}).get("close")
            if frozen is not None and not isclose(bars[-1]["close"], frozen, rel_tol=1e-6, abs_tol=.0001):
                charts[code] = {"issue": "末根收盘价与冻结快照不一致，待核验", "bars": fallback}
                continue
            charts[code] = {
                "cid": f"midday-{code.replace('.', '-')}.{report['run_id']}@afr.invalid",
                "png": render_digest_chart(detail, "60F"),
                "bars": [b for b in bars[-2:] if str(b["bar_end"])[:10] == report["as_of"][:10]],
            }
        except Exception as error:
            logger.warning("午间图表待核验 %s: %s", code, type(error).__name__)
            charts[code] = {"issue": "该期 60F 图表暂时无法核验", "bars": fallback}
    return previous, charts, issue
