"""Layout parse of a report file: short transactions, no model calls."""

import json

from storage.pg import PgClient
from storage.schema.reports import ensure_report_parse_schema

PARSER = "doclayout-yolo-universal"


def load_parse(report_id):
    ensure_report_parse_schema()
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            "SELECT parser, file_size, page_count, parse_json, missing "
            "FROM fin.report_parse WHERE report_id=%s",
            (report_id,),
        )


def save_parse(report_id, parser, file_size, page_count, pages, missing):
    """Insert or replace the parsed pages of one report file."""
    ensure_report_parse_schema()
    with PgClient() as pg:
        return pg.execute(
            "INSERT INTO fin.report_parse (report_id, parser, file_size, page_count, parse_json, missing) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (report_id) DO UPDATE SET "
            "parser=EXCLUDED.parser, file_size=EXCLUDED.file_size, page_count=EXCLUDED.page_count, "
            "parse_json=EXCLUDED.parse_json, missing=EXCLUDED.missing, created_at=now()",
            (report_id, parser, file_size, page_count, json.dumps(pages, ensure_ascii=False), missing),
        )
