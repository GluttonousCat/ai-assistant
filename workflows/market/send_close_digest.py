"""Preview or deliver the daily visual trend email from a pinned local snapshot.

Scheduled entry: python -m workflows.market.send_close_digest --send --wait
Delivery is never inferred from rendering a preview or from a successful login.
"""
from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, time as day_time
from email import policy
from email.parser import BytesParser
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import smtplib
import time

from core.config import get_config
from core.local_state import file_lock, read_json, write_json
from core.logger import get_logger
from skills.trend.digest import (
    DEFAULT_EMAIL_MIN_SCORE, IncompleteChart, delay_summary, export_csv, opportunity,
    render_html, score_threshold, select_stocks, stock_cards,
)
from skills.trend.screen_version import screen_version_label
from tools.kline.calendar import is_trading_day
from tools.market.refresh_clock import SHANGHAI, market_time
from tools.market.refresh_state import read_state as market_state
from tools.market.trend_data import load_dashboard, scan_cutoffs
from tools.notifications.email import SmtpSettings, MailNotConfigured, DeliveryUncertain, address, message, send

logger = get_logger(__name__)
MAX_MESSAGE_BYTES = 8 * 1024 * 1024


def minimum_score():
    cfg = get_config()
    minimum = float(cfg.env("MARKET_DIGEST_MIN_SCORE", cfg.get("email_digest.min_score", DEFAULT_EMAIL_MIN_SCORE)))
    if not 0 <= minimum <= 100:
        raise ValueError("邮件评分门槛必须为0~100")
    return minimum


def options(*, preview=False):
    cfg = get_config()
    observations = str(cfg.env("MARKET_DIGEST_OBSERVATIONS", cfg.get("email_digest.observations", True))).lower() in ("true", "1", "yes")
    recipient = "preview@example.invalid" if preview else address(cfg.env("MARKET_DIGEST_TO", ""))
    return recipient, minimum_score(), observations


def _root():
    root = Path(get_config().root_dir)
    plot_cache = root / "output" / "tmp" / "matplotlib"
    plot_cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MPLCONFIGDIR", str(plot_cache))
    return root / "output" / "market" / "email_digest"


def _profile(recipient, minimum, observations):
    return sha256(f"{recipient}|{minimum}|{observations}".encode()).hexdigest()[:16]


def _delivery_folder(day_root, recipient, minimum, observations):
    """Reuse an existing frozen delivery, including receipts from before score changes."""
    canonical = day_root / sha256(recipient.encode()).hexdigest()[:16]
    legacy = day_root / _profile(recipient, minimum, observations)
    for folder in (canonical, legacy):
        if any((folder / receipt).exists() for receipt in ("delivery.json", "delay.json")):
            return folder
    for state_path in sorted([*day_root.glob("*/delivery.json"), *day_root.glob("*/delay.json")]):
        kind = "delay" if state_path.name == "delay.json" else "report"
        eml = state_path.parent / kind / "part-01.eml"
        if eml.is_file():
            headers = bytearray()
            with eml.open("rb") as stream:
                for line in stream:
                    if not line.strip():
                        break
                    headers.extend(line)
            if str(BytesParser(policy=policy.default).parsebytes(headers)["To"]) == recipient:
                return state_path.parent
    return canonical


def _mail_file(folder, filename):
    if not isinstance(filename, str) or not re.fullmatch(r"part-\d{2,}\.eml", filename):
        raise ValueError("发送记录中的信件文件名无效")
    return folder / filename


def missing_close_inputs(snapshot, target, status, bounds):
    target = target.isoformat()
    close = f"{target} 15:00:00"
    def stamp(value):
        return str(value or "").replace("T", " ")[:19]
    frames = (snapshot or {}).get("metadata", {}).get("timeframes", {})
    checks = {
        "日 K": stamp(bounds.get("daily_end"))[:10] >= target and stamp(frames.get("1D", {}).get("as_of")) == close,
        "60F": stamp(bounds.get("bar_end")) >= close and stamp(frames.get("60F", {}).get("as_of")) == close,
        "复权因子": stamp(bounds.get("factor_date"))[:10] >= target,
        "正式看板快照": snapshot and stamp(snapshot["as_of"]) == close and status.get("status") == "complete"
                      and status.get("target") == target and (status.get("snapshot") or {}).get("run_id") == snapshot["run_id"],
    }
    return [label for label, present in checks.items() if not present]


def ready(snapshot, target, status, bounds):
    return not missing_close_inputs(snapshot, target, status, bounds)


class DigestTooLarge(ValueError):
    """Do not turn one daily digest into several messages or omit candidates."""


def _message(snapshot, cards, images, report_day, minimum, recipient, sender, *, preview=False, delayed=False, observations=True, test=False, missing=()):
    html = render_html(snapshot, cards, report_day, minimum, preview=preview, delayed=delayed, test=test, missing=missing)
    profile = _profile(recipient, minimum, observations)
    kind = "test" if test else "delay" if delayed else "digest"
    run = snapshot["run_id"] if snapshot else "none"
    message_id = f"<afr.{kind}.{report_day}.{profile}.{run}.1@{sender.split('@')[1]}>"
    subject = ("[测试] " if test else "[预览] " if preview else "") + f"Alpha Finance Radar | {report_day} | "
    threshold = score_threshold((snapshot or {}).get("metadata", {}).get("config", {}), minimum)
    subject_threshold = threshold.replace(" ", "")
    subject += "行情更新延迟" if delayed else f"盘后 · {subject_threshold}分候选 {len(cards)}只"
    text = f"{subject}\n数据截止: {snapshot['as_of'] if snapshot else '暂无'}（上海时间）\n"
    if snapshot and not delayed:
        text += f"筛选策略 {screen_version_label(snapshot.get('version'))}\n"
    if delayed:
        text += delay_summary(report_day, missing) + "\n"
    elif not cards:
        text += "本期没有符合评分门槛的候选。\n"
    else:
        text += f"盘后评分 {threshold}/100。\n"
    last_group = None
    for card in cards:
        row = card["row"]
        group = "已满足入场条件" if row.get("eligible") else "观察候选"
        if group != last_group:
            text += f"\n{group}\n"
            last_group = group
        text += (f"\n{row['name']} {row['ts_code']} · {row.get('board') or '板别待核验'} · "
                 f"申万二级 {card.get('industry_l2') or '待核验'} · {row['score']}/100 · {opportunity(row)[0]} · {row['state']}\n")
        text += "\n".join(f"{title}　{content}" for title, content in card["notes"].items()) + "\n"
    msg = message(sender, recipient, subject, text, html, images,
                  message_id, csv=export_csv([c["row"] for c in cards]) if not delayed else None)
    payload = msg.as_bytes(policy=policy.SMTP)
    if len(payload) > MAX_MESSAGE_BYTES:
        image_bytes = sum(map(len, images.values()))
        raise DigestTooLarge(f"整封日报超过8MiB上限，未拆分、未发送。EML {len(payload)} 字节，"
                             f"含 {len(images)} 张原始 PNG 共 {image_bytes} 字节，HTML {len(html.encode('utf-8'))} 字节")
    return html, payload, message_id


def _prepare(folder, snapshot, cards, report_day, minimum, recipient, sender, preview=False, delayed=False, observations=True, test=False, missing=()):
    images = {chart["cid"]: chart["png"] for card in cards for chart in card["charts"].values()}
    html, payload, message_id = _message(
        snapshot, cards, images, report_day, minimum, recipient, sender,
        preview=preview, delayed=delayed, observations=observations, test=test, missing=missing,
    )
    return write_prepared(folder, html, payload, message_id, images)


def write_prepared(folder, html, payload, message_id, images):
    folder.mkdir(parents=True, exist_ok=True)
    browser_html = html
    for cid, png in images.items():
        inline_image = base64.b64encode(png).decode("ascii")
        browser_html = browser_html.replace(f'src="cid:{cid}"', f'src="data:image/png;base64,{inline_image}"')
        (folder / f"{cid.split('.', 1)[0]}.png").write_bytes(png)
    (folder / "part-01.html").write_text(browser_html, encoding="utf-8")
    filename = "part-01.eml"
    (folder / filename).write_bytes(payload)
    return [{"file": filename, "status": "prepared", "message_id": message_id}]


def preview():
    recipient, minimum, observations = options(preview=True)
    snapshot = load_dashboard()
    if not snapshot:
        raise ValueError("尚无已发布快照")
    folder = _root() / "preview" / snapshot["run_id"]
    rows = select_stocks(snapshot, minimum, observations)
    cards = stock_cards(snapshot, rows)
    files = _prepare(folder, snapshot, cards, date.fromisoformat(str(snapshot["as_of"])[:10]), minimum, recipient,
                     "radar@example.invalid", preview=True, observations=observations)
    result = {"status": "preview", "sent": False, "count": len(rows), "as_of": snapshot["as_of"],
              "snapshot_run_id": snapshot["run_id"], "parts": len(files), "html": str(folder / "part-01.html"),
              "eml": str(folder / "part-01.eml")}
    write_json(folder / "manifest.json", result)
    return result


def deliver_once(now=None, *, delay_notice=False, test=False, retry_uncertain_test=False):
    if retry_uncertain_test and not test:
        raise ValueError("仅允许在用户核对未收到后显式重试测试邮件")
    now = market_time(now)
    if not test and not is_trading_day(now.date()):
        return {"status": "not_due"}
    if not test and now.time().replace(tzinfo=None) < day_time(18):
        return {"status": "not_due", "next": str(now.date())+" 18:00 Asia/Shanghai"}
    recipient, minimum, observations = options()
    try:
        settings = SmtpSettings.load()
    except MailNotConfigured as error:
        return {"status": "blocked", "reason": str(error)}
    report_day = now.date()
    day_root = (_root() / "test" if test else _root()) / str(report_day)
    root = _delivery_folder(day_root, recipient, minimum, observations)

    def prepare(state, folder):
        snapshot = None
        # Explicit tests use the latest published snapshot at any hour; its
        # actual cutoff is displayed. Per-stock chart validation still runs.
        try:
            snapshot = load_dashboard(state["snapshot_run_id"]) if state.get("snapshot_run_id") else load_dashboard()
            missing = [] if test else missing_close_inputs(snapshot, report_day, market_state(), scan_cutoffs(now.replace(tzinfo=None)))
        except Exception as error:
            if test:
                raise
            logger.warning("盘后数据核验失败: %s", type(error).__name__)
            missing = ["收盘数据与正式快照（核验失败）"]
        rows, cards = [], []
        if snapshot and not missing:
            rows = select_stocks(snapshot, minimum, observations)
            try:
                cards = stock_cards(snapshot, rows)
            except IncompleteChart as error:
                if test:
                    raise
                missing = [str(error)]
        if (not snapshot or missing) and not delay_notice:
            return {"status": "waiting_data", "target": str(report_day), "as_of": snapshot.get("as_of") if snapshot else None,
                    "missing": missing}
        if not missing and snapshot and delay_notice:
            return {"status": "retry", "data_ready": True, "reason": "数据刚完成，请发送正式日报"}
        try:
            parts = _prepare(folder, snapshot, cards, report_day,
                             minimum, recipient, settings.sender, delayed=delay_notice, observations=observations, test=test,
                             missing=missing)
        except DigestTooLarge as error:
            return {"status": "blocked", "reason": str(error), "count": len(rows)}
        return {"status": "prepared", "snapshot_run_id": snapshot["run_id"] if snapshot else None,
                "as_of": snapshot["as_of"] if snapshot else None, "count": len(cards), "parts": parts}

    return deliver_prepared(root, recipient, settings, prepare, delay_notice=delay_notice,
                            test=test, retry_uncertain_test=retry_uncertain_test, now=now, close_edition=not test)


def deliver_prepared(root, recipient, settings, prepare, *, delay_notice=False, test=False,
                     retry_uncertain_test=False, now=None, close_edition=False):
    with file_lock(root / "delivery.lock") as acquired:
        if not acquired:
            return {"status": "busy"}
        # Resume the frozen edition even if data readiness changed overnight or during a restart.
        if close_edition:
            if (root / "delivery.json").exists():
                delay_notice = False
            elif (root / "delay.json").exists():
                delay_notice = True
        folder = root / ("delay" if delay_notice else "report")
        state_path = root / ("delay.json" if delay_notice else "delivery.json")
        state = read_json(state_path, strict=True)
        if state.get("status") == "sent":
            result = {"status": state["status"], "already_processed": True, "count": state.get("count")}
            if delay_notice:
                result["delay_notice"] = True
            return result
        # A crash after SMTP acceptance may leave 'sending'; do not risk a duplicate.
        uncertain = state.get("status") == "uncertain" or any(
            p.get("status") in ("sending", "uncertain") for p in state.get("parts", []))
        if uncertain and not retry_uncertain_test:
            state["status"] = "uncertain"
            write_json(state_path, state)
            return {"status": "uncertain", "reason": "上次发送确认中断，请核对收件箱；未自动重发"}
        if uncertain:
            state.setdefault("uncertain_history", []).append({
                "acknowledged_not_received_at": (now or datetime.now(SHANGHAI)).isoformat(),
                "error_type": state.get("error_type"),
                "error_phase": state.get("error_phase"),
                "parts": [dict(part) for part in state["parts"]],
            })
            for part in state["parts"]:
                if part["status"] in ("sending", "uncertain"):
                    part["status"] = "retry"
            if not any(part["status"] == "sent" for part in state["parts"]):
                # The user confirmed no receipt. Keep original wire messages
                # before regenerating this test with corrected image encoding.
                archive = root / "attempt-history" / str(len(state["uncertain_history"]))
                archive.mkdir(parents=True, exist_ok=True)
                for part in state["parts"]:
                    source = _mail_file(root / "report", part["file"])
                    if source.exists():
                        (archive / source.name).write_bytes(source.read_bytes())
                state["parts"] = []
            state["status"] = "prepared"
            state.pop("error_type", None)
            state.pop("error_phase", None)
            write_json(state_path, state)
        if not state.get("parts"):
            prepared = prepare(state, folder)
            if prepared["status"] != "prepared":
                return prepared
            state = {**state, **prepared, "sender": settings.sender}
            write_json(state_path, state)
        if state["sender"] != settings.sender:
            return {"status": "blocked", "reason": "发件人已变更，请先核对已有发送记录"}
        for part in state["parts"]:
            if part["status"] == "sent":
                continue
            part["status"] = "sending"
            write_json(state_path, state)
            try:
                payload = _mail_file(folder, part["file"]).read_bytes()
                msg = BytesParser(policy=policy.default).parsebytes(payload)
                if address(str(msg["To"])) != recipient or str(msg["Message-ID"]) != part["message_id"]:
                    raise ValueError("缓存信件收件人或标识与发送记录不一致")
                send(msg, settings)
            except DeliveryUncertain as error:
                part["status"], state["status"] = "uncertain", "uncertain"
                state["error_type"] = type(error.__cause__).__name__ if error.__cause__ else type(error).__name__
                state["error_phase"] = getattr(error, "phase", "unknown")
                state["transfer"] = getattr(error, "transfer", {})
                write_json(state_path, state)
                return {"status": "uncertain", "error_type": state["error_type"],
                        "error_phase": state["error_phase"],
                        "reason": "SMTP回执中断，未自动重发，请核对收件箱"}
            except Exception as error:
                # Never copy server responses, credentials or deployment details
                # into mail status, logs, or automation replies.
                part["status"], state["status"] = "retry", "retry"
                state["error_type"] = type(error).__name__
                state["error_phase"] = getattr(error, "smtp_phase", "before_data")
                state["transfer"] = getattr(error, "smtp_transfer", {})
                state["error_chain"] = getattr(error, "smtp_error_chain", [type(error).__name__])
                write_json(state_path, state)
                logger.warning("趋势邮件发送失败: %s", type(error).__name__)
                blocked = (isinstance(error, (ValueError, smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError))
                           or isinstance(error, smtplib.SMTPResponseException) and error.smtp_code >= 500)
                return {"status": "blocked" if blocked else "retry", "error_type": type(error).__name__,
                        "error_phase": state["error_phase"], "transfer": state["transfer"], "error_chain": state["error_chain"]}
            part["status"], part["sent_at"] = "sent", datetime.now(SHANGHAI).isoformat()
            write_json(state_path, state)
        state["status"], state["sent_at"] = "sent", datetime.now(SHANGHAI).isoformat()
        write_json(state_path, state)
        return {"status": "sent", "count": state["count"], "parts": len(state["parts"]),
                "as_of": state["as_of"], "delay_notice": delay_notice, "test": test}


def _main():
    parser = argparse.ArgumentParser(description="生成或发送盘后趋势图文邮件")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send", action="store_true", help="实际发送正式日报；18点前不发")
    mode.add_argument("--test-send", action="store_true", help="显式发送测试邮件，独立记录，不占正式日报名额")
    parser.add_argument("--retry-uncertain-test", action="store_true", help="用户确认未收到后，保留旧回执记录并重试测试邮件")
    parser.add_argument("--wait", action="store_true", help="数据或网络延迟时每10分钟重试，最多等至20:00")
    args = parser.parse_args()
    if args.retry_uncertain_test and not args.test_send:
        parser.error("--retry-uncertain-test必须与--test-send一起使用")
    get_config()
    if args.test_send:
        if args.wait:
            parser.error("测试邮件不自动等待重试")
        result = deliver_once(test=True, retry_uncertain_test=args.retry_uncertain_test)
    elif not args.send:
        result = preview()
    else:
        deadline = datetime.combine(datetime.now(SHANGHAI).date(), day_time(20), SHANGHAI)
        while True:
            result = deliver_once()
            if result["status"] not in ("waiting_data", "retry", "busy") or not args.wait:
                break
            if datetime.now(SHANGHAI) >= deadline:
                if result["status"] == "waiting_data":
                    result = deliver_once(delay_notice=True)
                    if result.get("data_ready"):
                        result = deliver_once()
                break
            # Bounded sleeps keep shutdown responsive; no HTTP thread is held.
            remaining = min(600, (deadline-datetime.now(SHANGHAI)).total_seconds())
            while remaining > 0:
                step = min(30, remaining)
                time.sleep(step)
                remaining -= step
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] in ("sent", "preview", "not_due") else 2


def main():
    try:
        return _main()
    except DigestTooLarge as error:
        print(json.dumps({"status": "blocked", "reason": str(error)}, ensure_ascii=False))
        return 2
    except Exception as error:
        logger.error("趋势邮件任务失败: %s", type(error).__name__)
        print(json.dumps({"status": "error", "error_type": type(error).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
