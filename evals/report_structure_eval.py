# -*- encoding: utf-8 -*-
"""
Report structure evaluator (v1.0)

Scores the structured documents stored in fin.report_doc against a golden set of facts read
by hand from the reports (evals/datasets/report_structure_golden.json), and scores what the
earlier extraction (v4, fin.report_forecast) found in the same reports for comparison.

Nothing calls a model: the reports must already be structured. The check is independent of
the pipeline in what it measures, not in what it reads: it reads the stored document and the
stored facts, and it looks every anchor up again in the stored parse.

Usage (from project root):
    .venv\\Scripts\\python.exe -m evals.report_structure_eval              # every golden report
    .venv\\Scripts\\python.exe -m evals.report_structure_eval --ids 19624  # a few

Report: evals/results/report_structure_eval_<ts>.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GOLDEN = ROOT / "evals" / "datasets" / "report_structure_golden.json"
# Period keys are compared by the year alone: the earlier extraction writes its own spellings.
_YEAR = re.compile(r"FY\s?(\d{4}|\d{2})|(?:19|20)\d{2}")


def _year(period) -> int | None:
    found = _YEAR.search(str(period or "").upper())
    if not found:
        return None
    digits = found.group(1) or found.group(0)
    return int(digits) if len(digits) == 4 else 2000 + int(digits)


def _key(metric, period, value):
    return metric, _year(period), round(float(value), 4)


def _flat(text) -> str:
    """Text as an anchor is checked against a block: whitespace and cell separators dropped."""
    return "".join(str(text or "").split()).replace("|", "").replace(":", "")


def anchors_hold(doc, blocks) -> tuple:
    """(anchors checked, anchors whose quote is in the block it names)."""
    checked = held = 0
    for finding in _anchored(doc):
        for anchor in finding.get("anchors") or []:
            block = blocks.get(anchor.get("block"))
            checked += 1
            held += bool(block and _flat(anchor.get("quote")) in _flat(block.get("text")))
    return checked, held


def _anchored(node):
    """Every finding of a document that carries anchors."""
    if isinstance(node, dict):
        if "anchors" in node:
            yield node
        for value in node.values():
            yield from _anchored(value)
    elif isinstance(node, list):
        for item in node:
            yield from _anchored(item)


def _same_rating(found, wanted) -> bool:
    wanted = wanted if isinstance(wanted, list) else [wanted]
    return _flat(found).casefold() in [_flat(name).casefold() for name in wanted]


def score(golden: dict, stored: dict | None, facts: list, earlier: list) -> dict:
    """One report against the golden set. A number counts by metric, year and value; the firm's
    own forecasts and what it reported as actuals count, its consensus rows and earlier
    forecasts do not. A golden variant is an answer the reader may give instead without
    counting as a mistake."""
    metrics = {fact["metric"] for fact in golden["facts"]}
    mine = [fact for fact in facts if fact["fact_type"] in ("financial", "revision")
            and fact["metric"] in metrics and fact["kind"] in ("estimate", "actual")]
    old = [row for row in earlier if row["forecast_type"] in metrics and row["forecast_value"] is not None]
    want = {_key(f["metric"], f["period"], f["value"]) for f in golden["facts"]}
    allowed = want | {_key(f["metric"], f["period"], f["value"]) for f in golden.get("variants") or []}
    result = {"report_id": golden["report_id"], "golden_facts": len(want)}
    for name, rows, metric, period, value in (("structure", mine, "metric", "period", "value"),
                                              ("v4", old, "forecast_type", "forecast_period", "forecast_value")):
        keys = {_key(row[metric], row[period], row[value]) for row in rows}
        found = len(keys & want)
        result[name] = {"found": found, "extra": len(keys - allowed),
                        "recall": round(found / len(want), 3) if want else None,
                        "precision": round(found / (found + len(keys - allowed)), 3) if keys & allowed else None}
    doc = (stored or {}).get("doc") or {}
    rating = ((doc.get("report") or {}).get("rating") or {}).get("current")
    wanted_rating = golden.get("rating")
    result["rating"] = None if wanted_rating is None else bool(rating) and _same_rating(rating, wanted_rating)
    price = ((doc.get("report") or {}).get("target_price") or {}).get("current")
    want_price = golden.get("target_price")
    result["target_price"] = None if want_price is None else price is not None and abs(price - want_price) < 0.005
    result["key_points"] = len((doc.get("thesis") or {}).get("key_points") or [])
    result["catalysts"] = len(doc.get("catalysts") or [])
    result["risks"] = len(doc.get("risks") or [])
    result["calls"] = ((stored or {}).get("stats") or {}).get("calls")
    result["seconds"] = ((stored or {}).get("stats") or {}).get("seconds")
    return result


def main(argv=None):
    from core.config import get_config

    get_config()
    from storage.pg import PgClient
    from tools.finance import report_doc, report_parse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ids", nargs="*", type=int, help="only these reports")
    args = parser.parse_args(argv)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    results, anchors = [], [0, 0]
    with PgClient(read_only=True) as pg:
        for entry in golden:
            if args.ids and entry["report_id"] not in args.ids:
                continue
            stored = report_doc.load_doc(entry["report_id"])
            facts = report_doc.load_facts(entry["report_id"])
            earlier = pg.fetch_all(
                "SELECT forecast_type, forecast_period, forecast_value FROM fin.report_forecast WHERE report_id=%s",
                (entry["report_id"],))
            parse = report_parse.load_parse(entry["report_id"])
            if stored and parse:
                checked, held = anchors_hold(stored["doc"], {b["id"]: b for p in parse["parse_json"] for b in p["blocks"]})
                anchors = [anchors[0] + checked, anchors[1] + held]
            results.append(score(entry, stored, facts, earlier))
    scored = [r for r in results if r["structure"]["recall"] is not None]
    total = {
        "reports": len(results), "structured": sum(1 for r in results if r["calls"]),
        "golden_facts": sum(r["golden_facts"] for r in scored),
        "anchors": {"checked": anchors[0], "holding": anchors[1]},
    }
    for name in ("structure", "v4"):
        found = sum(r[name]["found"] for r in scored)
        extra = sum(r[name]["extra"] for r in scored)
        total[name] = {"found": found, "extra": extra,
                       "recall": round(found / total["golden_facts"], 3) if total["golden_facts"] else None,
                       "precision": round(found / (found + extra), 3) if found + extra else None}
    for field in ("rating", "target_price"):
        judged = [r[field] for r in results if r[field] is not None]
        total[field] = {"ok": sum(judged), "judged": len(judged)}
    print(f"{'report':>8} {'rating':>7} {'price':>6} {'v1 found':>9} {'extra':>6} {'v4 found':>9} {'extra':>6} {'gold':>5} "
          f"{'calls':>5} {'sec':>5}  points/catalysts/risks")
    for r in results:
        print(f"{r['report_id']:>8} {str(r['rating']):>7} {str(r['target_price']):>6} {r['structure']['found']:>9} "
              f"{r['structure']['extra']:>6} {r['v4']['found']:>9} {r['v4']['extra']:>6} {r['golden_facts']:>5} "
              f"{str(r['calls']):>5} {str(r['seconds']):>5}  {r['key_points']}/{r['catalysts']}/{r['risks']}")
    print("\ntotals:", json.dumps(total, ensure_ascii=False))
    out = ROOT / "evals" / "results" / f"report_structure_eval_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"totals": total, "reports": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("report:", out)


if __name__ == "__main__":
    main()
