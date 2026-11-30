import json
from unittest.mock import Mock

import pytest

from skills.report import prompts, structure
from skills.report.skill import ReportSkill
from tools.pdf.parse import PARSE_VERSION

TABLE = {
    "id": "p001b004", "kind": "table", "box": (40, 300, 360, 340), "score": 0.9, "source": "text_layer", "missing": False,
    "text": "Fiscal Year Ending | 12/25 | 12/26e | 12/27e\nEPS (US$)** | (0.25) | 0.08 | 0.18\nPrior EPS (US$)** | - | - | -\n"
            "Revenue, net (US$ mn) | 960 | 954 | 1,462",
    "cells": [["Fiscal Year Ending", "12/25", "12/26e", "12/27e"], ["EPS (US$)**", "(0.25)", "0.08", "0.18"],
              ["Prior EPS (US$)**", "-", "-", "-"], ["Revenue, net (US$ mn)", "960", "954", "1,462"]],
    "header_rows": 1,
}
COVER = "Stock Rating: Overweight. Price target HK$88.00. We expect revenue to grow 30% in 2026E on CDMO demand."
RISK = "Risks: slower order conversion; AIDD spending below expectation."
PAGES = [{"page": 1, "width": 595.0, "height": 842.0, "blocks": [
    {"id": "p001b001", "kind": "title", "box": (40, 60, 300, 90), "score": 0.9, "text": "Genscript: 增持ProBio股权",
     "source": "text_layer", "missing": False},
    {"id": "p001b002", "kind": "text", "box": (40, 100, 560, 200), "score": 0.9, "text": COVER,
     "source": "text_layer", "missing": False},
    {"id": "p001b003", "kind": "text", "box": (40, 500, 560, 540), "score": 0.9, "text": RISK,
     "source": "text_layer", "missing": False},
    TABLE,
]}]
PLAN = {
    "report_type": "company", "language": "en",
    "subjects": [{"name": "Genscript", "ticker": "1548.HK", "market": "H股", "role": "primary"},
                 {"name": "ProBio", "ticker": None, "market": "行业", "role": "segment"}],
    "rating": {"current": "Overweight", "previous": None, "block": "p001b002", "quote": "Stock Rating: Overweight."},
    "target_price": {"current": "88.00", "previous": None, "currency": "HKD", "block": "p001b002", "quote": "Price target HK$88.00."},
    "thesis_blocks": ["p001b002", "p999b001"],          # a block that does not exist is ignored
    "catalyst_blocks": ["p001b002"], "risk_blocks": ["p001b003"],
    "tables": [{"block": "p001b004", "type": "forecast", "role": "primary"},
               {"block": "p001b001", "type": "forecast", "role": "primary"}],   # not a table: ignored
}
FINANCIALS = {
    "currency": "USD", "unit": "US$ mn",
    "items": [
        {"metric_raw": "EPS (US$)**", "metric": "eps", "basis": "GAAP",
         "series": [{"period": "12/25", "value": "(0.25)"}, {"period": "12/26e", "value": "0.08"},
                    {"period": "12/27e", "value": "0.19"}]},                      # 0.19 is not in the table
        {"metric_raw": "EPS", "metric": "eps", "basis": None,                    # a label that is not a whole cell
         "series": [{"period": "12/26e", "value": "0.08"}]},
        {"metric_raw": "Revenue, net (US$ mn)", "metric": "revenue", "basis": None,
         "series": [{"period": "12/25", "value": "960"}, {"period": "12/26e", "value": "954"}]},
    ],
}
THESIS = {
    "summary": "增持ProBio股权，CDMO订单驱动增长。",
    "key_points": [
        {"text": "公司预计2026E营收增长30%", "anchors": [{"block": "p001b002", "quote": "We expect revenue to grow 30% in 2026E"}]},
        {"text": "目标价上涨45%", "anchors": [{"block": "p001b002", "quote": "on CDMO demand"}]},   # 45 is in no quote
        {"text": "没有出处的一句话", "anchors": [{"block": "p001b002", "quote": "this sentence is not in the block"}]},
    ],
}
EVENTS = {
    "catalysts": [{"what": "订单转化加快", "when": None,
                   "anchors": [{"block": "p001b002", "quote": "on CDMO demand"}]}],
    "risks": [{"risk": "订单转化慢于预期", "trigger": None,
               "anchors": [{"block": "p001b003", "quote": "slower order conversion"}]}],
}


class Model:
    """Answers by the prompt it is asked."""

    model = "test-model"

    def __init__(self, answers):
        self.answers, self.prompts = answers, []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        for opening, answer in self.answers.items():
            if prompt.startswith(opening):
                return answer.pop(0) if isinstance(answer, list) else answer     # a list: one answer per ask
        raise AssertionError("unexpected prompt")


def _arrange(monkeypatch, tmp_path, answers, *, doc=None, detector=True, stored=True, pages=PAGES):
    from datetime import datetime

    path = tmp_path / "note.pdf"
    path.write_bytes(b"%PDF-1.4")
    row = {"report_id": 7, "file_path": str(path), "title": "金斯瑞生物科技", "org_name": "摩根士丹利",
           "publish_date": "2026-11-24"}
    model = Model(answers)
    saved, facts = [], []
    monkeypatch.setattr(structure.report_analysis, "load_report", lambda _: row)
    monkeypatch.setattr(structure.report_parse, "load_parse", Mock(return_value={
        "parser": "doclayout-yolo-universal", "version": PARSE_VERSION, "file_size": path.stat().st_size, "created_at": datetime(2026, 11, 30, 9),
        "parse_json": pages} if stored else None))
    monkeypatch.setattr(structure.report_doc, "load_doc", Mock(return_value=doc))
    monkeypatch.setattr(structure.report_doc, "save_doc", lambda *args: saved.append(args) or 1)
    monkeypatch.setattr(structure.report_doc, "replace_facts", lambda report_id, rows: facts.extend(rows))
    monkeypatch.setattr("skills.report.parse.parse_report", lambda _: detector)
    monkeypatch.setattr("harness.llm.get_extract_llm", lambda **kwargs: model)
    return model, saved, facts


@pytest.mark.parametrize("label,expected", [
    ("2026E", ("FY2026E", "estimate")), ("FY26E", ("FY2026E", "estimate")), ("12/26e", ("FY2026E", "estimate")),
    ("2024A", ("FY2024A", "actual")), ("C4Q26E", ("2026Q4E", "estimate")), ("4/27E", ("FY2027E", "estimate")),
    ("12/25", ("FY2025", None)), ("CY2023", ("CY2023", None)), ("Oct-25", (None, None)), ("FY22", ("FY2022", None)),
])
def test_period_labels_become_comparable_keys(label, expected):
    assert structure._period(label) == expected


def test_cell_text_becomes_a_number():
    assert structure._value("(0.25)") == -0.25
    assert structure._value("1,462") == 1462.0 and structure._value("US$88.00") == 88.0
    assert structure._value("-") is None and structure._value("n.a.") is None and structure._value(None) is None


def test_a_number_counts_only_where_its_metric_meets_its_period():
    sideways = {"cells": [["Year to", "Net Profit", "Diluted EPS"], ["2024A", "183", "0.868"], ["2025E", "-252", "-0.930"]]}
    assert structure._placed(sideways, "Net Profit", "2024A", "183")             # laid out sideways
    assert not structure._placed(sideways, "Net Profit", "2024A", "0.868")       # that is the EPS column
    assert not structure._placed(sideways, "Net Profit", "2026E", "183")         # no such period
    flat = {"cells": [["Fiscal Year Ending", "12/25", "12/26e"], ["EPS (US$)**", "(0.25)", "0.08"]]}
    assert structure._placed(flat, "EPS (US$)**", "12/25", "(0.25)")
    assert not structure._placed(flat, "EPS", "12/25", "(0.25)") and not structure._placed(flat, "EPS (US$)**", "12/26e", "0.25")
    # A label too long for its column wraps onto the row under it, which prints no number.
    wrapped = {"cells": [["Fiscal Year Ending", "12/25", "12/26e"], ["ModelWare net inc (US", "(533)", "172"], ["$ mn)", "", ""]]}
    assert structure._placed(wrapped, "ModelWare net inc (US", "12/26e", "172")
    assert structure._placed(wrapped, "ModelWare net inc (US$ mn)", "12/26e", "172")
    assert structure._in_row(wrapped["cells"], "ModelWare net inc (US$ mn)", "(533)")
    assert not structure._placed(wrapped, "ModelWare net inc (US$ mn)", "12/26e", "(533)")
    # A label printed once in the middle of the columns it spans, over a row that names each column.
    spanning = {"cells": [["YE 31 Dec", "", "", "FY2026", "", "", "", "FY2027", "", "", ""],
                         ["Figures in Rmb mn", "Old", "New", "change", "", "", "Old", "New", "change", "", ""],
                         ["Net revenues", "10,628", "10,578", "0%", "10,818", "-2%", "14,583", "14,648", "0%", "15,043", "-3%"]]}
    assert structure._under(structure._head(spanning), "FY2026") == {0, 1, 2, 3, 4, 5}
    assert structure._under(structure._head(spanning), "FY2027") == {6, 7, 8, 9, 10}
    assert structure._revised(spanning["cells"], structure._head(spanning), "Net revenues", "FY2026", "10,628", "old")
    assert structure._revised(spanning["cells"], structure._head(spanning), "Net revenues", "FY2027", "14,648", "new")
    assert not structure._revised(spanning["cells"], structure._head(spanning), "Net revenues", "FY2026", "10,628", "new")
    assert not structure._revised(spanning["cells"], structure._head(spanning), "Net revenues", "FY2026", "0%", "old")   # a change column
    flat_old_new = {"cells": [["", "FY2026E", "", "FY2027E", ""], ["EPS", "Old", "New", "Old", "New"],
                              ["Adj. EPS", "0.26", "0.39", "0.71", "1.09"]]}
    assert structure._revised(flat_old_new["cells"], structure._head(flat_old_new), "Adj. EPS", "FY2026E", "0.26", "old")
    assert structure._revised(flat_old_new["cells"], structure._head(flat_old_new), "Adj. EPS", "FY2027E", "1.09", "new")
    assert not structure._revised(flat_old_new["cells"], structure._head(flat_old_new), "Adj. EPS", "FY2027E", "1.09", "old")


def test_a_comparison_table_keeps_only_pairs_the_table_prints(monkeypatch, tmp_path):
    compared = {"cells": [["", "FY2026E", "", "FY2027E", ""], ["", "Old", "New", "Old", "New"],
                          ["Adj. EPS", "0.26", "0.39", "0.71", "1.09"], ["Adj. net income", "141", "207", "378", "578"]]}
    page = {"page": 3, "width": 595.0, "height": 842.0, "blocks": [
        {**TABLE, "id": "p003b004", "cells": compared["cells"], "text": "old | new", "header_rows": 2}]}
    pages = PAGES + [page]
    answer = {"currency": "CNY", "unit": "Rmb mn", "compares": "previous", "items": [
        {"metric_raw": "Adj. EPS", "metric": "eps", "basis": "调整后", "series": [
            {"period": "FY2026E", "before": "0.26", "after": "0.39", "change": "+52%"},
            {"period": "FY2027E", "before": "0.71", "after": "1.09", "change": None}]},
        {"metric_raw": "Adj. net income", "metric": "net_profit", "basis": None, "series": [
            {"period": "FY2026E", "before": "141", "after": "578", "change": None},      # 578 is the FY2027E number
            {"period": "FY2026E", "before": "141", "after": "207", "change": None}]},
    ]}
    plan = {**PLAN, "tables": [{"block": "p003b004", "type": "revisions", "role": "primary"}]}
    _model, saved, facts = _arrange(monkeypatch, tmp_path, {
        prompts.REPORT_PLAN_PROMPT: json.dumps(plan), prompts.REPORT_REVISION_TABLE_PROMPT: json.dumps(answer),
        prompts.REPORT_THESIS_PROMPT: json.dumps(THESIS), prompts.REPORT_CATALYSTS_PROMPT: json.dumps(EVENTS)},
        pages=pages)
    assert structure.structure_report.__wrapped__(7) is True
    doc, stats = saved[0][4], saved[0][5]
    revision = doc["revisions"][0]
    assert (revision["compares"], [item["metric_raw"] for item in revision["items"]]) == ("previous", ["Adj. EPS", "Adj. net income"])
    eps = revision["items"][0]["series"]
    assert [(p["period_key"], p["before"]["value"], p["after"]["value"], p["change"]) for p in eps] == [
        ("FY2026E", 0.26, 0.39, None), ("FY2027E", 0.71, 1.09, None)]            # +52% is printed nowhere in the table
    assert [(p["before"]["kind"], p["after"]["kind"]) for p in eps] == [("previous", "estimate")] * 2
    assert "financials" in doc and doc["financials"] == [] and (stats["numbers_kept"], stats["numbers_dropped"]) == (3, 1)
    assert sorted((f["kind"], f["value"]) for f in facts if f["fact_type"] == "revision") == sorted(
        [("previous", 0.26), ("estimate", 0.39), ("previous", 0.71), ("estimate", 1.09), ("previous", 141.0), ("estimate", 207.0)])


def test_only_what_the_blocks_hold_is_stored(monkeypatch, tmp_path):
    model, saved, facts = _arrange(monkeypatch, tmp_path, {
        prompts.REPORT_PLAN_PROMPT: json.dumps(PLAN), prompts.REPORT_FINANCIAL_TABLE_PROMPT: json.dumps(FINANCIALS),
        prompts.REPORT_THESIS_PROMPT: json.dumps(THESIS), prompts.REPORT_CATALYSTS_PROMPT: json.dumps(EVENTS)})
    assert structure.structure_report.__wrapped__(7) is True
    report_id, version, extractor, name, doc, stats = saved[0]
    assert (report_id, version, extractor, name) == (7, "v1.0", "structure-v1.0", "test-model")
    assert doc["report"]["rating"] == {"current": "Overweight", "previous": None,
                                       "anchors": [{"block": "p001b002", "page": 1, "quote": "Stock Rating: Overweight."}]}
    assert doc["report"]["target_price"]["current"] == 88.0 and doc["report"]["target_price"]["currency"] == "HKD"
    assert [item["role"] for item in doc["report"]["subjects"]] == ["primary", "segment"]
    # Three of the four EPS numbers sit where the table has them; the invented one and the label that is no cell go.
    eps, revenue = doc["financials"][0]["items"][0], doc["financials"][0]["items"][1]
    assert [(p["period_key"], p["value"], p["kind"]) for p in eps["series"]] == [
        ("FY2025", -0.25, "actual"), ("FY2026E", 0.08, "estimate")]       # 12/25 is unmarked and before the 2026 report
    assert [(p["period"], p["value"], p["unit"]) for p in revenue["series"]] == [("12/25", 960.0, None), ("12/26e", 954.0, None)]
    assert len(doc["financials"]) == 1 and (stats["numbers_kept"], stats["numbers_dropped"]) == (4, 2)
    assert [point["text"] for point in doc["thesis"]["key_points"]] == ["公司预计2026E营收增长30%"]
    assert [c["what"] for c in doc["catalysts"]] == ["订单转化加快"] and [r["risk"] for r in doc["risks"]] == ["订单转化慢于预期"]
    assert stats["findings_dropped"] == 2 and stats["calls"] == 4
    assert [f["metric"] for f in facts if f["fact_type"] == "financial"] == ["eps", "eps", "revenue", "revenue"]
    target = next(f for f in facts if f["fact_type"] == "target_price")
    assert (target["subject"], target["value"], target["kind"], target["anchor"]) == ("1548.HK", 88.0, "current", "p001b002")
    first = next(f for f in facts if f["fact_type"] == "financial")
    assert first["dims"]["metric_raw"] == "EPS (US$)**" and first["dims"]["unit"] == "US$ mn" and first["kind"] == "actual"


def test_a_row_keeps_the_mark_the_notes_give_it_and_a_dash_is_not_a_number(monkeypatch, tmp_path):
    financials = {"currency": "USD", "unit": None, "items": [
        {"metric_raw": "Prior EPS (US$)**", "metric": "eps", "kind": "previous", "basis": None,      # a row of dashes
         "series": [{"period": "12/25", "value": "-"}, {"period": "12/26e", "value": "-"}]},
        {"metric_raw": "EPS (US$)**", "metric": "eps", "kind": "consensus", "basis": "Refinitiv 一致预期",
         "series": [{"period": "12/26e", "value": "0.08"}]},
    ]}
    _model, saved, facts = _arrange(monkeypatch, tmp_path, {
        prompts.REPORT_PLAN_PROMPT: json.dumps(PLAN), prompts.REPORT_FINANCIAL_TABLE_PROMPT: json.dumps(financials),
        prompts.REPORT_THESIS_PROMPT: json.dumps(THESIS), prompts.REPORT_CATALYSTS_PROMPT: json.dumps(EVENTS)})
    structure.structure_report.__wrapped__(7)
    doc, stats = saved[0][4], saved[0][5]
    assert [(item["metric_raw"], item["basis"], item["series"][0]["kind"]) for item in doc["financials"][0]["items"]] == [
        ("EPS (US$)**", "Refinitiv 一致预期", "consensus")]
    assert (stats["numbers_kept"], stats.get("numbers_dropped", 0)) == (1, 0)    # the dashes were passed over, not rejected
    assert (facts[1]["kind"], facts[1]["fact_type"]) == ("consensus", "financial")


def test_a_title_picked_for_its_subject_is_read_with_the_blocks_under_it():
    blocks, order = structure._index(PAGES + [{"page": 2, "width": 595.0, "height": 842.0, "blocks": [
        {"id": "p002b001", "kind": "title", "box": (40, 60, 300, 90), "score": 0.9, "text": "Risks to Downside",
         "source": "text_layer", "missing": False},
        {"id": "p002b002", "kind": "text", "box": (40, 100, 560, 140), "score": 0.9, "text": "Slower order conversion.",
         "source": "text_layer", "missing": False},
        {"id": "p002b003", "kind": "title", "box": (40, 160, 300, 190), "score": 0.9, "text": "Valuation",
         "source": "text_layer", "missing": False},
        {"id": "p002b004", "kind": "text", "box": (40, 200, 560, 240), "score": 0.9, "text": "We value the stock on 20x.",
         "source": "text_layer", "missing": False},
    ]}])
    assert structure._expand(["p002b001", "p001b003"], blocks, order) == ["p002b001", "p002b002", "p001b003"]


def test_a_rating_or_price_without_a_quote_in_its_block_is_left_out(monkeypatch, tmp_path):
    plan = {**PLAN, "rating": {**PLAN["rating"], "quote": "Rating: Buy"},
            "target_price": {**PLAN["target_price"], "block": "p001b003", "quote": "Price target HK$88.00."}}
    model, saved, _facts = _arrange(monkeypatch, tmp_path, {
        prompts.REPORT_PLAN_PROMPT: json.dumps(plan), prompts.REPORT_FINANCIAL_TABLE_PROMPT: json.dumps(FINANCIALS),
        prompts.REPORT_THESIS_PROMPT: json.dumps(THESIS), prompts.REPORT_CATALYSTS_PROMPT: json.dumps(EVENTS)})
    structure.structure_report.__wrapped__(7)
    doc, stats = saved[0][4], saved[0][5]
    assert doc["report"]["rating"] is None and doc["report"]["target_price"] is None
    assert (stats["rating_dropped"], stats["price_dropped"]) == (1, 1)


def test_an_answer_that_is_not_json_is_asked_for_once_more(monkeypatch, tmp_path):
    model, saved, _facts = _arrange(monkeypatch, tmp_path, {
        prompts.REPORT_PLAN_PROMPT: ["好的，这是我的分析：", json.dumps(PLAN)],
        prompts.REPORT_FINANCIAL_TABLE_PROMPT: json.dumps(FINANCIALS),
        prompts.REPORT_THESIS_PROMPT: json.dumps(THESIS), prompts.REPORT_CATALYSTS_PROMPT: json.dumps(EVENTS)})
    assert structure.structure_report.__wrapped__(7) is True
    assert saved[0][5]["calls"] == 5 and "只输出一个 JSON 对象" in model.prompts[1]
    model, _saved, _facts = _arrange(monkeypatch, tmp_path, {
        prompts.REPORT_PLAN_PROMPT: "still not json", prompts.REPORT_FINANCIAL_TABLE_PROMPT: json.dumps(FINANCIALS),
        prompts.REPORT_THESIS_PROMPT: json.dumps(THESIS),
        prompts.REPORT_CATALYSTS_PROMPT: json.dumps(EVENTS)})
    with pytest.raises(RuntimeError, match="JSON"):
        structure.structure_report.__wrapped__(7)


def test_without_a_parse_and_a_detector_nothing_is_read(monkeypatch, tmp_path):
    model, saved, facts = _arrange(monkeypatch, tmp_path, {}, detector=False, stored=False)
    assert structure.structure_report.__wrapped__(7) is False
    assert not model.prompts and not saved and not facts


def test_a_document_read_from_the_current_parse_is_left_alone(monkeypatch, tmp_path):
    from datetime import datetime

    model, saved, _facts = _arrange(monkeypatch, tmp_path, {}, doc={
        "extractor": "structure-v1.0", "created_at": datetime(2026, 11, 30, 10)})
    assert structure.structure_report.__wrapped__(7) is True and not model.prompts and not saved
    model, saved, _facts = _arrange(monkeypatch, tmp_path, {}, doc={
        "extractor": "structure-v1.0", "created_at": datetime(2026, 11, 30, 8)})       # older than the parse
    with pytest.raises(AssertionError):                                                # so the report is read again
        structure.structure_report.__wrapped__(7)


def test_analyzed_reports_are_queued_for_structure(monkeypatch):
    submit = Mock()
    monkeypatch.setattr("skills.report.skill.enqueue", submit)
    ReportSkill()._after_extract(7)
    assert [call.args[0] for call in submit.call_args_list] == ["report_chain", "report_translate", "report_structure"]
