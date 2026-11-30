"""Progress watermarks of the Tushare sync jobs.

stock.sync_meta keeps the latest trading day a whole-market backfill has written;
fin.sync_meta keeps the last stock a per-stock financial backfill has written.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from storage.pg import PgClient
from storage.schema.financial import T_FIN_SYNC_META
from storage.schema.stock import T_SYNC_META


def set_latest_date(table: str, latest_date: date, total: int) -> None:
    """Record how far a whole-market backfill has got for one table."""
    with PgClient() as pg:
        pg.execute(
            f"INSERT INTO {T_SYNC_META} (table_name, latest_date, total_rows, updated_at) "
            "VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (table_name) DO UPDATE "
            "SET latest_date = EXCLUDED.latest_date, total_rows = EXCLUDED.total_rows, "
            "updated_at = now()",
            (table, latest_date, total),
        )


def last_code(table: str) -> Optional[str]:
    """Last stock a per-stock backfill wrote for one table; None when it never ran."""
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one(
            f"SELECT last_code FROM {T_FIN_SYNC_META} WHERE table_name=%s", (table,)
        )
    return row["last_code"] if row else None


def set_last_code(table: str, last_code: str, total: int) -> None:
    """Record how far a per-stock backfill has got for one table."""
    with PgClient() as pg:
        pg.execute(
            f"INSERT INTO {T_FIN_SYNC_META} (table_name, last_code, total_rows, updated_at) "
            "VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (table_name) DO UPDATE "
            "SET last_code = EXCLUDED.last_code, total_rows = EXCLUDED.total_rows, "
            "updated_at = now()",
            (table, last_code, total),
        )
