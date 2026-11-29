# -*- encoding: utf-8 -*-
"""PDF text-layer extraction + magic-number check"""
from __future__ import annotations

import threading
from collections import Counter

from core.logger import get_logger

logger = get_logger(__name__)
# PyMuPDF table detection uses shared layout state, so callers serialize on it.
TABLE_LOCK = threading.Lock()
# PyMuPDF is not thread-safe, so the off-peak worker pool takes turns on it.
FITZ_LOCK = threading.RLock()


def is_pdf_file(path: str) -> bool:
    """%PDF magic-number check (guards against error pages / HTML saved as
    fake PDFs; used by downloaders for post-save validation)"""
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"%PDF"
    except OSError:
        return False


def extract_text(path: str) -> str:
    """Full PDF text-layer extraction. Fallback chain: fitz → pdfplumber →
    pypdf; returns an empty string when all fail.

    Note: image-based/scanned PDFs have an empty text layer (empty string
    returned); route them to ocr_pdf for vision recognition.
    """
    return "\n".join(extract_text_pages(path))


# A page with fewer characters of its own text than this has nothing to analyze.
_BODY_CHARS = 100


def has_body_text(pages: list[str]) -> bool:
    """Whether any page carries text of its own. Scanned files often expose a
    text layer made of a watermark repeated on every page; lines found on most
    pages are ignored, so such files stay on the image-PDF route to ocr_pdf.
    """
    lines = [{line.strip() for line in page.splitlines() if line.strip()} for page in pages]
    seen = Counter(line for page in lines for line in page)
    stamps = {line for line, count in seen.items() if len(pages) > 1 and count * 2 > len(pages)}
    return any(
        sum(len("".join(line.split())) for line in page if line not in stamps) >= _BODY_CHARS
        for page in lines
    )


def extract_text_pages(path: str, *, layout: bool = False) -> list[str]:
    """Preserve physical page order, including pages without a text layer."""
    try:
        import fitz
        with FITZ_LOCK, fitz.open(path) as doc:
            return [_layout_text(p) if layout else p.get_text() for p in doc]
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001 corrupted files fall through the chain
        logger.warning(f"fitz 提取失败, 降级 pdfplumber: {e}")

    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return [p.extract_text() or "" for p in pdf.pages]
    except ImportError:
        pass
    except Exception as e:  # noqa: BLE001
        logger.warning(f"pdfplumber 提取失败, 降级 pypdf: {e}")

    try:
        from pypdf import PdfReader
        with open(path, "rb") as f:
            reader = PdfReader(f)
            return [p.extract_text() or "" for p in reader.pages]
    except ImportError:
        logger.warning("PDF 提取库均不可用 (需 pymupdf/pdfplumber/pypdf 之一)")
        return []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"PDF 文本提取全部失败 {path}: {e}")
        return []


def _layout_text(page) -> str:
    text = page.get_text(sort=True)
    if not text.strip():
        return ""
    try:
        rows = []
        with TABLE_LOCK:
            for table in page.find_tables().tables:
                if table.row_count < 3 or table.col_count < 2:
                    continue
                rows.append("\n".join(
                    " | ".join(" ".join((cell or "").split()) for cell in row)
                    for row in table.extract()
                ))
        if rows:
            text += "\n\n[表格]\n" + "\n\n".join(rows)
    except Exception as e:
        logger.debug("PDF 第 %s 页表格识别失败: %s", page.number + 1, e)
    return text
