import json

from evals import report_structure_eval as evaluation

GOLDEN = {"report_id": 7, "rating": ["OW", "Overweight"], "target_price": 88.0, "facts": [
    {"metric": "eps", "period": "FY2025", "value": -0.25, "kind": "actual"},
    {"metric": "eps", "period": "FY2026E", "value": 0.08, "kind": "estimate"},
], "variants": [{"metric": "eps", "period": "FY2026E", "value": 0.02, "kind": "consensus"}]}


def _stored(rating, price, anchors):
    return {"stats": {"calls": 4, "seconds": 12.5}, "doc": {
        "report": {"rating": rating, "target_price": price}, "thesis": {"key_points": anchors}, "catalysts": [], "risks": []}}


def _fact(metric, period, value, kind="estimate", fact_type="financial"):
    return {"metric": metric, "period": period, "value": value, "kind": kind, "fact_type": fact_type}


def test_numbers_count_by_metric_year_and_value_and_variants_are_not_mistakes():
    facts = [_fact("eps", "FY2025", -0.25, "actual"), _fact("eps", "FY2026E", 0.08), _fact("eps", "FY2026E", 0.02, "consensus"),
             _fact("eps", "FY2026E", 0.02, fact_type="revision"), _fact("eps", "FY2027E", 0.18), _fact("roe", "FY2026E", 4.3)]
    result = evaluation.score(GOLDEN, _stored({"current": "OW"}, {"current": 88.0}, [{"text": "一句话", "anchors": [{}]}]), facts,
                             [{"forecast_type": "eps", "forecast_period": "2026E", "forecast_value": 0.08},
                              {"forecast_type": "revenue", "forecast_period": "2026E", "forecast_value": 954.0}])
    assert result["golden_facts"] == 2
    assert result["structure"] == {"found": 2, "extra": 1, "recall": 1.0, "precision": 0.667}
    # The consensus variant and the roe row are outside the scored set; the 0.18 under FY2027E is a real extra.
    assert result["v4"] == {"found": 1, "extra": 0, "recall": 0.5, "precision": 1.0}
    assert (result["rating"], result["target_price"], result["key_points"], result["calls"], result["seconds"]) == (
        True, True, 1, 4, 12.5)
    other = evaluation.score(GOLDEN, _stored({"current": "Buy"}, {"current": 89.0}, []), [], [])
    assert (other["rating"], other["target_price"]) == (False, False)
    assert evaluation.score({**GOLDEN, "rating": None, "target_price": None}, _stored(None, None, []), [], [])["rating"] is None


def test_anchors_are_checked_ignoring_cell_separators():
    doc = {"thesis": {"key_points": [
        {"text": "增持", "anchors": [{"block": "p001b002", "quote": "Stock Rating: Overweight"}]},
        {"text": "目标价", "anchors": [{"block": "p001b003", "quote": "Price target HK$99.00"}, {"block": "p999b001", "quote": "x"}]}]}}
    blocks = {"p001b002": {"text": "Stock Rating | Overweight"}, "p001b003": {"text": "Price target | HK$88.00"}}
    assert evaluation.anchors_hold(doc, blocks) == (3, 1)


def test_the_golden_set_is_well_formed():
    golden = json.loads(evaluation.GOLDEN.read_text(encoding="utf-8"))
    assert len(golden) == 8 and len({entry["report_id"] for entry in golden}) == 8
    for entry in golden:
        assert entry["facts"] and all(f["kind"] in ("estimate", "actual") and f["value"] is not None for f in entry["facts"])
        assert all(evaluation._year(f["period"]) is not None for f in entry["facts"])
