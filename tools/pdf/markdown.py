# -*- encoding: utf-8 -*-
"""PDF to Markdown"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional, Union

from core.logger import get_logger

logger = get_logger(__name__)


def to_markdown(path: str,
                output_md_path: Optional[str] = None,
                pages: Optional[Union[List[int], range]] = None,
                ignore_header_footer: bool = True,
                save_as_chunks: bool = False,
                *, min_text_length: int = 0) -> Union[str, List[dict]]:
    """Convert a PDF, optionally requiring enough Markdown text for section parsing."""

    pdf_file = Path(path)
    if not pdf_file.exists():
        raise FileNotFoundError(f"文件不存在: {path}")

    margins = (45, 45, 0, 0) if ignore_header_footer else (0, 0, 0, 0)
    page_list = list(pages) if pages is not None else None

    try:
        import pymupdf4llm

        from tools.pdf.text import FITZ_LOCK

        with FITZ_LOCK:
            result = pymupdf4llm.to_markdown(
                doc=str(pdf_file), pages=page_list, margins=margins,
                page_chunks=save_as_chunks, write_images=False)
        if result and (
            save_as_chunks or not min_text_length
            or isinstance(result, str) and len(result.strip()) >= min_text_length
        ):
            if output_md_path:
                _write(Path(output_md_path), result)
            return result
        logger.warning(f"MD 转换结果过短, 走文本降级: {path}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"MD 转换失败降级纯文本 {path}: {e}")

    if save_as_chunks:
        return []
    # Fallback: plain text layer + page markers (keeps sections locatable)
    from tools.pdf.text import extract_text
    text = extract_text(path)
    if not text:
        return ""
    out, n = [], 0
    for i, line in enumerate(text.splitlines()):
        if i and i % 40 == 0:
            n += 1
            out.append(f"\n\n----- [第{n}页段] -----\n\n")
        out.append(line)
    md = "".join(out)
    if output_md_path:
        _write(Path(output_md_path), md)
    return md


def _write(dest: Path, data) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, list):
        dest = dest.with_suffix(".json")
        dest.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        dest.write_text(data, encoding="utf-8")
    logger.info(f"已保存: {dest}")
