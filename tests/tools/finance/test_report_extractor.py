# -*- encoding: utf-8 -*-
"""tools/finance/report_extractor unit tests: fitz-synthesized fixtures (no external files, no LLM calls)"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")

from tools.finance.report_extractor import ReportExtractor
from tools.pdf import extract_text

STAMP = "知识星球：猫哥的研报圈"


def _make_stamped_pdf(path, pages=3):
    doc = fitz.open()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 80))
    for _ in range(pages):
        page = doc.new_page()
        page.insert_image(page.rect, pixmap=pix)
        page.insert_text((72, 96), STAMP, fontname="china-s")
    doc.save(str(path))
    doc.close()


def _make_text_pdf(path, pages=2):
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page()
        for j in range(8):
            page.insert_text((72, 96 + 16 * j),
                             f"第{i + 1}页第{j + 1}段 管理层讨论与分析测试文本，营业收入与净利润预测",
                             fontname="china-s")
    doc.save(str(path))
    doc.close()


def test_text_layer_of_only_a_watermark_leaves_the_file_without_text(tmp_path):
    p = tmp_path / "stamped.pdf"
    _make_stamped_pdf(p)
    assert STAMP in extract_text(str(p))          # the raw text layer is not empty
    assert ReportExtractor().extract(str(p)) is None


def test_real_text_layer_is_kept(tmp_path):
    p = tmp_path / "text.pdf"
    _make_text_pdf(p)
    text = ReportExtractor().extract(str(p))
    assert "管理层讨论与分析测试文本" in text and "第2页" in text