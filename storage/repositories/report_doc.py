"""Structured document of a report and its numeric facts; short transactions, no model calls."""

import psycopg2.extras

from storage.pg import PgClient
from storage.schema.reports import ensure_report_structure_schema

_FACT_COLUMNS = ("report_id", "fact_type", "subject", "metric", "period", "value", "unit", "currency", "kind", "dims", "anchor")


def load_doc(report_id):
    """The structured document stored for a report, or None."""
    ensure_report_structure_schema()
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            "SELECT report_id, schema_version, extractor, model, doc, stats, created_at "
            "FROM fin.report_doc WHERE report_id=%s",
            (report_id,),
        )


def save_doc(report_id, schema_version, extractor, model, doc, stats):
    """Insert or replace the structured document of a report."""
    ensure_report_structure_schema()
    with PgClient() as pg:
        return pg.execute(
            "INSERT INTO fin.report_doc (report_id, schema_version, extractor, model, doc, stats) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (report_id) DO UPDATE SET "
            "schema_version=EXCLUDED.schema_version, extractor=EXCLUDED.extractor, model=EXCLUDED.model, "
            "doc=EXCLUDED.doc, stats=EXCLUDED.stats, created_at=now()",
            (report_id, schema_version, extractor, model, psycopg2.extras.Json(doc), psycopg2.extras.Json(stats)),
        )


def replace_facts(report_id, facts):
    """Make ``facts`` the numeric facts of a report: its earlier facts go in the same transaction."""
    ensure_report_structure_schema()
    with PgClient() as pg:
        pg.execute("DELETE FROM fin.report_fact WHERE report_id=%s", (report_id,))
        if facts:
            pg.executemany(
                f"INSERT INTO fin.report_fact ({', '.join(_FACT_COLUMNS)}) "
                f"VALUES ({', '.join(['%s'] * len(_FACT_COLUMNS))})",
                [tuple(psycopg2.extras.Json(fact.get(c)) if c == "dims" else fact.get(c) for c in _FACT_COLUMNS)
                 for fact in facts],
            )


def unstructured(before_id=None, limit=200):
    """Reports newest first that have no structured document, from ``before_id`` downwards."""
    ensure_report_structure_schema()
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT r.report_id, r.title, r.file_path FROM fin.report_meta r "
            "LEFT JOIN fin.report_doc d ON d.report_id = r.report_id "
            "WHERE d.report_id IS NULL AND r.file_path IS NOT NULL "
            "AND COALESCE(r.source,'') NOT IN ('zsxq_topic','zsxq_topic_pdf_absent') "
            "AND (%s IS NULL OR r.report_id < %s) ORDER BY r.report_id DESC LIMIT %s",
            (before_id, before_id, limit),
        )


def load_facts(report_id=None, subject=None, metric=None):
    """Facts of one report, or of one subject and metric across reports, newest report first."""
    ensure_report_structure_schema()
    where, params = [], []
    if report_id is not None:
        where.append("report_id=%s")
        params.append(report_id)
    if subject is not None:
        where.append("subject=%s")
        params.append(subject)
    if metric is not None:
        where.append("metric=%s")
        params.append(metric)
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT report_id, fact_type, subject, metric, period, value, unit, currency, kind, dims, anchor, created_at "
            "FROM fin.report_fact" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY report_id DESC",
            tuple(params),
        )
