# -*- encoding: utf-8 -*-
"""Pages as ordered blocks: layout regions filled from the text layer, or by readers where it has nothing.

A reader is a caller-supplied callable taking a base64 PNG, so prompts and model clients
stay with the caller. A block the text layer cannot fill is read when there is a reader
for it and reported as missing when that reader fails; it is never guessed.
"""
from __future__ import annotations

import base64
import io
import re
import statistics
from collections import Counter
from itertools import combinations
from dataclasses import asdict, dataclass, replace

from PIL import Image, ImageDraw, ImageFont

from core.logger import get_logger
from core.offpeak import OffPeakEnded
from tools.pdf.layout import FURNITURE, Region, reading_order
from tools.pdf.text import FITZ_LOCK

logger = get_logger(__name__)

PAGE_MARK = "[[PDF_PAGE:{}]]"
DPI, CROP_DPI = 150, 200
# Raised whenever a change alters the blocks a file yields, so parses stored by an older logic are made again.
PARSE_VERSION = 3
# A stitched image stays near one page in height, so its text keeps the pixels it had on the page.
STITCH_HEIGHT, STITCH_BAR = 2600, 34
# Shares of the page area: below the first an image is a logo or an icon; on a page that has a
# text layer, a textless block is only read from the second upward. The last is the band at
# the top and the bottom of a page where a repeated overlay counts as a stamp.
MIN_FIGURE, MIN_EMBEDDED, MARGIN = 0.025, 0.25, 0.12
# Detector labels by the way a block is read.
FLOW = ("text", "list", "title", "aside_text", "page_footnote", "ref_text", "code", "algorithm")
NOTE = ("table_caption", "image_caption", "table_footnote", "image_footnote", "equation", "equation_block", "code_caption")
FIGURE = ("image", "image_block")
_BULLET = re.compile(r"^\s*(?:[■●◆▪◦‣•·]|[–—-]\s|\d{1,2}[.)]\s|[（(]\d{1,2}[)）])")
_PAGE_NUMBER = re.compile(r"^\s*(?:page\s*)?[0-9ivxlcdm]{1,7}(?:\s*(?:of|/)\s*[0-9]{1,4})?\s*$", re.I)
_NUMBERED = re.compile(r"【(\d+)】")
# What counts as one number in a table cell, a cell that holds nothing, a bare year, a footnote mark.
_NUMBER_CELL = re.compile(r"[(\[]?[$€£¥]?[+\-–]?\d[\d,]*(?:\.\d+)?%?x?[)\]]?")
_PLACEHOLDER = re.compile(r"n\.?a\.?|nm|-+|–", re.I)
_YEAR = re.compile(r"(?:19|20)\d\d")
_MARKER = re.compile(r"[*†‡§¶^0-9]{1,2}")
# Signs and units that PDFs sometimes print as words apart from their number.
_CURRENCY = re.compile(r"[$€£¥]+|(?:US|HK|Rmb|CNY|USD|RMB|S$|A$|NT$|SGD)?\$")
_UNIT = re.compile(r"%|x|pp|bps|mn|bn|%\)|x\)|mn\)|bn\)", re.I)
UNREAD = {"text": "正文", "list": "正文", "title": "标题", "table": "表格"}


@dataclass
class Block:
    """One region of a page with its content; box is in PDF points from the top-left."""

    kind: str
    box: tuple
    score: float = 0.0
    text: str = ""
    source: str = "text_layer"   # text_layer / vision
    missing: bool = False        # a reader failed on it; its text is only a notice of that
    cells: list | None = None    # rows of a table block; text is the same rows joined by " | "
    header_rows: int = 0         # leading rows of a table that hold labels, not quantities
    id: str = ""                 # p<page>b<order on the page>; what every later finding is anchored to


@dataclass
class Parsed:
    """Blocks of the parsed pages in page order; ``text`` is what the analysis reads."""

    pages: list[dict]
    page_count: int
    missing: int = 0

    @property
    def text(self) -> str:
        out = []
        for page in self.pages:
            parts = []
            for block in page["blocks"]:
                kind, text = block["kind"], block["text"]
                parts.append("## " + text if kind == "title" else "[表格]\n" + text if kind == "table" else text)
            if parts:
                out.append(f"{PAGE_MARK.format(page['page'])}\n" + "\n".join(parts))
        return "\n".join(out)


def parse_pdf(path, detect, *, readers=None, done=(), on_page=None) -> Parsed | None:
    """Parse every page outside ``done``, handing each to ``on_page`` as it completes so a
    caller can keep progress across an interrupted run. ``detect`` maps a rendered page
    and its zoom to regions (tools.pdf.layout.detect_image). None when the file cannot open."""
    import fitz

    readers = readers or {}
    try:
        with FITZ_LOCK, fitz.open(path) as doc:
            stamps = _stamps([page.get_text("dict") for page in doc])
            count = len(doc)
            textless = [not _has_text(page.get_text("dict"), stamps) for page in doc]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"PDF 无法打开 {path}: {e}")
        return None
    todo = [number for number in range(count) if number + 1 not in set(done)]
    detected, heights = [], []
    for number in todo:
        # Reopened per page: MuPDF is locked only while it works, never across a model call.
        with FITZ_LOCK, fitz.open(path) as doc:
            pix = doc[number].get_pixmap(dpi=DPI)
            zoom, height = pix.width / doc[number].rect.width, doc[number].rect.height
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        detected.append(detect(image, zoom))
        heights.append(height)
    running = _running(detected, heights)
    parsed = Parsed([], count)
    for regions, number in zip(detected, todo):
        with FITZ_LOCK, fitz.open(path) as doc:
            work = _page(doc[number], regions, running.pop(0), stamps, textless[number])
        _fill(work, readers)
        _unrepeat(work)
        for order, block in enumerate(work["blocks"], 1):
            block.id = f"p{number + 1:03d}b{order:03d}"
        parsed.pages.append({"page": number + 1, "width": work["width"], "height": work["height"],
                             "blocks": [_json(b) for b in work["blocks"] if b.text or b.missing]})
        if on_page:
            on_page(parsed.pages[-1])
    parsed.missing = sum(block["missing"] for page in parsed.pages for block in page["blocks"])
    return parsed


def _page(page, regions, repeated, stamps, textless) -> dict:
    """Blocks of one page in reading order plus the crops a reader is needed for. The first
    page keeps what repeats elsewhere: its header and title are the document's own."""
    # A line found outside every block is page furniture when it sits in the strip of a header or a footer.
    bands = [(r.box[1], r.box[3]) for r in regions
             if r.kind in FURNITURE and (page.number or r.kind != "header")]
    keep = [r for r, again in zip(regions, repeated) if not again or page.number == 0]
    regions = _containers(reading_order(_merge(keep)), textless)
    lines = _lines(page, stamps)
    owners = _owners(regions, lines)
    stray = [line for line, owner in zip(lines, owners) if owner is None and not _furniture(line, bands)]
    if stray:
        # Lines the detector missed join the flow where they sit on the page.
        regions = reading_order([*regions, *(Region("text", 0.0, box) for box in _group(stray))])
        owners = _owners(regions, lines)
    area = _area(page.rect)
    result = {"blocks": [], "texts": [], "crops": {}, "tables": [], "figures": [],
              "width": round(page.rect.width, 1), "height": round(page.rect.height, 1)}
    for index, region in enumerate(regions):
        if region.kind == "page_number" or (page.number and region.kind in FURNITURE):
            continue
        mine = [line for line, owner in zip(lines, owners) if owner == index]
        if not mine and not region.score:
            continue                         # a box of missed lines that a real block took over
        block, queued = Block(region.kind, region.box, region.score), False
        if region.kind == "table":
            block.cells, block.header_rows = _table(page, region.box, stamps)
            block.text = "\n".join(" | ".join(row) for row in block.cells)
            queued = not block.text
            if queued:
                result["tables"].append((block, _crop(page, region.box)))
        elif region.kind in FIGURE:
            block.text = "[图表]" + (" " + " | ".join(_space(text) for _, text in mine) if mine else "")
            # Smaller than this an image is a logo or an icon, not a figure to read.
            if _area(region.box) >= MIN_FIGURE * area:
                result["figures"].append((block, _crop(page, region.box)))
        else:
            block.text = _prose(region.kind, mine)
            if region.kind in FURNITURE and _PAGE_NUMBER.match(block.text):
                continue                         # a first-page footer that is only the page number
            # On a page with a text layer, a textless block is read only from a size that can hold content.
            queued = not block.text and (textless or _area(region.box) >= MIN_EMBEDDED * area)
            if queued:
                result["texts"].append(block)
                result["crops"][id(block)] = _crop(page, region.box)
        if block.text or queued:
            result["blocks"].append(block)
    _unrepeat(result)
    if not result["blocks"] and textless and not _blank(page):
        # Nothing was detected on a page without a text layer: read the page as one block.
        block = Block("text", tuple(page.rect))
        result["blocks"].append(block)
        result["texts"].append(block)
        result["crops"][id(block)] = _crop(page, tuple(page.rect))
    return result


def _fill(work: dict, readers: dict) -> None:
    """Hand every block the text layer left empty to its reader. A reader that finds nothing
    leaves the block out; one that fails has the block reported as missing."""
    pairs = [(block, work["crops"][id(block)]) for block in work["texts"]]
    if readers.get("page"):
        # Text blocks of a page go in one stitched image, numbered in reading order.
        for group in _chunks(pairs):
            found = _numbered(_read(readers["page"], _stitch([crop for _, crop in group])) or "")
            for number, (block, _) in enumerate(group, 1):
                block.text = found.get(number, "")
                block.source = "vision"
            for (before, _), (after, _) in zip(group, group[1:]):
                _unbleed(before, after)
    for block, crop in pairs:
        if not block.text:
            answer = _read(readers.get("text"), crop)
            block.text = answer or ""
            _settle(block, answer is None)
    for block, crop in work["tables"]:
        answer = _read(readers.get("table"), crop)
        block.text = _table_text(answer or "")
        block.cells = [line.split(" | ") for line in block.text.splitlines()]
        block.header_rows = int(len(block.cells) > 1)
        _settle(block, answer is None)
    for block, crop in work["figures"]:
        text = _read(readers.get("figure"), crop)
        if text:
            block.text += "\n[图表解读｜模型读图]\n" + text
            block.source = "vision"


def _unbleed(before: Block, after: Block) -> None:
    """A reader may run past the end of a block into the next one, or open with the previous
    block's last line. When one line closes a block and opens the next, it is dropped from
    the block that has more lines, and never from a block left with nothing."""
    if not before.text or not after.text:
        return
    last, first = before.text.rpartition("\n")[2], after.text.partition("\n")[0]
    if not first or first != last:
        return
    longer = before if before.text.count("\n") > after.text.count("\n") else after
    target = longer if "\n" in longer.text else (after if longer is before else before)
    if "\n" in target.text:
        if target is before:
            before.text = before.text[:-len(last)].rstrip("\n")
        else:
            after.text = after.text[len(first):].lstrip("\n")


def _settle(block: Block, failed: bool) -> None:
    block.source = "vision"
    if failed:
        block.missing = True
        block.text = f"[未识别：{UNREAD.get(block.kind, '内容')}]"


def _read(reader, image: Image.Image) -> str | None:
    """A reader's answer for one image: '' when it found nothing there, None when there is
    no reader or it failed, so one failing block never aborts the page."""
    if reader is None:
        return None
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    try:
        return (reader(base64.b64encode(buffer.getvalue()).decode("ascii")) or "").strip()
    except OffPeakEnded:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning(f"版面区块识别失败: {e}")
        return None


def _lines(page, stamps) -> list:
    """Text-layer lines of a page as (box, text), top-down, without the stamps printed over them."""
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", ()):
            kept, text, gap = [], "", False
            for span in line["spans"]:
                if _keys(span["bbox"], span["text"]) & stamps:
                    gap = bool(text)              # a stamp taken out between two words
                    continue
                word = _space(span["text"])
                if not word:
                    text += span["text"]          # a span may hold nothing but the space between two words
                else:
                    if gap and not span["text"][:1].isspace() and text[-1:].isascii() and word[:1].isascii():
                        text += " "
                    text += span["text"]
                    kept.append(span["bbox"])
                gap = False
            text = _space(text)
            if text:
                lines.append((_union(kept), text))
    return sorted(lines, key=lambda item: (item[0][1], item[0][0]))


def _owners(regions, lines) -> list:
    """Index of the smallest region holding each line's centre; None when no region does."""
    owners = []
    for box, _ in lines:
        x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        inside = [i for i, r in enumerate(regions) if r.box[0] <= x <= r.box[2] and r.box[1] <= y <= r.box[3]]
        owners.append(min(inside, key=lambda i: _area(regions[i].box)) if inside else None)
    return owners


def _merge(regions) -> list:
    """Join line-high blocks into paragraphs: a detector may box every line of a paragraph.
    A line is as tall as the short fifth of the text blocks, since on other pages the
    detector already boxes whole paragraphs."""
    heights = sorted(r.box[3] - r.box[1] for r in regions if r.kind in ("text", "list"))
    if len(heights) < 3:
        return regions
    line = heights[len(heights) // 5]
    merged = []
    for region in sorted(regions, key=lambda r: (r.box[1], r.box[0])):
        for index in range(len(merged) - 1, -1, -1):
            host = merged[index]
            if host.kind == region.kind and region.kind in FLOW and _stacked(host.box, region.box, line):
                merged[index] = replace(host, box=(min(host.box[0], region.box[0]), min(host.box[1], region.box[1]),
                                                   max(host.box[2], region.box[2]), max(host.box[3], region.box[3])))
                break
        else:
            merged.append(region)
    return merged


def _stacked(a, b, line) -> bool:
    """Same column and at most half a line apart, one of them being a single line."""
    overlap = min(a[2], b[2]) - max(a[0], b[0])
    gap = max(a[1] - b[3], b[1] - a[3], 0)
    return (overlap >= 0.6 * min(a[2] - a[0], b[2] - b[0]) and gap <= 0.5 * line
            and min(a[3] - a[1], b[3] - b[1]) <= 1.8 * line)


def _unrepeat(work: dict) -> None:
    """Drop what a page says twice: a block that a larger table block already carries (a
    detector may box the rows of a table and the table itself), and a block whose words
    were read before it (two boxes over one caption)."""
    tables = [(block, _flat(block.text)) for block in work["blocks"] if block.kind == "table" and block.text]
    seen, kept = set(), []
    for block in work["blocks"]:
        flat = _flat(block.text)
        if block.text and (flat in seen or any(
                table is not block and len(flat) < len(text) and flat in text
                and _overlap(table.box, block.box) >= 0.8 * _area(block.box) for table, text in tables)):
            continue
        if len(flat) > 3:
            seen.add(flat)
        kept.append(block)
    work["blocks"] = kept


def _containers(regions, textless) -> list:
    """Settle a box that holds other boxes, as when a detector draws a list around its items.
    Where the text layer gives the lines, the inner boxes keep them. On a page without one
    the outer box is read instead of several items: its crop cuts no line at the edges."""
    def holds(outer, inner):
        return (outer is not inner and outer.kind in FLOW and outer.kind != "title"
                and inner.kind in FLOW + NOTE and inner.kind != "title"
                and _area(inner.box) < _area(outer.box)
                and _overlap(outer.box, inner.box) >= 0.8 * _area(inner.box))

    drop = set()
    for outer in regions:
        inner = [other for other in regions if holds(outer, other)]
        if inner and textless and len(inner) >= 2:
            drop.update(id(box) for box in inner)
        elif inner:
            drop.add(id(outer))
    return [r for r in regions if id(r) not in drop]


def _running(pages, heights) -> list:
    """Per page, a flag per region for what sits at the same spot of a page margin on most
    pages: a distributor's banner or stamp is not content, whatever label the detector
    gave it. Only the margins count, so pages that share one layout keep their tables
    and titles."""
    flags = []
    for regions, height in zip(pages, heights):
        flags.append([len(pages) > 1 and (r.box[3] <= MARGIN * height or r.box[1] >= (1 - MARGIN) * height)
                      and sum(any(_same_spot(r, o) for o in others) for others in pages) * 2 > len(pages)
                      for r in regions])
    return flags


def _same_spot(a: Region, b: Region) -> bool:
    close = all(abs((a.box[i] + a.box[i + 2]) - (b.box[i] + b.box[i + 2])) <= 5 for i in (0, 1))
    sized = all(abs((a.box[i + 2] - a.box[i]) - (b.box[i + 2] - b.box[i])) <= 0.03 * (a.box[i + 2] - a.box[i])
                for i in (0, 1))
    return close and sized


def _stamps(marks) -> set:
    """Keys of the text printed at the same place on nearly every page: a stamp laid over
    the whole document. The text alone does not make a stamp, or a source line under every
    chart of a deck would vanish."""
    counts = Counter()
    for mark in marks:
        keys = set()
        for block in mark["blocks"]:
            for line in block.get("lines", ()):
                for span in line["spans"]:
                    keys |= _keys(span["bbox"], span["text"])
        counts.update(keys)
    # Three pages at least: on two, a sentence that appears twice is still content.
    return {key for key, count in counts.items() if len(marks) >= 3 and count * 10 >= 9 * len(marks)}


def _keys(box, text) -> set:
    """Four cells around a span's centre, so a stamp that shifts a little between pages
    still shares one of them."""
    text = _space(text)
    if not text:
        return set()
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return {(text, cx, cy) for cx in {int(x // 8), int((x + 4) // 8)} for cy in {int(y // 8), int((y + 4) // 8)}}


def _has_text(mark, stamps) -> bool:
    """Whether a page's text layer holds anything that is not a stamp."""
    return any(span["text"].strip() and not _keys(span["bbox"], span["text"]) & stamps
               for block in mark["blocks"] for line in block.get("lines", ()) for span in line["spans"])


def _furniture(line, bands) -> bool:
    """A page number, or a stray line inside the strip of a header or a footer."""
    box, text = line
    return bool(_PAGE_NUMBER.match(text)) or any(top - 6 <= (box[1] + box[3]) / 2 <= bottom + 6 for top, bottom in bands)


def _group(lines) -> list:
    """One box per run of neighbouring lines."""
    groups = []
    for line in sorted(lines, key=lambda item: (item[0][1], item[0][0])):
        box = line[0]
        if groups and box[1] - groups[-1][3] <= 1.5 * (box[3] - box[1]) and _overlap(groups[-1], box) >= 0.3 * _area(box):
            groups[-1] = _union([groups[-1], box])
        else:
            groups.append(box)
    return groups


def _prose(kind, lines) -> str:
    """Text of a region: wrapped lines join; bullets, list items and a line that sits a
    paragraph gap below the previous one start a new line."""
    if kind == "list":
        return "\n".join(_space(text) for _, text in lines).strip()
    out, bottom = "", None
    for box, text in lines:
        text = _space(text)
        if not text:
            continue
        gap = bottom is not None and box[1] - bottom > 0.6 * (box[3] - box[1])
        if not out or gap or _BULLET.match(text):
            out += ("\n" if out else "") + text
        else:
            out += (" " if out[-1].isascii() and text[0].isascii() else "") + text
        bottom = box[3] if bottom is None else max(bottom, box[3])
    return out.strip()


def _json(block: Block) -> dict:
    data = asdict(block)
    del data["id"]
    if block.cells is None:
        del data["cells"], data["header_rows"]
    return {"id": block.id, **data}


def _table(page, box, stamps) -> tuple[list[list[str]], int]:
    """A table region as rows of cells, and how many of its leading rows are header rows.

    The cells come from where the text layer puts its words, not from the rules PyMuPDF
    finds: a broker table often has rules under its header and none under its body, and a
    grid read from the rules keeps a fraction of the table. Words on one baseline form a
    row; numbers that share a right edge and labels that share a left edge form a column.
    Header rows take no part in finding the columns, so a label spanning several columns
    cannot fuse them; they lend their labels to the nearest column instead. Every word of
    the region lands in a cell, so nothing the detector framed as a table is swallowed."""
    import fitz

    clip = fitz.Rect(box)
    marks = [_squash(key[0]) for key in stamps]
    words = [w for w in page.get_text("words", clip=clip)
             if clip.contains(((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)) and not _stamp(w[4], marks)]
    if not words:
        return [], 0
    words.sort(key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    height = statistics.median(w[3] - w[1] for w in words)
    lines, top = [], None
    for word in words:
        middle = (word[1] + word[3]) / 2
        if top is None or middle - top > 0.5 * height:
            lines.append([])
            top = middle
        lines[-1].append(word)
    heights = [statistics.median(w[3] - w[1] for w in line) for line in lines]
    rows = [_cells(line, size) for line, size in zip(lines, heights)]
    # Rows of labels stand above the first row of quantities; a box of label-and-value rows
    # has no such row and no header.
    first = next((index for index, cells in enumerate(rows) if _data_row(cells, heights[index])), len(rows))
    header = min(first, 3) if first < len(rows) else 0

    groups, owner = [], {}
    for index, cells in enumerate(rows):
        if index < header:
            continue
        for cell in cells:
            edge = cell["x1"] if cell["number"] else cell["x0"]
            near = [g for g in groups if abs(g["edge"] - edge) <= 2.5 and index not in g["rows"]]
            if near:
                group = min(near, key=lambda g: abs(g["edge"] - edge))
            else:
                group = {"edge": edge, "x0": cell["x0"], "x1": cell["x1"], "rows": set()}
                groups.append(group)
            group["rows"].add(index)
            group["x0"], group["x1"] = min(group["x0"], cell["x0"]), max(group["x1"], cell["x1"])
            owner[id(cell)] = group
    for index in range(header, len(rows)):
        folded = _fold_labels(rows[index], owner, heights[index])
        owner = {cell: group for cell, group in owner.items()
                 if not any(cell is dropped for dropped in rows[index] if all(dropped is not kept for kept in folded))}
        rows[index] = folded
    live = {id(group) for group in owner.values()}
    groups = [group for group in groups if id(group) in live]
    # Two columns that never share a row and cover the same stretch of paper are one column
    # seen twice, as years written 2024 and 2025E in the stub of a table laid out sideways.
    joined = True
    while joined:
        joined = False
        for first_group, second in combinations(groups, 2):
            if first_group["rows"] & second["rows"]:
                continue
            overlap = min(first_group["x1"], second["x1"]) - max(first_group["x0"], second["x0"])
            if overlap >= 0.6 * min(first_group["x1"] - first_group["x0"], second["x1"] - second["x0"]):
                first_group.update(rows=first_group["rows"] | second["rows"], x0=min(first_group["x0"], second["x0"]),
                                   x1=max(first_group["x1"], second["x1"]))
                groups.remove(second)
                owner = {cell: first_group if group is second else group for cell, group in owner.items()}
                joined = True
                break
    columns = sorted(groups, key=lambda g: (g["x0"], g["x1"]))
    seat = {id(group): number for number, group in enumerate(columns)}
    table = [[""] * len(columns) for _ in rows]
    for index, cells in enumerate(rows):
        for cell in cells:
            if index < header:
                number = min(range(len(columns)),
                             key=lambda n: (_gap(cell, columns[n]), abs(_middle(cell) - _middle(columns[n]))))
            else:
                number = seat[id(owner[id(cell)])]
            table[index][number] = (table[index][number] + " " + cell["text"]).strip()
    table = [row for row in table if any(row)]
    used = [number for number in range(len(columns)) if any(row[number] for row in table)]
    return [[row[number] for number in used] for row in table], header if len(table) > 1 else 0


def _fold_labels(cells, owner, height) -> list:
    """Put back the numbers that are part of a label, as the 24 and 2026 of '(Nov 24, 2026)':
    a number found in this row alone, set as close to a run of words as its other words."""
    kept = []
    for position, cell in enumerate(cells):
        left = kept[-1] if kept else None
        right = next((c for c in cells[position + 1:] if not c["number"]), None)
        if cell["number"] and len(owner[id(cell)]["rows"]) == 1:
            close = left is not None and not left["number"] and cell["x0"] - left["x1"] <= 0.35 * height
            opens = left is not None and left["text"].endswith(("(", ",", ";", ":"))
            many = left is not None and len(left["text"].split()) >= 2
            joined = right is not None and right["x0"] - cell["x1"] <= 0.35 * height
            if close and (opens or many):
                left.update(text=f'{left["text"]} {cell["text"]}', x1=cell["x1"])
                continue
            if joined and not close:
                right.update(text=f'{cell["text"]} {right["text"]}', x0=cell["x0"])
                continue
        kept.append(cell)
    return kept


def _stamp(word, marks) -> bool:
    """Whether a word of a table is a stamp or a piece of one. Where a stamp crosses a cell
    border it is cut in two, so a piece of a stamp's text counts; a word too short to be a
    piece does not."""
    word = _squash(word)
    return any(word == mark or len(word) >= 3 and word in mark for mark in marks)


def _cells(line, height) -> list:
    """The cells of one table row: every number on its own, words that sit close together as one label."""
    words = sorted(line, key=lambda w: w[0])
    cells, run, mark = [], None, ""
    for position, word in enumerate(words):
        x0, y0, x1, y1, text = word[:5]
        following = words[position + 1] if position + 1 < len(words) else None
        text = _space(text)
        # A currency sign printed as a word of its own opens the number after it; a unit
        # printed as a word of its own closes the number before it. Neither is a column.
        if cells and cells[-1] is not run and cells[-1]["number"] and _UNIT.fullmatch(text) and x0 - cells[-1]["x1"] <= 0.6 * height:
            cells[-1].update(text=cells[-1]["text"] + text, x1=x1)
            continue
        ahead = following is not None and following[0] - x1 <= height
        if (_CURRENCY.fullmatch(text) and ahead
                and (_NUMBER_CELL.fullmatch(_space(following[4])) or _PLACEHOLDER.fullmatch(_space(following[4])))):
            mark = f"{mark} {text}".strip()
            continue
        # A footnote mark is a symbol, or a digit printed smaller than the row's other words.
        if _MARKER.fullmatch(text) and (not text.isdigit() or y1 - y0 < 0.85 * height):
            if following is not None and following[0] - x1 <= 1.5:
                mark = f"{mark} {text}".strip()        # it opens the cell that follows
            elif cells or run:
                (run or cells[-1])["text"] += " " + text   # it closes the cell before
            continue
        text = f"{mark} {text}".strip()
        mark = ""
        if _NUMBER_CELL.fullmatch(text) or _PLACEHOLDER.fullmatch(text):
            if run:
                cells.append(run)
                run = None
            cells.append({"number": True, "x0": x0, "x1": x1, "text": text})
        elif run and x0 - run["x1"] <= 0.35 * height:
            run.update(text=f'{run["text"]} {text}', x1=x1)
        else:
            if run:
                cells.append(run)
            run = {"number": False, "x0": x0, "x1": x1, "text": text}
    if run:
        cells.append(run)
    return cells


def _data_row(cells, height) -> bool:
    """A row of quantities rather than labels: bare years are labels, as in a header, and so
    is a number set inside a label, as the 24 of '(Nov 24, 2026)'."""
    quantities = 0
    for position, cell in enumerate(cells):
        left = cells[position - 1] if position else None
        in_label = left is not None and not left["number"] and cell["x0"] - left["x1"] <= 0.35 * height
        quantities += cell["number"] and not _YEAR.fullmatch(cell["text"]) and not in_label
    return quantities >= 2


def _gap(a, b) -> float:
    return max(0.0, a["x0"] - b["x1"], b["x0"] - a["x1"])


def _middle(a) -> float:
    return (a["x0"] + a["x1"]) / 2


def _table_text(text) -> str:
    """A reader's table as 'a | b | c' rows; markdown decoration is dropped."""
    rows = []
    for line in text.splitlines():
        line = line.strip().strip("`").strip()
        if not line or set(line) <= set("|-:+= "):
            continue
        cells = [" ".join(cell.split()) for cell in line.strip("|").split("|")] if "|" in line else [" ".join(line.split())]
        rows.append(" | ".join(cells))
    return "\n".join(rows)


def _numbered(text) -> dict:
    """A '【n】…' answer as {n: text}; an answer without markers counts as one block."""
    parts = _NUMBERED.split(text.replace("**", ""))
    if len(parts) == 1:
        return {1: text.strip()} if text.strip() else {}
    found = {}
    for number, body in zip(parts[1::2], parts[2::2]):
        found.setdefault(int(number), body.strip().lstrip("：:").strip())
    return found


def _crop(page, box) -> Image.Image:
    """PNG crop of a box with a small margin, kept inside the page."""
    import fitz

    rect = fitz.Rect(box) + (-3, -3, 3, 3)
    rect &= page.rect
    pix = page.get_pixmap(clip=rect, dpi=CROP_DPI)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _blank(page) -> bool:
    """Whether a page renders without a mark, so a reader is not asked about empty paper."""
    pix = page.get_pixmap(dpi=20)
    return min(pix.samples) >= 245


def _chunks(pairs) -> list:
    """(block, crop) pairs grouped so that no stitched image grows taller than one page."""
    groups, group, height = [], [], 0
    for block, crop in pairs:
        if group and height + crop.height + STITCH_BAR > STITCH_HEIGHT:
            groups.append(group)
            group, height = [], 0
        group.append((block, crop))
        height += crop.height + STITCH_BAR
    return [*groups, group] if group else groups


def _stitch(crops) -> Image.Image:
    """Stack block crops vertically, each behind a rule that carries its number."""
    width = max(crop.width for crop in crops)
    image = Image.new("RGB", (width, sum(crop.height + STITCH_BAR for crop in crops)), "white")
    draw, font, top = ImageDraw.Draw(image), ImageFont.load_default(size=22), 0
    for number, crop in enumerate(crops, 1):
        draw.line((0, top + STITCH_BAR // 2, width, top + STITCH_BAR // 2), fill="gray", width=2)
        draw.text((6, top + 5), f"--- [{number}] ---", fill="black", font=font)
        image.paste(crop, (0, top + STITCH_BAR))
        top += crop.height + STITCH_BAR
    return image


def _space(text) -> str:
    return " ".join(text.split())


def _squash(text) -> str:
    return "".join(str(text or "").split())


def _flat(text) -> str:
    return "".join(text.split()).replace("|", "")


def _area(box) -> float:
    return max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])


def _overlap(a, b) -> float:
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def _union(boxes) -> tuple:
    boxes = list(boxes)
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
