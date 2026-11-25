# -*- encoding: utf-8 -*-
"""PDF page rendering and image-based-PDF detection"""
from __future__ import annotations

import base64
from typing import Iterator, Tuple

from core.logger import get_logger
from tools.pdf.text import FITZ_LOCK, has_body_text

logger = get_logger(__name__)


def is_image_pdf(path: str, max_pages_check: int = 3) -> bool:
    """Detect whether a PDF is image-based/scanned (first few pages have no
    text of their own plus at least one image per page).

    This check is the OCR gate: if the text layer has content, go straight
    to extract_text and save the vision-call cost. A watermark repeated on
    the pages is not content. Any exception or missing library returns False
    (prefer one wasted empty extraction over misclassifying a normal PDF as
    scanned).
    """
    try:
        import fitz
    except ImportError:
        return False
    try:
        with FITZ_LOCK, fitz.open(path) as doc:
            n = min(len(doc), max_pages_check)
            if n == 0:
                return False
            if has_body_text([doc[i].get_text() for i in range(n)]):
                return False
            return all(doc[i].get_images() for i in range(n))
    except Exception:
        return False


def page_count(path: str) -> int:
    """Number of pages; 0 when the file cannot be opened."""
    try:
        import fitz
        with FITZ_LOCK, fitz.open(path) as doc:
            return len(doc)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"PDF 页数读取失败 {path}: {e}")
        return 0


def render_pages_png(path: str, max_pages: int | None = 10,
                     dpi: int = 130) -> Iterator[Tuple[int, str]]:
    """Yield (1-based page no., base64 PNG) one page at a time, so a whole
    document never sits in memory; max_pages=None covers every page. Nothing
    is yielded when the file cannot be opened or a library is missing.

    Empirical dpi: 130 is sufficient for report body-text sizes and keeps
    token cost down; raise to 200 for scanned documents.
    """
    try:
        import fitz
    except ImportError:
        logger.warning("render_pages_png 需要 PyMuPDF (fitz)")
        return
    try:
        with FITZ_LOCK, fitz.open(path) as doc:
            count = len(doc)
        for i in range(count if max_pages is None else min(count, max_pages)):
            # Reopened per page: MuPDF is locked only while it works, never across a vision call.
            with FITZ_LOCK, fitz.open(path) as doc:
                b64 = base64.b64encode(doc[i].get_pixmap(dpi=dpi).tobytes("png")).decode("ascii")
            yield i + 1, b64
    except Exception as e:  # noqa: BLE001
        logger.warning(f"PDF 页渲染失败 {path}: {e}")
