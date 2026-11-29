"""Build or send the independent 11:55 backend email."""
from datetime import date, datetime, time
from email import policy
from hashlib import sha256
import json

from core.config import get_config
from core.local_state import read_json, write_json
from core.logger import get_logger
from workflows.market.send_close_digest import MAX_MESSAGE_BYTES, _root, deliver_prepared, minimum_score, write_prepared
from skills.trend.intraday_digest import report_followup, render
from skills.trend.midday_charts import prepare_charts
from skills.trend.intraday_followup import same_intraday_source
from tools.kline.calendar import is_trading_day
from tools.market.refresh_clock import SHANGHAI, market_time
from tools.market.trend_data import intraday_report
from tools.notifications.email import MailNotConfigured, SmtpSettings, address, message

SEND_TIME = time(11, 55)
RETRY_UNTIL = time(13, 30)
logger = get_logger(__name__)


class PreviousSnapshotUnavailable(ValueError):
    """The prior close named by the published midday report cannot be verified."""


def _morning_report(day, *, preview=False):
    run_id = f"{day}_1130"
    report = intraday_report(run_id)
    if (not report or report.get("historical_replay") or report.get("run_id") != run_id
            or report.get("as_of") != f"{day} 11:30:00"):
        return None
    daily = str(report.get("daily_as_of") or "").replace("T", " ")
    if daily[11:19] != "15:00:00" or daily[:10] >= str(day):
        return None
    if not preview and (not isinstance(report.get("follow_up"), list)
                        or report.get("followup_status", "complete") != "complete"):
        return None
    try:
        opening = intraday_report(f"{day}_1030")
    except (OSError, ValueError) as error:
        logger.warning("10:30 快照无法核验: %s", type(error).__name__)
        opening = None
    if (opening and opening.get("run_id") == f"{day}_1030" and opening.get("as_of") == f"{day} 10:30:00"
            and same_intraday_source(opening, report) and (preview or isinstance(opening.get("follow_up"), list))):
        return {**report, "opening_follow_up": report_followup(opening)}
    return report


def _serialize(report, recipient, sender, *, preview=False):
    minimum = minimum_score()
    previous, charts, issue = prepare_charts(report, minimum)
    if issue and not preview:
        raise PreviousSnapshotUnavailable(issue)
    html, text, csv, counts = render(report, previous_minimum=minimum, previous=previous, charts=charts, previous_issue=issue)
    subject = (f"{'[预览] ' if preview else ''}午间60F观察｜{report['as_of'][:10]} · "
               f"{counts['new']} 只新达标 · 高分候选走势")
    key = sha256(f"{recipient}|{report['run_id']}".encode()).hexdigest()[:24]
    message_id = f"<afr.midday.{key}@{sender.split('@')[1]}>"
    images = {item["cid"]: item["png"] for item in charts.values() if "cid" in item}
    msg = message(sender, recipient, subject, text, html, images, message_id, csv=csv)
    return html, msg.as_bytes(policy=policy.SMTP), message_id, counts, images


def deliver_midday_once(now=None, *, deadline_notice=False):
    now = market_time(now)
    day, clock = now.date(), now.time()
    if not is_trading_day(day) or clock < SEND_TIME or (clock > RETRY_UNTIL and not deadline_notice):
        return {"status": "not_due"}
    recipient = address(get_config().env("MARKET_DIGEST_TO", ""))
    try:
        settings = SmtpSettings.load()
    except MailNotConfigured as error:
        return {"status": "blocked", "reason": str(error)}
    profile = sha256(recipient.encode()).hexdigest()[:16]
    folder = _root() / "midday" / day.isoformat() / profile

    def prepare(state, output):
        missing = f"{day} 11:30 的盘中快照及历史跟踪尚未全部就绪"
        try:
            report = _morning_report(day)
            if report:
                missing = f"{report['daily_as_of'][:16]} 的来源看板快照待核验"
                html, payload, message_id, counts, images = _serialize(report, recipient, settings.sender)
        except PreviousSnapshotUnavailable:
            report = None
        except (OSError, ValueError) as error:
            logger.warning("11:30 快照无法核验: %s", type(error).__name__)
            missing = f"{day} 11:30 的数据无法核验"
            report = None
        if not report:
            if not deadline_notice or clock < RETRY_UNTIL:
                return {"status": "waiting_data", "target": f"{day} 11:30", "reason": missing}
            subject = f"Alpha Finance Radar | {day} | 午间行情更新延迟"
            text = f"{missing}，本期暂无完整的午间清单。"
            html = (f'<html lang="zh-CN"><head><meta name="viewport" content="width=device-width, initial-scale=1">'
                    f'</head><body><h2>午间行情更新延迟</h2><p>{text}</p></body></html>')
            message_id = f"<afr.midday.delay.{day}.{profile}@{settings.sender.split('@')[1]}>"
            payload = message(settings.sender, recipient, subject, text, html, {}, message_id).as_bytes(policy=policy.SMTP)
            counts, images = {}, {}
        if len(payload) > MAX_MESSAGE_BYTES:
            return {"status": "blocked", "reason": "午间邮件超过8MiB", "message_bytes": len(payload), "counts": counts,
                    "chart_count": len(images), "png_bytes": sum(map(len, images.values()))}
        parts = write_prepared(output, html, payload, message_id, images)
        return {"status": "prepared", "snapshot_run_id": report["run_id"] if report else None,
                "as_of": report["as_of"] if report else None, "delay_notice": not report,
                "count": counts.get("new", 0), "parts": parts, "counts": counts}

    result = deliver_prepared(folder, recipient, settings, prepare)
    if result["status"] == "sent":
        receipt = read_json(folder / "delivery.json", strict=True)
        result.update(counts=receipt.get("counts", {}), delay_notice=receipt.get("delay_notice", False))
    return result


def preview(day=None):
    day = day or datetime.now(SHANGHAI).date()
    report = _morning_report(day, preview=True)
    if not report:
        raise ValueError(f"{day} 11:30 尚无已发布扫描")
    folder = _root() / "midday" / "preview" / day.isoformat()
    html, payload, message_id, counts, images = _serialize(report, "preview@example.invalid", "radar@example.invalid", preview=True)
    write_prepared(folder, html, payload, message_id, images)
    result = {"status": "preview", "sent": False, "snapshot_run_id": report["run_id"], "as_of": report["as_of"],
              **counts, "chart_count": len(images), "message_bytes": len(payload),
              "source_snapshot_run_id": report.get("source_snapshot_run_id"),
              "html": str(folder / "part-01.html"), "eml": str(folder / "part-01.eml")}
    write_json(folder / "manifest.json", result)
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="生成午间60F邮件本地预览")
    parser.add_argument("--day", type=date.fromisoformat)
    print(json.dumps(preview(parser.parse_args().day), ensure_ascii=False))
