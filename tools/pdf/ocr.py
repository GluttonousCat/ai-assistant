# -*- encoding: utf-8 -*-
"""PDF OCR"""
from __future__ import annotations

from typing import Any, List, Optional

from core.logger import get_logger
from core.offpeak import OffPeakEnded
from tools.pdf.render import page_count, render_pages_png

logger = get_logger(__name__)


def ocr_page_png(b64_png: str, prompt: str, vision_llm: Any, request: str = "提取这一页的全部内容。") -> str:
    """Single-page vision OCR; a crop passes its own request."""
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": [
            {"type": "image_url",
             "image_url": {"url": f"data:image/png;base64,{b64_png}"}},
            {"type": "text", "text": request},
        ]},
    ]
    return vision_llm.invoke(messages)


def ocr_pdf(path: str, prompt: str, vision_llm: Any, max_pages: int | None = 10,
            dpi: int = 130, *, page_markers: bool = False) -> Optional[str]:
    """Whole-document OCR for scanned PDFs: render each page → OCR → concatenate.
    max_pages=None covers the whole document."""
    from core.config import get_config
    if not get_config().openai_api_key:
        return None

    pages: List[str] = []
    text_chars = 0
    total = page_count(path)
    if max_pages is not None:
        total = min(total, max_pages)
    for page_no, b64 in render_pages_png(path, max_pages=max_pages, dpi=dpi):
        try:
            text = ocr_page_png(b64, prompt, vision_llm)
            if text and text.strip():
                body = text.strip()
                text_chars += len(body)
                pages.append(f"[[PDF_PAGE:{page_no}]]\n{body}" if page_markers else body)
                logger.info(f"OCR 第 {page_no}/{total} 页识别完成 "
                            f"({len(text)} 字)")
        except OffPeakEnded:
            raise
        except Exception as e:  # noqa: BLE001 a single failed page must not abort the whole document
            logger.warning(f"OCR 第 {page_no} 页识别失败: {e}")

    return "\n".join(pages) if text_chars + max(0, len(pages) - 1) > 10 else None
