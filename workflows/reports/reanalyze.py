"""Preview or upgrade a bounded set of previously analyzed report attachments,
send back to OCR the ones that were saved without a readable body, or queue the
reports that have no structured document yet."""

import argparse
from pathlib import Path

from core.config import get_config
from core.logger import get_logger
from core.offpeak_queue import enqueue
from skills.base import SkillContext
from skills.report.extraction import ANALYSIS_VERSION, saved_analysis_version
from skills.report.skill import ReportSkill
from tools.finance import report_analysis

logger = get_logger(__name__)


def candidates(limit, before_id=None, report_id=None):
    """Return eligible older analyses and the exclusive cursor to continue from."""
    if not 1 <= limit <= 50:
        raise ValueError("limit 必须在 1 到 50 之间")
    selected = []
    cursor = before_id
    while True:
        page = report_analysis.completed_attachment_page(50, cursor, report_id)
        for row in page:
            cursor = row["report_id"]
            version = saved_analysis_version(row["analysis_json"])
            if version >= ANALYSIS_VERSION:
                continue
            if not row["has_body"] and not (row["file_path"] and Path(row["file_path"]).is_file()):
                continue
            selected.append((cursor, row["title"], version))
            if len(selected) == limit:
                return selected, None if report_id else cursor
        if report_id or len(page) < 50:
            return selected, None


def unread(limit):
    """Analyzed attachments whose PDF has no text of its own and no OCR result; OCR has to come first."""
    from tools.pdf import has_body_text
    from tools.pdf.text import extract_text_pages

    selected = []
    for row in report_analysis.extracted_attachments():
        if Path(row["file_path"]).is_file() and not has_body_text(extract_text_pages(row["file_path"])):
            selected.append((row["report_id"], row["title"]))
            if len(selected) == limit:
                break
    return selected


def unstructured(limit, before_id=None):
    """Reports whose PDF is on disk and that have no structured document yet, newest first."""
    from tools.finance import report_doc

    selected, cursor = [], before_id
    for row in report_doc.unstructured(before_id):
        cursor = row["report_id"]
        if (row["file_path"] or "").lower().endswith(".pdf") and Path(row["file_path"]).is_file():
            selected.append((row["report_id"], row["title"]))
            if len(selected) == limit:
                return selected, cursor
    return selected, None


def upgrade(report_id):
    context = ReportSkill()(SkillContext(params={
        "mode": "extract", "report_id": report_id, "upgrade_only": True,
    }))
    if context.error:
        raise RuntimeError(context.error)
    result = context.result or {}
    if report_id in result.get("processed", []):
        return "已升级"
    if report_id in result.get("skipped", []):
        return "已跳过（版本或状态已更新）"
    if report_id in result.get("queued_ocr", []):
        return "已排队，等待闲时 OCR 和接续分析"
    raise RuntimeError(result.get("summary") or "未保存新版本")


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"历史研报升级到 v{ANALYSIS_VERSION} 或排队结构化，默认只读预览")
    parser.add_argument("--limit", type=int, default=5, help="最多选择的研报篇数（1–50，默认 5）")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--before-id", type=int, help="按 ID 降序，从该 ID 之前续查")
    scope.add_argument("--report-id", type=int, help="仅预览或重试该篇历史研报")
    scope.add_argument("--unread", action="store_true",
                       help="改选正文没有可读文本却已保存分析结果的研报，先重新识别正文")
    parser.add_argument("--structure", action="store_true",
                        help="改选尚未结构化、原件在盘的研报，排队版面解析与结构化（可用 --before-id 续查）")
    parser.add_argument("--apply", action="store_true", help="逐篇提交闲时任务")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 50 or any(x is not None and x <= 0 for x in (args.report_id, args.before_id)):
        parser.error("limit 须为 1–50，ID 须为正整数")
    get_config()
    if args.structure:
        job = "report_structure"
        selected, cursor = unstructured(args.limit, args.before_id)
        selected = [(rid, title, "尚未结构化") for rid, title in selected]
    elif args.unread:
        job, cursor = "report_ocr", None
        selected = [(rid, title, "正文不可读") for rid, title in unread(args.limit)]
    else:
        job = "report_upgrade"
        selected, cursor = candidates(args.limit, args.before_id, args.report_id)
        selected = [(rid, title, f"{'早期版本' if not version else f'v{version}'} → v{ANALYSIS_VERSION}")
                    for rid, title, version in selected]
    print(f"{'执行' if args.apply else '只读预览'} {job} · 候选 {len(selected)} 篇")
    failed = []
    for rid, title, note in selected:
        print(f"#{rid} · {note} · {title}", flush=True)
        if args.apply:
            try:
                enqueue(job, report_id=rid)
                print(f"#{rid} 已排队", flush=True)
            except Exception as exc:
                logger.exception("历史研报 #%s 提交失败", rid)
                retry = "--structure" if args.structure else "--unread" if args.unread else f"--report-id {rid}"
                print(f"#{rid} 提交失败 · {exc} · 可用 {retry} --apply 重试", flush=True)
                failed.append(rid)
    if cursor:
        print(f"继续向前查询使用 --before-id {cursor}")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
