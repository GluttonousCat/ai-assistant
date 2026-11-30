"""Layout parsing of a report PDF ahead of analysis: programs read the file, the vision model only fills what has no text layer."""

import json
import os
from pathlib import Path

from core.logger import get_logger
from core.observability import task_progress
from core.offpeak import OffPeakEnded
from tools.finance import report_analysis, report_parse, report_text
from tools.pdf.parse import PAGE_MARK, PARSE_VERSION, Parsed

logger = get_logger(__name__)
# What a reader answers when its image carries no text.
_BLANK = {"", "无", "none", "no text content", "(空白)"}


def parse_report(report_id) -> bool:
    """Parse the report's PDF into ordered blocks and make their text the report's body.

    False leaves the text layer and the whole-page OCR in charge: no PDF, no detector
    installed, or nothing recovered. A parse counts only once its body was saved; pages
    kept from an earlier run of the same file are not parsed again.
    """
    from tools.pdf import page_count
    from tools.pdf.layout import LayoutUnavailable, detect_image
    from tools.pdf.parse import parse_pdf

    row = report_analysis.load_report(report_id)
    path = (row or {}).get("file_path") or ""
    if not path.lower().endswith(".pdf") or not Path(path).is_file():
        return False
    file_size, page_count = os.path.getsize(path), page_count(path)
    stored = report_parse.load_parse(report_id)
    pages = kept_pages(stored, file_size)
    if ((row.get("content_text") or "").startswith(PAGE_MARK.split("{")[0])
            and len(pages) == page_count and not _missing(pages)):
        return True
    task_progress(f"研报 #{report_id} 版面解析")

    def keep(page):
        # Each page is committed as it completes, so a run cut off by the end of the window
        # resumes here; a page parsed again takes the place of the one it had.
        pages[:] = sorted([kept for kept in pages if kept["page"] != page["page"]] + [page],
                          key=lambda page: page["page"])
        report_parse.save_parse(report_id, report_parse.PARSER, PARSE_VERSION, file_size, page_count, pages,
                                _missing(pages))

    # A page with a block no reader could recover is not done: it is read again.
    done = {page["page"] for page in pages if not _missing([page])}
    try:
        parsed = parse_pdf(path, detect_image, readers=_readers(), done=done, on_page=keep)
    except LayoutUnavailable as e:
        logger.info(f"研报 #{report_id} 未做版面解析: {e}")
        return False
    except OffPeakEnded:
        raise
    except Exception:  # noqa: BLE001 the report keeps its text-layer or whole-page OCR route
        logger.exception("研报 #%s 版面解析失败", report_id)
        return False
    missing, read = _missing(pages), sum(block["source"] == "vision" for page in pages for block in page["blocks"])
    if missing > 2 and missing * 5 >= read:
        # The vision model failed through the document: its notices are not a body to analyze.
        logger.warning(f"研报 #{report_id} 版面解析有 {missing}/{read} 个识别块未读出, 本次不采用")
        return False
    text = Parsed(pages, page_count).text
    # Nothing recovered, or the report was merged away while it was being parsed.
    return bool(parsed and text.strip() and report_text.save_ocr_text(report_id, text))


def kept_pages(stored, file_size) -> list:
    """Pages an earlier run left for this very file, read by the current detector and parser logic."""
    if not stored or (stored["parser"], stored["version"], stored["file_size"]) != (
            report_parse.PARSER, PARSE_VERSION, file_size):
        return []
    pages = stored["parse_json"]
    return json.loads(pages) if isinstance(pages, str) else pages or []       # a str: stored before the column turned JSONB


def _missing(pages) -> int:
    return sum(block["missing"] for page in pages for block in page["blocks"])


def _readers() -> dict:
    """Vision readers by block kind; each takes a base64 PNG and returns its text, '' when there is none."""
    from harness.llm import get_vision_llm
    from skills.report.prompts import (
        VISION_PARSE_BLOCK_PROMPT, VISION_PARSE_FIGURE_PROMPT, VISION_PARSE_TABLE_AGAIN,
        VISION_PARSE_TABLE_PROMPT, VISION_PARSE_TEXT_PROMPT,
    )
    from tools.pdf.ocr import ocr_page_png

    vision = get_vision_llm()

    def read(prompt, blanks=_BLANK, request="转写这张图片。"):
        def reader(b64_png):
            text = ocr_page_png(b64_png, prompt, vision, request=request).strip()
            return "" if text.casefold() in blanks else text
        return reader

    def table(b64_png):
        text = read(VISION_PARSE_TABLE_PROMPT)(b64_png)
        rows = text.splitlines()
        # The model does not always separate the cells of a wide table; asked once more, it does.
        if len(rows) > 1 and sum("|" in row for row in rows) * 2 < len(rows):
            text = read(VISION_PARSE_TABLE_PROMPT, request=VISION_PARSE_TABLE_AGAIN)(b64_png) or text
        return text

    return {"page": read(VISION_PARSE_TEXT_PROMPT, set()), "text": read(VISION_PARSE_BLOCK_PROMPT),
            "table": table, "figure": read(VISION_PARSE_FIGURE_PROMPT, set())}
