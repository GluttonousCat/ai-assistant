"""Short, atomic report-analysis transactions; no model calls or background work."""

import re
from storage.pg import PgClient
from storage.schema.reports import ensure_report_analysis_columns

_COLUMNS = (
    "report_id, title, file_name, content_text, content_chars, ts_code, "
    "report_type, author, org_name, publish_date, market, symbols, file_path, "
    "source, extraction_status, analysis_json, analysis_status"
)
_REPORT_SOURCE = "COALESCE(source,'') NOT IN ('zsxq_topic','zsxq_topic_pdf_absent')"
_UPDATE_FIELDS = frozenset(
    (
        "analysis_json",
        "market",
        "tags_industries",
        "tags_regions",
        "tags_commodities",
        "tags_themes",
        "tags_targets",
        "ts_code",
        "symbols",
        "report_type",
        "publish_date",
        "author",
        "org_name",
        "title",
    )
)


def extraction_candidates(report_id=None, limit=1):
    ensure_report_analysis_columns()
    with PgClient(read_only=True) as pg:
        if report_id:
            return pg.fetch_all(
                f"SELECT {_COLUMNS} FROM fin.report_meta WHERE report_id=%s AND {_REPORT_SOURCE}",
                (int(report_id),),
            )
        return pg.fetch_all(
            f"SELECT {_COLUMNS} FROM fin.report_meta "
            f"WHERE {_REPORT_SOURCE} AND (content_chars > 200 OR file_path IS NOT NULL) "
            "AND (analysis_status IS NULL OR analysis_status NOT IN ('done','failed')) "
            "ORDER BY ts_code NULLS LAST, report_id LIMIT %s",
            (limit,),
        )


def load_report(report_id):
    ensure_report_analysis_columns()
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            f"SELECT {_COLUMNS} FROM fin.report_meta WHERE report_id=%s AND {_REPORT_SOURCE}",
            (int(report_id),),
        )


def reports_ingested_between(start, end):
    """Read one half-open issue window, including attachments still awaiting analysis."""
    # created_at is TIMESTAMP DEFAULT now(): PG stores the writer's database
    # wall clock. Convert aware bounds to that same clock (UTC in production).
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            f"SELECT {_COLUMNS}, target, created_at FROM fin.report_meta WHERE {_REPORT_SOURCE} "
            "AND created_at >= %s::timestamptz::timestamp "
            "AND created_at < %s::timestamptz::timestamp "
            "ORDER BY created_at DESC, report_id DESC",
            (start, end),
        )


_SNAPSHOT_MATCH = (
    "report_id=%s AND analysis_json IS NOT DISTINCT FROM %s "
    "AND file_path IS NOT DISTINCT FROM %s AND content_text IS NOT DISTINCT FROM %s"
)


def _snapshot(row):
    return row["report_id"], row.get("analysis_json"), row.get("file_path"), row.get("content_text")


def mark_failed(row):
    with PgClient() as pg:
        pg.execute(
            "UPDATE fin.report_meta SET analysis_status='failed' "
            f"WHERE {_SNAPSHOT_MATCH} AND analysis_status IS DISTINCT FROM 'done'",
            _snapshot(row),
        )


def save_extraction(row, fields, forecasts):
    if not fields or fields.keys() - _UPDATE_FIELDS:
        raise ValueError("Invalid report metadata fields")
    with PgClient() as pg:
        assignments = [f"{key}=%s" for key in fields]
        changed = pg.execute(
            f"UPDATE fin.report_meta SET {', '.join(assignments)}, analysis_status='done' "
            f"WHERE {_SNAPSHOT_MATCH}",
            (*fields.values(), *_snapshot(row)),
        )
        if changed == 0:
            return False
        # Replacement is atomic, including an empty forecast result.
        report_id = row["report_id"]
        pg.execute("DELETE FROM fin.report_forecast WHERE report_id=%s", (report_id,))
        for forecast in forecasts:
            pg.execute(
                "INSERT INTO fin.report_forecast "
                "(report_id, ts_code, symbol, market, forecast_type, forecast_period, "
                "forecast_value, forecast_unit, confidence, raw_text) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    report_id,
                    forecast["ts_code"],
                    forecast["symbol"],
                    forecast["market"],
                    forecast["metric"],
                    forecast["period"],
                    forecast["value"],
                    forecast["unit"],
                    forecast["confidence"],
                    forecast["raw_text"],
                ),
            )
    return True


def matched_reports(target):
    ensure_report_analysis_columns()
    with PgClient(read_only=True) as pg:
        clause, args = _match_reports(pg, target)
        return pg.fetch_all(
            f"SELECT {_COLUMNS} FROM fin.report_meta WHERE {_REPORT_SOURCE} AND {clause} AND content_chars > 0 "
            "ORDER BY publish_date DESC NULLS LAST LIMIT 10",
            tuple(args),
        )


def _match_reports(pg, target):
    """Returns (where_sql, args); (None, None) when nothing matches"""
    t = target.strip()

    # A-share: 6-digit code or exact name match
    ts_code = _resolve_a_share(pg, t)
    if ts_code:
        return "ts_code = %s", [ts_code]

    # US/HK ticker (e.g. NVDA.O / 0981.HK) or name: symbols LIKE match
    if re.match(r"^[A-Za-z0-9.\-]+$", t) and ("." in t or len(t) <= 6):
        if re.match(r"^[A-Za-z]{1,6}(\.[A-Z]{1,2})?$", t.upper()) or re.match(
            r"^\d{4,5}\.HK$", t
        ):
            return "symbols ILIKE %s", [f"%{t}%"]

    # commodity/theme keyword: match commodities/key_points in title or analysis_json
    return ("(title ILIKE %s OR analysis_json ILIKE %s)", [f"%{t}%", f"%{t}%"])


def _resolve_a_share(pg, target):
    """Stock name/code -> A-share ts_code (A-share universe only)"""
    t = target.strip().upper()
    if re.match(r"^\d{6}\.(SH|SZ|BJ)$", t):
        return t
    if re.match(r"^\d{6}$", t):
        suffix = (
            "SH"
            if t.startswith(("6", "9"))
            else "SZ"
            if t.startswith(("0", "3"))
            else "BJ"
        )
        return f"{t}.{suffix}"
    row = pg.fetch_one(
        "SELECT ts_code FROM stock.stock_basic WHERE name=%s", (target.strip(),)
    )
    return row["ts_code"] if row else None


def completed_attachment_page(limit, before_id=None, report_id=None):
    """Read a bounded page for offline upgrades. Preview never initializes DDL."""
    conditions = [
        "analysis_status='done'", _REPORT_SOURCE,
        "COALESCE(NULLIF(file_name,''), file_path,'') ~* '\\.(pdf|docx?)$'",
        "extraction_status IS DISTINCT FROM 'pending_ocr'",
    ]
    args = []
    for column, value in (("report_id < %s", before_id), ("report_id = %s", report_id)):
        if value is not None:
            conditions.append(column)
            args.append(value)
    args.append(limit)
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT report_id, title, file_path, analysis_json, "
            "((COALESCE(source,'') NOT IN ('zsxq','zsxq_file') OR "
            r"content_text ~ '^\[\[PDF_PAGE:[1-9][0-9]*\]\]') AND "
            "length(trim(COALESCE(content_text,'')))>0) AS has_body "
            f"FROM fin.report_meta WHERE {' AND '.join(conditions)} ORDER BY report_id DESC LIMIT %s",
            tuple(args),
        )


def extracted_attachments():
    """Analyzed attachments saved with a text layer but without an OCR body, newest first."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT report_id, title, file_path FROM fin.report_meta "
            f"WHERE {_REPORT_SOURCE} AND analysis_status IN ('done','failed') "
            "AND extraction_status='extracted' AND file_path ~* '\\.pdf$' "
            "AND content_text !~ '^\\[\\[PDF_PAGE:' ORDER BY report_id DESC"
        )


def file_name_source(report_id):
    """What the file-name pass reads: the name and the fields it fills in."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            "SELECT report_id, file_name, title, org_name, industry "
            "FROM fin.report_meta WHERE report_id=%s",
            (int(report_id),),
        )


def file_name_candidates(limit, offset=0, force=False):
    """Reports whose metadata comes from the file name; topic texts are not reports."""
    missing = "(org_name IS NULL OR org_name='' OR industry IS NULL OR industry='')"
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            f"SELECT report_id FROM fin.report_meta WHERE {_REPORT_SOURCE} "
            + ("" if force else f"AND {missing} ")
            + "ORDER BY report_id LIMIT %s" + (" OFFSET %s" if force else ""),
            (limit, offset) if force else (limit,),
        )
    return [row["report_id"] for row in rows]


def save_file_meta(report_id, fields):
    """Store the fields taken from the file name; a market left out keeps its stored value."""
    with PgClient() as pg:
        pg.execute(
            "UPDATE fin.report_meta SET title=%s, org_name=%s, target=%s, industry=%s, "
            "region=%s, market=COALESCE(%s, market) WHERE report_id=%s",
            (fields["title"], fields["org_name"], fields["target"], fields["industry"],
             fields["region"], fields["market"], int(report_id)),
        )
