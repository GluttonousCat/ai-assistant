"""Report catalog persistence. HTTP and model execution stay outside storage."""

from pathlib import Path
from typing import Optional

from storage.pg import PgClient


def list_reports(
    ts_code: Optional[str] = None,
    keyword: Optional[str] = None,
    source: Optional[str] = None,
    analysis: Optional[str] = None,
    market: Optional[str] = None,
    industry: Optional[str] = None,
    region: Optional[str] = None,
    commodity: Optional[str] = None,
    theme: Optional[str] = None,
    target: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
):
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    where = ["1=1"]
    args: list = []
    if source:
        where.append("source = %s")
        args.append(source)
    else:
        # Keep original-file and OCR visibility rules consistent with the
        # pre-refactor catalog, including the explicit-source override.
        where.append(
            "(file_name ~* '\\.(pdf|docx?)$' OR (file_name IS NULL AND file_path IS NULL AND content_chars > 0))"
        )
        where.append("extraction_status <> 'pending_ocr'")
    if market in ("TW股", "台股"):
        where.append("market IN (%s, %s)")
        args.extend(("TW股", "台股"))
    elif market:
        where.append("market = %s")
        args.append(market)
    if industry:
        where.append(
            "(industry = %s OR ',' || COALESCE(tags_industries,'') || ',' LIKE %s)"
        )
        args.extend([industry, f"%,{industry},%"])
    if region:
        where.append("(region = %s OR ',' || COALESCE(tags_regions,'') || ',' LIKE %s)")
        args.extend([region, f"%,{region},%"])
    for col, val in (
        ("tags_commodities", commodity),
        ("tags_themes", theme),
        ("tags_targets", target),
    ):
        if val:
            where.append(f"(',' || COALESCE({col},'') || ',' LIKE %s)")
            args.append(f"%,{val},%")
    if keyword:
        where.append(
            "(title ILIKE %s OR COALESCE(author,'') ILIKE %s OR COALESCE(org_name,'') ILIKE %s)"
        )
        args.extend([f"%{keyword}%"] * 3)
    if analysis == "done":
        where.append("analysis_status = 'done'")
    elif analysis == "pending":
        where.append(
            "(analysis_status IS NULL OR analysis_status NOT IN ('done','failed'))"
        )
    where_sql = " AND ".join(where)
    with PgClient(read_only=True) as pg:
        total = pg.fetch_one(
            f"SELECT COUNT(*) AS n FROM fin.report_meta WHERE {where_sql}", tuple(args)
        )["n"]
        rows = pg.fetch_all(
            (
                "SELECT report_id, topic_id, ts_code, title, author, org_name,"
                "\n                       target, industry, region, market, "
                "publish_date, report_type,\n                       source, file_name,"
                " content_chars, extraction_status,\n                       "
                "analysis_status, symbols, tags_industries, tags_regions,"
                "\n                       tags_commodities, tags_themes, tags_targets,"
                " created_at\n                FROM fin.report_meta WHERE "
                f"{where_sql}"
                "\n                ORDER BY COALESCE(publish_date, created_at::date) "
                "DESC, report_id DESC\n                LIMIT %s OFFSET %s"
            ),
            tuple(args) + (page_size, (page - 1) * page_size),
        )
    for r in rows:
        if r.get("publish_date"):
            r["publish_date"] = r["publish_date"].strftime("%Y-%m-%d")
        if r.get("created_at"):
            r["created_at"] = r["created_at"].strftime("%Y-%m-%d %H:%M")
    return {"total": total, "page": page, "page_size": page_size, "items": rows}


def report_tags():
    """Aggregate dedicated classifications and comma-separated extraction tags."""
    with PgClient(read_only=True) as pg:
        industries = pg.fetch_all(
            (
                "SELECT industry AS tag, COUNT(*) AS n FROM fin.report_meta WHERE "
                "industry IS NOT NULL AND industry <> '' GROUP BY 1 ORDER BY n DESC "
                "LIMIT 60"
            )
        )
        regions = pg.fetch_all(
            (
                "SELECT region AS tag, COUNT(*) AS n FROM fin.report_meta WHERE "
                "region IS NOT NULL AND region <> '' GROUP BY 1 ORDER BY n DESC LIMIT"
                " 60"
            )
        )

        def _unnest(col: str) -> str:
            return f"""SELECT trim(split_part(t.v, ',', n.n)) AS tag, COUNT(*) AS n
                FROM (SELECT COALESCE({col},'') AS v FROM fin.report_meta
                      WHERE analysis_status='done') t,
                     generate_series(1, array_length(string_to_array(t.v, ','), 1)) AS n(n)
                WHERE trim(split_part(t.v, ',', n.n)) <> ''
                GROUP BY 1 ORDER BY n DESC LIMIT 60"""

        commodities = pg.fetch_all(_unnest("tags_commodities"))
        themes = pg.fetch_all(_unnest("tags_themes"))
        targets = pg.fetch_all(_unnest("tags_targets"))
    return {
        "industries": industries,
        "regions": regions,
        "commodities": commodities,
        "themes": themes,
        "targets": targets,
    }


def report_stocks():
    """Coverage by stock, retaining the catalog's top-200 ordering."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            (
                "SELECT m.ts_code, MAX(b.name) AS name, COUNT(*) AS report_count,"
                "\n                      MAX(COALESCE(m.publish_date, "
                "m.created_at::date)) AS latest_date,\n                      (SELECT "
                "COUNT(*) FROM fin.report_forecast f\n                       WHERE "
                "f.ts_code = m.ts_code) AS forecast_count\n               FROM "
                "fin.report_meta m\n               LEFT JOIN stock.stock_basic b ON "
                "b.ts_code = m.ts_code\n               WHERE m.ts_code IS NOT NULL"
                "\n               GROUP BY m.ts_code ORDER BY report_count DESC LIMIT "
                "200"
            )
        )
    for r in rows:
        if r.get("latest_date"):
            r["latest_date"] = r["latest_date"].strftime("%Y-%m-%d")
    return {"items": rows}


def _has_unverified_attachment_text(row):
    if row.get("source") not in ("zsxq", "zsxq_file"):
        return False
    body = row.get("content_text") or ""
    if body.startswith("[[PDF_PAGE:"):
        return False
    path = row.get("file_path")
    return row.get("extraction_status") in ("pending", "pending_ocr") or not (path and Path(path).is_file())


def report_detail(report_id: int):
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one(
            (
                "SELECT report_id, topic_id, file_id, ts_code, title, author, "
                "org_name,\n                      publish_date, report_type, source, "
                "file_name, file_path,\n                      content_chars, "
                "content_text, content_text_cn, extraction_status,"
                "\n                      analysis_status, analysis_json, created_at"
                "\n               FROM fin.report_meta WHERE report_id=%s"
            ),
            (report_id,),
        )
        if not row:
            raise LookupError("研报不存在")
        forecasts = pg.fetch_all(
            (
                "SELECT ts_code, symbol, forecast_type, forecast_period, forecast_value, "
                "forecast_unit, confidence, raw_text FROM fin.report_forecast WHERE "
                "report_id=%s ORDER BY forecast_period, forecast_type"
            ),
            (report_id,),
        )
    for k in ("publish_date", "created_at"):
        if row.get(k):
            row[k] = (
                row[k].strftime("%Y-%m-%d %H:%M")
                if k == "created_at"
                else row[k].strftime("%Y-%m-%d")
            )
    translation = row.pop("content_text_cn", None)
    row["content_text"] = "" if _has_unverified_attachment_text(row) else (
        translation or row.get("content_text") or ""
    )[:8000]
    row["forecasts"] = forecasts
    return row


def report_file(report_id):
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            "SELECT file_name, file_path FROM fin.report_meta WHERE report_id=%s",
            (report_id,),
        )


def legacy_reports(source=None, status=None, limit=100):
    """Preserve the management endpoint's global total and extraction filter."""
    sql = """SELECT report_id, topic_id, file_id, ts_code, title, source,
                     extraction_status, content_chars, publish_date, created_at
              FROM fin.report_meta WHERE 1=1"""
    params = []
    if source:
        sql += " AND source = %s"
        params.append(source)
    if status:
        sql += " AND extraction_status = %s"
        params.append(status)
    sql += " ORDER BY report_id DESC LIMIT %s"
    params.append(min(limit, 500))
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(sql, params)
        total = pg.fetch_one("SELECT count(*) AS c FROM fin.report_meta")["c"]
    return {"total": total, "reports": rows}


def legacy_detail(report_id, include_text=False):
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one(
            "SELECT * FROM fin.report_meta WHERE report_id = %s", (report_id,)
        )
    if not row:
        raise LookupError("研报不存在")
    if not include_text:
        row.pop("content_text", None)
    return row


def add_report(ts_code, title, content):
    with PgClient() as pg:
        row = pg.fetch_one(
            (
                "INSERT INTO fin.report_meta\n                (ts_code, title, "
                "content_text, content_chars, source, extraction_status)"
                "\n                VALUES (%s, %s, %s, %s, 'upload', 'extracted') "
                "RETURNING report_id"
            ),
            (ts_code, title or content[:80], content, len(content)),
        )
    return {"status": "ok", "report_id": row["report_id"]}


def search_research(keyword="", stock=None, days=180, limit=10, *, keywords=None):
    conds = ["COALESCE(rm.source,'') NOT IN ('zsxq_topic','zsxq_topic_pdf_absent')"]
    args = [keywords or [keyword or ""]]
    if stock:
        hit = stock
        conds.append("(rm.ts_code=%s OR rm.title ILIKE %s OR rm.tags_targets ILIKE %s)")
        name = hit["name"]
        args += [hit["ts_code"], f"%{name}%", f"%{name}%"]
    pattern = "('%%' || q.term || '%%')"
    fields = ("title", "tags_industries", "tags_themes", "tags_commodities", "target", "analysis_json")
    if keyword or keywords:
        conds.append("(" + " OR ".join(f"rm.{field} ILIKE {pattern}" for field in fields) + ")")
    if days and days > 0:
        conds.append("rm.publish_date >= current_date - %s")
        args.append(int(days))
    where = " AND ".join(conds)
    # Overview candidates compete within each topic. Preserve chronological
    # ordering for existing single-key and stock-only callers.
    rank = f"CASE WHEN rm.title ILIKE {pattern} THEN 0 ELSE 1 END" if keywords else "0"
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            f"""SELECT q.term AS matched_keyword, hit.*
                FROM unnest(%s::text[]) WITH ORDINALITY AS q(term, seq)
                CROSS JOIN LATERAL (
                    SELECT report_id, title, org_name, publish_date, market, target,
                           symbols, tags_targets, analysis_json, file_id,
                           md5(NULLIF(file_path, '')) AS copy_key, {rank} AS topic_rank
                    FROM fin.report_meta rm WHERE {where}
                    ORDER BY topic_rank, publish_date DESC NULLS LAST, report_id DESC
                    LIMIT %s
                ) hit ORDER BY q.seq, hit.topic_rank, hit.publish_date DESC NULLS LAST, hit.report_id DESC""",
            (*args, min(int(limit), 30)),
        )
    return rows


def report_body(report_id):
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one(
            (
                "SELECT report_id, title, org_name, publish_date, market, target,"
                "        industry, symbols, content_text, content_chars, analysis_json, source, "
                "        extraction_status, file_name, file_path "
                "FROM fin.report_meta WHERE report_id=%s "
                "AND COALESCE(source,'') NOT IN ('zsxq_topic','zsxq_topic_pdf_absent')"
            ),
            (int(report_id),),
        )
    if row and _has_unverified_attachment_text(row):
        row["content_text"] = ""
    return row


def ingested_since(since) -> list[dict]:
    """Attachment reports ingested at or after a time, oldest first."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT report_id, title, org_name, ts_code, target, industry, "
            "market, publish_date, analysis_status, analysis_json, "
            "file_name, extraction_status "
            "FROM fin.report_meta "
            "WHERE created_at >= %s "
            "AND COALESCE(source,'') NOT IN ('zsxq_topic','zsxq_topic_pdf_absent') "
            "ORDER BY created_at",
            (since,),
        )


def forecasts_of(report_ids) -> list[dict]:
    """Earnings forecasts attached to the given reports."""
    if not report_ids:
        return []
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT report_id, forecast_type, forecast_period, forecast_value, forecast_unit "
            "FROM fin.report_forecast WHERE report_id = ANY(%s)",
            (list(report_ids),),
        )


def extraction_counts() -> dict[str, int]:
    """Reports per extraction status."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all("SELECT extraction_status, count(*) AS c FROM fin.report_meta GROUP BY 1")
    return {row["extraction_status"]: row["c"] for row in rows}


def ingestion_summary() -> list[dict]:
    """Reports per source and extraction status."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT source, extraction_status, count(*) AS cnt "
            "FROM fin.report_meta GROUP BY 1, 2 ORDER BY 1, 2"
        )


def forecast_count() -> int:
    with PgClient(read_only=True) as pg:
        return pg.fetch_one("SELECT count(*) AS cnt FROM fin.report_forecast")["cnt"]
