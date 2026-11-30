"""Report structure v1.0: the parsed blocks of a report into findings a program has checked.

The model reads and names; it never carries a number of its own. It says which block holds
the rating, which table is the forecast and which of its rows is EPS, copying every label and
number from a block. The program then looks for each copied label and number where the block
has it before anything is stored. What cannot be found is dropped, never corrected.
"""
import json
import os
import re
import time
from pathlib import Path

from core.json_response import parse_json_response
from core.logger import get_logger
from core.observability import observed, task_progress
from skills.report.prompts import (
    REPORT_CATALYSTS_PROMPT, REPORT_FINANCIAL_TABLE_PROMPT, REPORT_PLAN_PROMPT,
    REPORT_REVISION_TABLE_PROMPT, REPORT_THESIS_PROMPT,
)
from tools.finance import report_analysis, report_doc, report_parse

logger = get_logger(__name__)

SCHEMA_VERSION, EXTRACTOR = "v1.0", "structure-v1.0"
MARKETS = ("A股", "H股", "TW股", "日股", "韩股", "美股", "欧洲股", "东南亚股", "宏观", "商品", "行业", "其他")
REPORT_TYPES = ("company", "industry", "macro", "strategy", "commodity", "other")
ROLES = ("primary", "peer", "segment")
METRICS = ("revenue", "operating_profit", "net_profit", "eps", "bps", "roe", "ebitda", "gross_margin", "net_margin", "other")
TABLE_TYPES = ("forecast", "history", "estimates", "revisions", "valuation", "rating_list", "disclosure", "other")
FINANCIAL_TABLES = ("forecast", "history")
# What a row of numbers is: the firm's forecast, its earlier one, market consensus, or what happened.
ROW_KINDS = ("estimate", "previous", "consensus", "actual")
HEAD_ROWS, TABLE_ROWS, TABLE_CHARS = 3, 40, 12000
_FISCAL = re.compile(r"FY\s?(\d{2,4})", re.I)
_MONTH_YEAR = re.compile(r"\d{1,2}/(\d{2,4})")
_QUARTER = re.compile(r"([1-4])\s?Q\s?(\d{2,4})", re.I)
_HALF = re.compile(r"([12])\s?H\s?(\d{2,4})", re.I)
_YEAR = re.compile(r"(?:19|20)\d{2}")
_NUMBER = re.compile(r"\d[\d,.]*")
_CURRENCY = re.compile(r"[A-Z]{3}")


@observed("report_structure", "闲时研报结构化")
def structure_report(report_id) -> bool:
    """Read the report's parsed blocks into its structured document and numeric facts.

    False when there is nothing to read: no report, or no parse and no detector to make one.
    A document already read from the current parse by this extractor is left as it is.
    """
    from harness.llm import get_extract_llm
    from skills.report.parse import kept_pages, parse_report

    row = report_analysis.load_report(report_id)
    path = (row or {}).get("file_path") or ""
    if not row or not path.lower().endswith(".pdf") or not Path(path).is_file():
        return False
    parse_report(report_id)                # keeps the parse current; False still leaves a stored parse usable
    stored = report_parse.load_parse(report_id)
    pages = kept_pages(stored, os.path.getsize(path)) if stored else []
    if not pages:
        logger.info(f"研报 #{report_id} 没有版面解析结果, 未做结构化")
        return False
    saved = report_doc.load_doc(report_id)
    if saved and saved["extractor"] == EXTRACTOR and saved["created_at"] >= stored["created_at"]:
        return True
    task_progress(f"研报 #{report_id} 结构化")
    blocks, order = _index(pages)
    stats, start = {"calls": 0}, time.perf_counter()
    published = str(row.get("publish_date") or "")[:4]
    llm = get_extract_llm(timeout=180)
    title = row.get("title") or row.get("file_name") or f"#{report_id}"

    plan = _plan(_ask(llm, REPORT_PLAN_PROMPT + "\n\n" + _plan_input(title, blocks), stats), blocks, stats)
    compared = ("revisions", "estimates")
    tables = [entry for entry in plan.pop("tables") if entry["type"] in FINANCIAL_TABLES + compared][:4]
    financial, revisions = [], []
    for entry in tables:
        compared_table = entry["type"] in compared
        table = _ask(llm, (REPORT_REVISION_TABLE_PROMPT if compared_table else REPORT_FINANCIAL_TABLE_PROMPT)
                     + "\n\n" + _table_input(blocks[entry["block"]], blocks, order), stats)
        read = _revision_table(table, blocks[entry["block"]], stats) if compared_table \
            else _financial_table(table, blocks[entry["block"]], stats, entry["type"], published)
        (revisions if compared_table else financial).append({**read, "role": entry["role"]})
    reading = _expand(plan["thesis"] + plan["cover"], blocks, order)
    thesis = _thesis(_ask(llm, REPORT_THESIS_PROMPT + "\n\n" + _blocks_input(reading, blocks, 9000), stats), blocks, stats) \
        if reading else {"summary": None, "key_points": []}
    catalysts, risks = _expand(plan["catalysts"], blocks, order), _expand(plan["risks"], blocks, order)
    labels = {block_id: "catalyst" for block_id in catalysts} | {block_id: "risk" for block_id in risks}
    events = _events(_ask(llm, REPORT_CATALYSTS_PROMPT + "\n\n"
                          + _blocks_input(catalysts + risks, blocks, 14000, labels), stats), blocks, stats) \
        if catalysts or risks else {"catalysts": [], "risks": []}
    doc = {
        "report": {"title": title, "type": plan["type"], "language": plan["language"], "subjects": plan["subjects"],
                   "rating": plan["rating"], "target_price": plan["target_price"],
                   "broker": row.get("org_name"), "published": str(row.get("publish_date") or "") or None},
        "thesis": thesis,
        "financials": financial,
        "revisions": revisions,
        "catalysts": events["catalysts"],
        "risks": events["risks"],
    }
    stats["seconds"] = round(time.perf_counter() - start, 1)
    report_doc.save_doc(report_id, SCHEMA_VERSION, EXTRACTOR, llm.model, doc, stats)
    report_doc.replace_facts(report_id, _facts(report_id, doc))
    task_progress(f"研报 #{report_id} 结构化完成", kept=stats.get("numbers_kept", 0), dropped=stats.get("numbers_dropped", 0))
    return True


# ---- what the model is shown ----

def _index(pages) -> tuple:
    """Blocks by id, each with its page, and the ids of each page in reading order."""
    blocks = {block["id"]: {**block, "page": page["page"]} for page in pages for block in page["blocks"]}
    return blocks, {page["page"]: [block["id"] for block in page["blocks"]] for page in pages}


def _plan_input(title, blocks) -> str:
    order = sorted(blocks.values(), key=lambda block: block["id"])
    cover, size = [], 0
    for block in order:
        if block["page"] == 1 and block["kind"] in ("text", "title", "list", "aside_text") and not block["missing"]:
            line = _shown(block, 600)
            if size + len(line) > 3500:
                break
            cover.append(line)
            size += len(line)
    titles = [_shown(block, 80) for block in order if block["kind"] == "title" and not block["missing"]][:120]
    tables = [f"[{block['id']}] 第{block['page']}页 {len(block['cells'])}行 | {' | '.join(block['cells'][0])[:160]}"
              f" | {' | '.join(block['cells'][1])[:120]}"
              for block in order if block["kind"] == "table" and len(block.get("cells") or []) >= 3][:60]
    return (f"研报标题: {title}\n\n首页文字:\n" + "\n".join(cover) + "\n\n各页的标题块:\n" + "\n".join(titles)
            + "\n\n表格 (编号 页码 行数 | 第一行 | 第二行):\n" + "\n".join(tables))


def _table_input(block, blocks, order) -> str:
    """A table as the model sees it: the caption above it and the notes under it, then its rows.
    The notes matter: they say what a footnote mark on a row means, as in '**' for the firm's
    own estimates and '§' for consensus numbers."""
    ids, at = order[block["page"]], order[block["page"]].index(block["id"])
    caption = [blocks[i]["text"] for i in ids[max(0, at - 2):at] if blocks[i]["kind"] in ("table_caption", "title")]
    notes = [blocks[i]["text"] for i in ids[at + 1:at + 5] if blocks[i]["kind"] == "table_footnote"]
    rows = "\n".join(json.dumps(row[:TABLE_ROWS], ensure_ascii=False) for row in block["cells"][:TABLE_ROWS])
    return f"表题: {' / '.join(caption) or '无'}\n表注: {' / '.join(notes) or '无'}\n表格行:\n{rows}"[:TABLE_CHARS]


def _expand(ids, blocks, order) -> list:
    """The picked blocks and, under a picked title, the blocks of its section up to the next title:
    a heading chosen for its subject is only a name until what follows it is read."""
    expanded = []
    for block_id in dict.fromkeys(ids):
        block = blocks.get(block_id)
        if block is None:
            continue
        expanded.append(block_id)
        if block["kind"] == "title":
            following, at = order[block["page"]], order[block["page"]].index(block_id)
            for later in following[at + 1:]:
                if blocks[later]["kind"] == "title":
                    break
                expanded.append(later)
    return expanded


def _blocks_input(ids, blocks, limit, labels=None) -> str:
    """Blocks as the model sees them, each behind its id and, with ``labels``, the kind it was picked as."""
    lines, size = [], 0
    for block_id in dict.fromkeys(ids):
        block = blocks.get(block_id)
        if block is None or block["missing"]:
            continue
        label = (labels or {}).get(block_id)
        line = f"[{label + ' ' if label else ''}{block_id}] {_space(block['text'])}"
        if size + len(line) > limit:
            break
        lines.append(line)
        size += len(line)
    return "\n".join(lines)


def _shown(block, limit) -> str:
    return f"[{block['id']}] {_space(block['text'])[:limit]}"


# ---- the readings, each checked against its block ----

def _plan(data, blocks, stats) -> dict:
    """The map of the report; whatever points outside the parsed blocks is left out."""
    ids = lambda values: [v for v in (values if isinstance(values, list) else []) if isinstance(v, str)]  # noqa: E731
    subjects = []
    for item in data.get("subjects") or []:
        if isinstance(item, dict) and _text(item.get("name")):
            subjects.append({"name": _text(item.get("name")), "ticker": _ticker(item.get("ticker")),
                             "market": item["market"] if item.get("market") in MARKETS else "其他",
                             "role": item["role"] if item.get("role") in ROLES else "peer"})
    tables = [{"block": item["block"], "role": item.get("role") if item.get("role") in ROLES else "primary",
               "type": item["type"] if item.get("type") in TABLE_TYPES else "other"}
              for item in data.get("tables") or []
              if isinstance(item, dict) and blocks.get(item.get("block"), {}).get("kind") == "table"]
    return {
        "type": data.get("report_type") if data.get("report_type") in REPORT_TYPES else "other",
        "language": data.get("language") if data.get("language") in ("zh", "en") else None,
        "subjects": subjects[:8],
        "rating": _rating(data.get("rating"), blocks, stats),
        "target_price": _target_price(data.get("target_price"), blocks, stats),
        "tables": tables,
        "thesis": [i for i in ids(data.get("thesis_blocks")) if i in blocks][:8],
        "cover": [block["id"] for block in sorted(blocks.values(), key=lambda b: b["id"])
                  if block["page"] == 1 and block["kind"] in ("text", "title") and not block["missing"]][:12],
        "catalysts": [i for i in ids(data.get("catalyst_blocks")) if i in blocks][:6],
        "risks": [i for i in ids(data.get("risk_blocks")) if i in blocks][:6],
    }


def _rating(finding, blocks, stats):
    if not isinstance(finding, dict) or not _text(finding.get("current")):
        return None
    anchor = _anchored(finding, blocks, _text(finding["current"]))
    if anchor is None:
        stats["rating_dropped"] = stats.get("rating_dropped", 0) + 1
        return None
    previous = _text(finding.get("previous"))
    return {"current": _text(finding["current"]), "previous": previous or None, "anchors": [anchor]}


def _target_price(finding, blocks, stats):
    if not isinstance(finding, dict) or _value(finding.get("current")) is None:
        return None
    anchor = _anchored(finding, blocks, _digits(finding["current"]))
    if anchor is None:
        stats["price_dropped"] = stats.get("price_dropped", 0) + 1
        return None
    currency = finding.get("currency")
    return {"current": _value(finding["current"]), "previous": _value(finding.get("previous")),
            "currency": currency if isinstance(currency, str) and _CURRENCY.fullmatch(currency.upper()) else None,
            "anchors": [anchor]}


def _anchored(finding, blocks, must_hold) -> dict | None:
    """The anchor of a finding once its quote is found in its block and the quote holds what the finding claims."""
    block, quote = blocks.get(finding.get("block")), _space(finding.get("quote") or "")
    if not block or len(_squash(quote)) < 6 or _squash(quote) not in _squash(block["text"]):
        return None
    if must_hold and _squash(must_hold).casefold() not in _squash(quote).casefold():
        return None
    return {"block": block["id"], "page": block["page"], "quote": quote}


def _financial_table(data, block, stats, table_type, published="") -> dict:
    """Forecast rows whose every number sits where the table has that metric meet that period.

    A row can be marked as consensus numbers or as the firm's earlier forecast, which the
    notes under the table usually explain; such a row keeps that mark for every period. A
    period marked neither actual nor estimate is read from the calendar: a year before the
    report came out is over and done, from that year on it is still a forecast.
    """
    fallback = "estimate" if table_type == "forecast" else "actual"

    def unmarked(key):
        year = re.search(r"(?:19|20)\d{2}", key or "")
        if not year or not published.isdigit():
            return fallback
        return "actual" if int(year.group()) < int(published) else "estimate"

    items = []
    for item in data.get("items") or []:
        row = item.get("kind") if item.get("kind") in ROW_KINDS else None
        series = _series(item, block, stats, row, unmarked)
        if series:
            items.append({"metric": item.get("metric") if item.get("metric") in METRICS else "other",
                          "metric_raw": _text(item.get("metric_raw")), "basis": _text(item.get("basis")), "series": series})
    return {"table": block["id"], "page": block["page"], "currency": _code(data.get("currency")), "unit": _text(data.get("unit")),
            "items": items}


def _series(item, block, stats, row, unmarked) -> list:
    """The numbers of one row; a dash is a cell with nothing to read, so it is passed over."""
    cells, series = block["cells"], []
    for point in item.get("series") or []:
        if not isinstance(point, dict) or not _placed(cells, block["header_rows"], item.get("metric_raw"), point.get("period"), point.get("value")):
            stats["numbers_dropped"] = stats.get("numbers_dropped", 0) + 1
            continue
        raw = _space(point["value"])
        if _value(raw) is None:
            continue
        key, kind = _period(point.get("period"))
        series.append({"period": _text(point.get("period")), "period_key": key,
                       "kind": row if row in ("consensus", "previous") else kind or unmarked(key),
                       "value": _value(raw), "value_raw": raw, "unit": _unit(raw),
                       "anchors": [{"block": block["id"], "page": block["page"], "quote": raw}]})
    stats["numbers_kept"] = stats.get("numbers_kept", 0) + len(series)
    return series


def _revision_table(data, block, stats) -> dict:
    """Old and new values of a forecast, each found where the table has that metric meet that period."""
    before_kind = "previous" if data.get("compares") == "previous" else "consensus"
    items = []
    for item in data.get("items") or []:
        series = []
        for point in item.get("series") or []:
            same = (block["cells"], block["header_rows"], item.get("metric_raw"), point.get("period")) if isinstance(point, dict) else ()
            if not same or not (_placed(*same, point.get("after")) and _placed(*same, point.get("before"))):
                stats["numbers_dropped"] = stats.get("numbers_dropped", 0) + 1
                continue
            key, _ = _period(point.get("period"))
            before, after = _space(point["before"]), _space(point["after"])
            series.append({"period": _text(point.get("period")), "period_key": key,
                           "before": {"value": _value(before), "value_raw": before, "kind": before_kind},
                           "after": {"value": _value(after), "value_raw": after, "kind": "estimate"},
                           "change": _text(point.get("change")) or None,
                           "anchors": [{"block": block["id"], "page": block["page"], "quote": f"{before} | {after}"}]})
        stats["numbers_kept"] = stats.get("numbers_kept", 0) + len(series)
        if series:
            items.append({"metric": item.get("metric") if item.get("metric") in METRICS else "other",
                          "metric_raw": _text(item.get("metric_raw")), "basis": _text(item.get("basis")), "series": series})
    return {"table": block["id"], "page": block["page"], "compares": before_kind,
            "currency": _code(data.get("currency")), "unit": _text(data.get("unit")), "items": items}


def _placed(cells, header, metric, period, value) -> bool:
    """Whether the table prints ``value`` where the row (or column) labelled ``metric`` meets the one labelled ``period``."""
    metric, period, value = _squash(metric), _squash(period), _squash(value)
    if not metric or not period or not value or not cells:
        return False
    head = cells[:min(HEAD_ROWS, max(1, header))]
    across = any(metric in [_squash(cell) for cell in row] for row in head)     # laid out sideways: metrics head the columns
    body = cells[len(head):] if across else cells
    if across:
        columns = [c for row in head for c, cell in enumerate(row) if _squash(cell) == metric]
        return any(_squash(row[0]) == period for row in body if any(c < len(row) and _squash(row[c]) == value for c in columns))
    rows = [row for row in body if metric in [_squash(cell) for cell in row]]
    columns = [c for row in head for c, cell in enumerate(row) if _squash(cell) == period]
    return any(c < len(row) and _squash(row[c]) == value for row in rows for c in columns)


def _thesis(data, blocks, stats) -> dict:
    return {"summary": _text(data.get("summary"), 600) or None,
            "key_points": _findings(data.get("key_points"), blocks, stats, "text")}


def _events(data, blocks, stats) -> dict:
    return {"catalysts": _findings(data.get("catalysts"), blocks, stats, "what", ("when",)),
            "risks": _findings(data.get("risks"), blocks, stats, "risk", ("trigger",))}


def _findings(items, blocks, stats, text_key, extra=()) -> list:
    """Statements in Chinese whose every number appears in a quote the cited block holds."""
    kept = []
    for item in items or []:
        if not isinstance(item, dict) or not _text(item.get(text_key)):
            continue
        anchors, quotes = [], ""
        for source in item.get("anchors") or []:
            anchor = _anchored(source, blocks, None) if isinstance(source, dict) else None
            if anchor:
                anchors.append(anchor)
                quotes += " " + anchor["quote"]
        if not anchors or not set(_NUMBER.findall(item[text_key])) <= set(_NUMBER.findall(quotes)):
            stats["findings_dropped"] = stats.get("findings_dropped", 0) + 1
            continue
        kept.append({text_key: _text(item[text_key]), **{key: _text(item.get(key)) or None for key in extra}, "anchors": anchors})
    return kept


# ---- labels into keys ----

def _period(label) -> tuple:
    """(period key, estimate or actual) from a period label as printed; None where the label says neither."""
    label, upper = _space(label), _space(label).upper()
    kind = "estimate" if re.search(r"[0-9]E$|EST$|预测$|预计$", upper) else "actual" if re.search(r"[0-9]A$|ACTUAL$|实际$", upper) else None
    year = None
    for pattern, group in ((_YEAR, 0), (_FISCAL, 1), (_MONTH_YEAR, 1), (_QUARTER, 2), (_HALF, 2)):
        found = pattern.search(upper)
        if found:
            digits = found.group(group)                 # the year the label carries, in two or four digits
            year = digits if len(digits) == 4 else "20" + digits
            break
    if year is None:
        return None, None          # no year in the label: neither the period nor whether it is an estimate is known
    for pattern, mark in ((_QUARTER, "Q"), (_HALF, "H")):
        found = pattern.search(upper)
        if found:
            key = f"{year}{mark}{found.group(1)}"
            break
    else:
        key = f"CY{year}" if "CY" in upper else f"FY{year}"
    return key + ("E" if kind == "estimate" else "A" if kind == "actual" else ""), kind


def _value(text):
    """The number a cell prints, negative in parentheses; None for a dash or a word."""
    text = _space(text)
    if not re.search(r"\d", text):
        return None
    found = re.search(r"[+-]?\d+(?:\.\d+)?", text.replace(",", ""))
    if not found:
        return None
    value = float(found.group())
    return -value if text.startswith("(") and text.endswith(")") else value


def _facts(report_id, doc) -> list:
    """The numbers of the document as rows: the subject of each table is the report's primary subject."""
    primary = next((item for item in doc["report"]["subjects"] if item["role"] == "primary"), {})
    subject = primary.get("ticker") or primary.get("name") or doc["report"]["title"]
    facts = []
    price = doc["report"]["target_price"]
    for which, kind in (("current", "current"), ("previous", "previous")):
        if price and price.get(which) is not None:
            facts.append({"report_id": report_id, "fact_type": "target_price", "subject": subject, "metric": "target_price",
                          "period": "NA", "value": price[which], "currency": price.get("currency"), "kind": kind,
                          "dims": {}, "anchor": price["anchors"][0]["block"]})
    for group, fact_type in ((doc["financials"], "financial"), (doc["revisions"], "revision")):
        for table in group:
            for item in table["items"]:
                for point in item["series"]:
                    sides = (("before", point["before"]), ("after", point["after"])) if fact_type == "revision" \
                        else (("value", point),)
                    for _, side in sides:
                        if side.get("value") is None:
                            continue
                        dims = {"basis": item.get("basis"), "metric_raw": item["metric_raw"], "period_raw": point["period"],
                                "value_raw": side["value_raw"], "unit": side.get("unit") or table.get("unit"), "role": table.get("role")}
                        facts.append({"report_id": report_id, "fact_type": fact_type, "subject": subject, "metric": item["metric"],
                                      "period": point.get("period_key") or point["period"], "value": side["value"],
                                      "unit": dims["unit"], "currency": table.get("currency"), "kind": side["kind"], "dims": dims,
                                      "anchor": point["anchors"][0]["block"]})
    return facts


def _ask(llm, prompt, stats) -> dict:
    """One JSON answer from the model, asked for plainly once more when it came back in another shape."""
    stats["calls"] += 1
    data = parse_json_response(llm.invoke(prompt))
    if not isinstance(data, dict):
        stats["calls"] += 1
        data = parse_json_response(llm.invoke(prompt + "\n\n上一次回答不是合法的 JSON 对象。重新输出，只输出一个 JSON 对象。"))
    if not isinstance(data, dict):
        raise RuntimeError("结构化模型没有返回 JSON 对象")
    return data


def _text(value, limit=300):
    return " ".join(str(value).split())[:limit] if isinstance(value, str) and value.strip() else None


def _space(value) -> str:
    return " ".join(str(value or "").split())


def _squash(value) -> str:
    return "".join(str(value or "").split())


def _digits(value) -> str:
    return "".join(re.findall(r"[\d.]", str(value or "")))


def _code(value):
    value = _text(value)
    return value.upper() if value and _CURRENCY.fullmatch(value.upper()) else None


def _ticker(value):
    value = _text(value)
    return value.upper().replace(" ", "") if value and re.fullmatch(r"[A-Za-z0-9.\- ]{2,16}", value) else None


def _unit(raw) -> str | None:
    return "%" if raw.endswith("%") else "x" if raw.lower().endswith("x") else None
