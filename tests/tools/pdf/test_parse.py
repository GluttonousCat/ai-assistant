# -*- encoding: utf-8 -*-
"""tools/pdf/parse: pages as ordered blocks from a stand-in detector (fitz fixtures, no model)"""
from __future__ import annotations

import pytest

fitz = pytest.importorskip("fitz")

from tools.pdf import parse as pdf_parse
from tools.pdf.layout import Region
from tools.pdf.parse import _keys, _lines, _stamps, parse_pdf

HEADER, TITLE = "North America Equity Research", "Company Note"
STAMP, OVERLAY = "知识星球：示例研报圈", "微信：示例"


def _left(number):
    """Paragraphs that differ from page to page on every line, as real pages do."""
    return f"Note {number}. " + " ".join(f"point{number}.{i}" for i in range(14))


def _right(number):
    return f"Note {number}. " + " ".join(f"case{number}.{i}" for i in range(8))


def _note(path, pages=3, stamp=False, overlay=False):
    """Pages in the shape of a research note: header, title, two text columns, a ruled table, a page number."""
    doc = fitz.open()
    for number in range(1, pages + 1):
        page = doc.new_page()
        page.insert_text((54, 30), f"{HEADER} {number}" if number == 1 else HEADER, fontsize=8)
        page.insert_text((54, 64), f"{TITLE} {number}", fontsize=16)
        page.insert_textbox(fitz.Rect(54, 80, 300, 170), _left(number), fontsize=10)
        page.insert_textbox(fitz.Rect(320, 80, 560, 170), _right(number), fontsize=10)
        x0, y0, cw, rh = 54, 210, 120, 18
        for r in range(4):
            page.draw_line((x0, y0 + r * rh), (x0 + 3 * cw, y0 + r * rh))
        for c in range(4):
            page.draw_line((x0 + c * cw, y0), (x0 + c * cw, y0 + 3 * rh))
        for r in range(3):
            for c in range(3):
                page.insert_text((x0 + c * cw + 4, y0 + r * rh + 13), f"单元格{number}{r}{c}", fontname="china-s", fontsize=9)
        if stamp:
            page.insert_text((360, 400), STAMP, fontname="china-s", fontsize=10)
        if overlay and number > 1:
            page.insert_text((256, 15), OVERLAY, fontname="china-s", fontsize=8)
        page.insert_text((54, 770), str(number), fontsize=9)
    doc.save(str(path))
    doc.close()


def _scan(path, pages=2):
    """Pages that carry nothing but an image."""
    doc = fitz.open()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 120, 80))
    for _ in range(pages):
        page = doc.new_page()
        page.insert_image(page.rect, pixmap=pix)
    doc.save(str(path))
    doc.close()


def _rows(number):
    return [f"单元格{number}{r}0 | 单元格{number}{r}1 | 单元格{number}{r}2" for r in range(3)]


def _note_regions(number=1):
    # Titles differ in length from page to page, as they do in a real document.
    return [Region("header", 0.8, (40, 16, 300, 36)), Region("title", 0.9, (40, 46, 150 + 40 * number, 70)),
            Region("text", 0.8, (54, 78, 300, 172)), Region("text", 0.8, (320, 78, 560, 172)),
            Region("table", 0.9, (50, 206, 420, 268)), Region("footer", 0.6, (40, 756, 100, 776))]


def _scan_regions(page):
    # The overlay keeps its place while the detector labels it differently from page to page.
    overlay = Region("header" if page == 1 else "text", 0.5, (250, 5, 350, 18))
    return [overlay, Region("title", 0.9, (40, 40, 270 + 30 * page, 70)), Region("text", 0.8, (40, 90, 560, 200)),
            Region("table", 0.9, (40, 240, 560, 380)), Region("image", 0.8, (40, 420, 560, 600)),
            Region("table_footnote", 0.7, (40, 605, 400, 620))]


def _by_page(regions):
    """A stand-in detector that tells the pages apart."""
    pages = []

    def detect(image, zoom):
        pages.append(1)
        return regions(len(pages))
    return detect


def _spans(mark):
    return [span for block in mark["blocks"] for line in block.get("lines", ()) for span in line["spans"]]


def test_text_layer_fills_blocks_in_reading_order(tmp_path):
    path = tmp_path / "note.pdf"
    _note(path)
    parsed = parse_pdf(str(path), _by_page(_note_regions))
    first, later = parsed.pages[0]["blocks"], parsed.pages[1]["blocks"]
    assert [b["kind"] for b in first] == ["header", "title", "text", "text", "table"]
    assert [b["kind"] for b in later] == ["title", "text", "text", "table"]     # no header, no page number
    assert [b["text"] for b in first] == [f"{HEADER} 1", f"{TITLE} 1", _left(1), _right(1)] + ["\n".join(_rows(1))]
    assert all(b["source"] == "text_layer" for b in first)
    assert all("cells" not in b for b in first[:4])                  # only a table block carries cells
    assert first[4]["cells"] == [[f"单元格1{r}{c}" for c in range(3)] for r in range(3)] and first[4]["header_rows"] == 0
    assert [b["id"] for b in first] == ["p001b001", "p001b002", "p001b003", "p001b004", "p001b005"]
    assert (parsed.pages[0]["page"], parsed.pages[0]["width"], parsed.pages[0]["height"]) == (1, 595.0, 842.0)
    assert (parsed.page_count, parsed.missing) == (3, 0)
    assert parsed.text.startswith(f"[[PDF_PAGE:1]]\n{HEADER} 1\n## {TITLE} 1\n{_left(1)}\n{_right(1)}\n[表格]\n单元格100")
    assert parsed.text.count("[[PDF_PAGE:") == 3 and "\n2\n" not in parsed.text and "\n3\n" not in parsed.text


def test_stamps_and_repeated_overlays_are_not_content(tmp_path):
    path = tmp_path / "note.pdf"
    _note(path, stamp=True, overlay=True)
    # A stamp outside every block, and an overlay in the top margin the detector labels as text.
    parsed = parse_pdf(str(path), _by_page(lambda n: [*_note_regions(n), Region("text", 0.4, (250, 5, 350, 18))]))
    assert STAMP not in parsed.text and OVERLAY not in parsed.text and parsed.missing == 0


def test_lines_drop_a_stamp_printed_over_the_text(tmp_path):
    path = tmp_path / "line.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((54, 100), "Before", fontsize=10)
    page.insert_text((150, 100), STAMP, fontname="china-s", fontsize=10)
    page.insert_text((330, 100), "after", fontsize=10)
    doc.save(str(path))
    doc.close()
    with fitz.open(str(path)) as doc:
        box = next(span["bbox"] for span in _spans(doc[0].get_text("dict")) if span["text"] == STAMP)
        lines = _lines(doc[0], _keys(box, STAMP))
    assert [text for _, text in lines] == ["Before", "after"]
    # Between two words of one line, the stamp leaves the space it occupied.
    line = {"bbox": (54, 90, 200, 104), "spans": [
        {"bbox": (54, 90, 100, 104), "text": "Bill Clinton's "},
        {"bbox": (104, 90, 170, 104), "text": STAMP},
        {"bbox": (172, 90, 200, 104), "text": " successful"}]}
    page = type("Page", (), {"get_text": lambda self, kind: {"blocks": [{"lines": [line]}]}})()
    assert _lines(page, _keys((104, 90, 170, 104), STAMP)) == [((54.0, 90.0, 200.0, 104.0), "Bill Clinton's successful")]


def test_a_stamp_is_the_same_text_at_the_same_place_on_nearly_every_page():
    def mark(x):
        return {"blocks": [{"lines": [{"spans": [{"bbox": (x, 100, x + 60, 114), "text": STAMP}]}]}]}

    assert not _stamps([mark(54), mark(54)])                              # two pages: still content
    assert not _stamps([mark(54), mark(200), mark(360)])                   # same text elsewhere: a source line
    assert _stamps([mark(54), mark(55), mark(53)]) == {(STAMP, 10, 13)}    # a few points of drift are tolerated


def test_line_boxes_join_into_one_paragraph_and_the_box_around_them_is_dropped(tmp_path):
    path = tmp_path / "note.pdf"
    _note(path, pages=1)
    with fitz.open(str(path)) as doc:
        boxes = [tuple(line["bbox"]) for block in doc[0].get_text("dict")["blocks"] for line in block.get("lines", ())
                 if 78 < line["bbox"][1] < 172 and line["bbox"][2] < 310]
    assert len(boxes) >= 3
    head, title, _, right, table, footer = _note_regions()
    around = (min(b[0] for b in boxes) - 2, min(b[1] for b in boxes) - 2,
              max(b[2] for b in boxes) + 2, max(b[3] for b in boxes) + 2)
    regions = [head, title, right, table, footer, Region("list", 0.4, around),
               *(Region("text", 0.8, box) for box in boxes)]
    blocks = parse_pdf(str(path), lambda image, zoom: regions).pages[0]["blocks"]
    assert [b["kind"] for b in blocks] == ["header", "title", "text", "text", "table"]
    assert [b["text"] for b in blocks][:4] == [f"{HEADER} 1", f"{TITLE} 1", _left(1), _right(1)]


def _row(page, label, values, rights=(200, 250, 300, 350), y=100, size=9):
    page.insert_text((60, y), label, fontsize=size)
    for value, right in zip(values, rights):
        page.insert_text((right - fitz.get_text_length(value, fontsize=size), y), value, fontsize=size)


def _table_of(path, box):
    return parse_pdf(str(path), lambda image, zoom: [Region("table", 0.9, box)]).pages[0]["blocks"][0]


def test_table_cells_come_from_the_words_so_a_rule_under_the_header_is_enough(tmp_path):
    path = tmp_path / "summary.pdf"
    doc = fitz.open()
    page = doc.new_page()
    _row(page, "Fiscal Year Ending", ["12/25", "12/26e", "12/27e", "12/28e"])
    page.draw_line((55, 104), (355, 104))            # the common broker layout: ruled header, unruled body
    _row(page, "EPS (US$)**", ["(0.25)", "0.08", "0.18", "0.32"], y=118)
    _row(page, "Prior EPS (US$)**", ["-", "-", "-", "-"], y=132)
    _row(page, "Revenue, net (US$ mn)", ["960", "1,462", "2,033", "2,410"], y=146)
    doc.save(str(path))
    doc.close()
    table = _table_of(path, (50, 90, 360, 152))
    assert table["cells"] == [
        ["Fiscal Year Ending", "12/25", "12/26e", "12/27e", "12/28e"],
        ["EPS (US$)**", "(0.25)", "0.08", "0.18", "0.32"],
        ["Prior EPS (US$)**", "-", "-", "-", "-"],
        ["Revenue, net (US$ mn)", "960", "1,462", "2,033", "2,410"]]
    assert (table["header_rows"], table["source"]) == (1, "text_layer")


def test_a_table_laid_out_sideways_keeps_its_years_as_rows(tmp_path):
    path = tmp_path / "sideways.pdf"
    doc = fitz.open()
    page = doc.new_page()
    for x, label in ((60, "Year to"), (200, "Net Profit"), (290, "Diluted EPS")):
        page.insert_text((x, 100), label, fontsize=9)
    for x, label in ((60, "31 Dec"), (200, "(RmbM)"), (290, "(Rmb)")):
        page.insert_text((x, 112), label, fontsize=9)
    _row(page, "2024A", ["183", "0.868"], rights=(250, 340), y=126)
    _row(page, "2025E", ["-252", "-0.930"], rights=(250, 340), y=140)
    doc.save(str(path))
    doc.close()
    table = _table_of(path, (50, 90, 360, 146))
    assert table["cells"] == [["Year to", "Net Profit", "Diluted EPS"], ["31 Dec", "(RmbM)", "(Rmb)"],
                              ["2024A", "183", "0.868"], ["2025E", "-252", "-0.930"]]
    assert table["header_rows"] == 2


def test_numbers_inside_a_label_stay_with_it_and_a_key_value_box_has_no_header(tmp_path):
    path = tmp_path / "box.pdf"
    doc = fitz.open()
    page = doc.new_page()
    for step, (label, value) in enumerate((("Stock Rating", "Overweight"), ("Shr price, close (Nov 24, 2026)", "HK$30.14"),
                                           ("Up/downside to price target (%)", "192"))):
        page.insert_text((60, 100 + 8 * step), label, fontsize=9)
        page.insert_text((260, 100 + 8 * step), value, fontsize=9)
    doc.save(str(path))
    doc.close()
    table = _table_of(path, (50, 90, 320, 120))
    assert table["cells"] == [["Stock Rating", "Overweight"], ["Shr price, close (Nov 24, 2026)", "HK$30.14"],
                              ["Up/downside to price target (%)", "192"]]
    assert table["header_rows"] == 0


def test_a_currency_sign_printed_apart_from_its_number_stays_with_it(tmp_path):
    path = tmp_path / "sign.pdf"
    doc = fitz.open()
    page = doc.new_page()
    _row(page, "Fiscal Year Ending", ["12/25", "12/26e"], rights=(212, 250))
    page.insert_text((60, 118), "Cash", fontsize=9)
    page.insert_text((172, 118), "$", fontsize=9)          # a sign of its own, a little apart from its number
    page.insert_text((181, 118), "2,350.0", fontsize=9)
    page.insert_text((221, 118), "2,376.2", fontsize=9)
    doc.save(str(path))
    doc.close()
    table = _table_of(path, (50, 90, 270, 124))
    assert table["cells"] == [["Fiscal Year Ending", "12/25", "12/26e"], ["Cash", "$ 2,350.0", "2,376.2"]]


def test_words_form_table_rows_where_no_grid_is_drawn(tmp_path):
    path = tmp_path / "plain.pdf"
    doc = fitz.open()
    page = doc.new_page()
    for y, row in enumerate((("Year", "Revenue"), ("2025", "100"), ("2026", "120"))):
        for x, cell in zip((60, 200), row):
            page.insert_text((x, 220 + 20 * y), cell, fontsize=9)
    doc.save(str(path))
    doc.close()
    blocks = parse_pdf(str(path), lambda image, zoom: [Region("table", 0.9, (40, 200, 400, 270))]).pages[0]["blocks"]
    assert blocks[0]["text"] == "Year | Revenue\n2025 | 100\n2026 | 120"


def test_a_stamp_cut_by_a_cell_border_stays_out_of_the_table(tmp_path):
    path = tmp_path / "stamped.pdf"
    doc = fitz.open()
    page = doc.new_page()
    for y, row in enumerate((("Year", "Revenue"), ("2025", "100"), ("2026", "120"))):
        for x, cell in zip((60, 200), row):
            page.insert_text((x, 220 + 20 * y), cell, fontsize=9)
    page.insert_text((150, 260), STAMP[:6], fontname="china-s", fontsize=10)      # the stamp's first piece...
    page.insert_text((150, 280), STAMP[6:], fontname="china-s", fontsize=10)      # ...and its second one
    doc.save(str(path))
    doc.close()
    with fitz.open(str(path)) as doc:
        cells, _header = pdf_parse._table(doc[0], (40, 200, 400, 290), pdf_parse._keys((150, 252, 240, 288), STAMP))
    assert cells == [["Year", "Revenue"], ["2025", "100"], ["2026", "120"]]


def test_readers_fill_the_blocks_of_a_scan(tmp_path):
    path = tmp_path / "scan.pdf"
    _scan(path)
    calls, answers = [], {
        "page": ["【1】" + OVERLAY + "\n【2】Title of the note\n【3】Body paragraph.\n【4】Source: example",
                 "【1】Title of the note\n【2】Body paragraph.\n【3】Source: example"],
        "table": ["| Year | Revenue |\n|---|---|\n| 2025 | 100 |"] * 2,
        "figure": ["图表类型：柱状图\n标题：营收"] * 2,
    }

    def reader(kind):
        def read(b64_png):
            calls.append(kind)
            return answers[kind].pop(0)
        return read

    parsed = parse_pdf(str(path), _by_page(_scan_regions), readers={kind: reader(kind) for kind in answers})
    assert calls == ["page", "table", "figure"] * 2
    # The first page keeps the overlay in its header; the later one drops it as a repeated stamp.
    assert [[b["kind"] for b in page["blocks"]] for page in parsed.pages] == [
        ["header", "title", "text", "table", "image", "table_footnote"], ["title", "text", "table", "image", "table_footnote"]]
    assert [(b["kind"], b["source"]) for b in parsed.pages[1]["blocks"]] == [
        ("title", "vision"), ("text", "vision"), ("table", "vision"), ("image", "vision"), ("table_footnote", "vision")]
    table = parsed.pages[1]["blocks"][2]
    assert (table["cells"], table["header_rows"]) == ([["Year", "Revenue"], ["2025", "100"]], 1)   # as the reader gave it
    assert [b["text"] for b in parsed.pages[1]["blocks"]] == [
        "Title of the note", "Body paragraph.", "Year | Revenue\n2025 | 100",
        "[图表]\n[图表解读｜模型读图]\n图表类型：柱状图\n标题：营收", "Source: example"]
    assert parsed.missing == 0


def test_a_failing_reader_is_reported_while_a_blank_answer_leaves_the_block_out(tmp_path):
    path = tmp_path / "scan.pdf"
    _scan(path, pages=1)
    calls = []

    def reader(kind, answer):
        def read(b64_png):
            calls.append(kind)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return read

    parsed = parse_pdf(str(path), lambda image, zoom: _scan_regions(1), readers={
        "page": reader("page", f"【1】{OVERLAY}\n【2】Title\n【3】"), "text": reader("text", ""),
        "table": reader("table", RuntimeError("vision failed")), "figure": reader("figure", "")})
    blocks = {b["kind"]: b for b in parsed.pages[0]["blocks"]}
    assert [(b["kind"], b["text"]) for b in parsed.pages[0]["blocks"]][:3] == [
        ("header", OVERLAY), ("title", "Title"), ("table", "[未识别：表格]")]
    assert blocks["table"]["missing"] and blocks["table"]["source"] == "vision"
    # The reader found nothing in the body block and in the footnote, so they are not content.
    assert "text" not in blocks and "table_footnote" not in blocks
    assert blocks["image"]["text"] == "[图表]" and not blocks["image"]["missing"]
    assert calls == ["page", "text", "text", "table", "figure"] and parsed.missing == 1


def test_a_line_read_twice_over_stays_once(tmp_path):
    path = tmp_path / "scan.pdf"
    _scan(path, pages=1)
    # Two boxes over one caption, as detectors sometimes give; and a reader that opens the
    # second block with the last line of the first.
    regions = [Region("text", 0.8, (40, 90, 560, 150)), Region("text", 0.8, (40, 160, 560, 220)),
               Region("image_caption", 0.7, (40, 300, 400, 320)), Region("image_footnote", 0.7, (41, 300, 399, 320))]
    answers = {"page": "【1】First paragraph.\nits last line\n【2】its last line\nSecond paragraph.\n"
                       "【3】Exhibit 1\n【4】Exhibit 1"}
    parsed = parse_pdf(str(path), lambda image, zoom: regions,
                       readers={"page": lambda b64: answers["page"], "text": lambda b64: ""})
    assert [b["text"] for b in parsed.pages[0]["blocks"]] == [
        "First paragraph.\nits last line", "Second paragraph.", "Exhibit 1"] and parsed.missing == 0


def test_a_logo_sized_image_is_not_sent_to_the_figure_reader(tmp_path):
    path = tmp_path / "scan.pdf"
    _scan(path, pages=1)
    regions = [r for r in _scan_regions(1) if r.kind != "image"] + [Region("image", 0.8, (500, 40, 540, 70))]
    calls = []
    parse_pdf(str(path), lambda image, zoom: regions, readers={"figure": lambda b64: calls.append(b64) or "logo"})
    assert calls == []


def test_pages_already_done_are_skipped_and_each_page_is_reported_as_it_completes(tmp_path):
    path = tmp_path / "note.pdf"
    _note(path)
    seen, detect = [], _by_page(_note_regions)
    parsed = parse_pdf(str(path), detect, done=[1], on_page=seen.append)
    assert [page["page"] for page in seen] == [2, 3] and [page["page"] for page in parsed.pages] == [2, 3]
    assert parsed.page_count == 3 and "Note 2." in parsed.text and "Note 1." not in parsed.text


def test_a_file_that_cannot_open_parses_to_nothing(tmp_path):
    assert parse_pdf(str(tmp_path / "absent.pdf"), lambda image, zoom: []) is None
