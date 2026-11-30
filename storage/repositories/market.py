"""Market persistence: one stock per transaction, idempotent and retryable."""

from __future__ import annotations

from datetime import date
from typing import Optional

import pandas as pd
from psycopg2.extras import execute_values

from storage.pg import PgClient, _normalize_row
from storage.repositories.intraday_audit import (
    INTRADAY_BARS_PER_DAY,
    compare_30f_merge_60f as compare_30f_merge_60f,
    grid_times,
    interval_coverage_details as interval_coverage_details,
    interval_coverage_summary as interval_coverage_summary,
    interval_last_days as interval_last_days,
)
from storage.schema.stock import T_TRADE_CALENDAR

# Tables one trading day of whole-market bars is written to; their name is
# interpolated into SQL, so nothing else is accepted.
BAR_TABLES = ("daily", "adj_factor", "daily_basic")


def stock_industries():
    """Current SW level-2 labels for display, independent of frozen signals."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT ts_code, NULLIF(trim(industry_l2), '') AS industry_l2 "
            "FROM stock.stock_basic ORDER BY ts_code"
        )


def latest_daily_date():
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one("SELECT max(trade_date) AS latest FROM stock.daily")
        return row["latest"] if row else None


def latest_bar_date(table: str, on_or_before: date) -> Optional[date]:
    """Newest trading day stored in one of the daily bar tables up to a date."""
    if table not in BAR_TABLES:
        raise ValueError(f"not a daily bar table: {table}")
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one(
            f"SELECT max(trade_date) AS latest FROM stock.{table} WHERE trade_date <= %s",
            (on_or_before,),
        )
    return row["latest"] if row else None


def trading_days(start: date, end: date) -> list[date]:
    """Open days of the exchange calendar between two dates, ascending."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            f"SELECT cal_date FROM {T_TRADE_CALENDAR} "
            "WHERE is_open=1 AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (start, end),
        )
    return [row["cal_date"] for row in rows]


def index_daily_gaps(codes, target):
    """Check a recent overlap per index and extend it when that index is stale."""
    with PgClient(read_only=True) as pg:
        if not pg.table_exists("stock", "index_daily"):
            return {code: [target] for code in codes}
        rows = pg.fetch_all(
            """WITH expected AS (
                SELECT unnest(%(codes)s::text[]) AS code
            ), bounds AS (
                SELECT e.code, least(%(target)s::date - 10,
                                     coalesce(i.trade_date + 1, %(target)s::date)) AS start_date
                FROM expected e LEFT JOIN LATERAL (
                    SELECT trade_date FROM stock.index_daily
                    WHERE ts_code=e.code AND trade_date <= %(target)s
                      AND close > 0 AND close < 'Infinity'::double precision
                    ORDER BY trade_date DESC LIMIT 1
                ) i ON true
            ), days AS (
                SELECT cal_date FROM stock.trade_calendar
                WHERE exchange='SSE' AND is_open=1
                  AND cal_date BETWEEN (SELECT min(start_date) FROM bounds) AND %(target)s
                UNION SELECT %(target)s::date
            )
            SELECT b.code, array_agg(d.cal_date ORDER BY d.cal_date) AS missing
            FROM bounds b JOIN days d ON d.cal_date >= b.start_date
            LEFT JOIN stock.index_daily i ON i.ts_code=b.code AND i.trade_date=d.cal_date
              AND i.close > 0 AND i.close < 'Infinity'::double precision
            WHERE i.ts_code IS NULL GROUP BY b.code ORDER BY b.code""",
            {"codes": list(codes), "target": target},
        )
    return {row["code"]: row["missing"] for row in rows}


def save_index_daily(frame):
    with PgClient() as pg:
        return pg.upsert_df(frame, "stock", "index_daily", ["trade_date", "ts_code"])


def daily_coverage(codes, day):
    """Exact-date counts, including absent symbols; do not infer suspensions."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            """SELECT u.ts_code,d.vol,a.adj_factor,k.ts_code AS basic_code
            FROM unnest(%s::text[]) AS u(ts_code)
            LEFT JOIN stock.daily d ON d.ts_code=u.ts_code AND d.trade_date=%s
            LEFT JOIN stock.adj_factor a ON a.ts_code=u.ts_code AND a.trade_date=%s
            LEFT JOIN stock.daily_basic k ON k.ts_code=u.ts_code AND k.trade_date=%s""",
            (codes, day, day, day),
        )
    active = [r["ts_code"] for r in rows if r["vol"] is not None and r["vol"] > 0]
    active_set = set(active)
    return {
        "universe": len(codes),
        "active": active,
        "daily_absent": [r["ts_code"] for r in rows if r["vol"] is None],
        "factor_absent": [r["ts_code"] for r in rows if r["ts_code"] in active_set
                          and (r["adj_factor"] is None or r["adj_factor"] <= 0)],
        "basic_absent": [r["ts_code"] for r in rows if r["vol"] is not None and r["vol"] > 0
                         and r["basic_code"] is None],
    }


def save_memberships(frame: pd.DataFrame) -> None:
    with PgClient() as pg:
        pg.upsert_df(
            frame,
            "stock",
            "index_membership_snapshot",
            ["index_code", "as_of_date", "ts_code", "source"],
        )


def load_universe() -> list[str]:
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all("""
            WITH latest AS (
                SELECT index_code, source, max(as_of_date) AS as_of_date
                FROM stock.index_membership_snapshot GROUP BY index_code, source
            )
            SELECT DISTINCT m.ts_code FROM stock.index_membership_snapshot m
            JOIN latest USING (index_code, source, as_of_date)
            ORDER BY m.ts_code
        """)
    return [row["ts_code"] for row in rows]


def save_listed_universe(frame, day):
    """Replace only the current daily snapshot atomically; preserve index history."""
    f = frame.copy()
    f["snapshot_date"] = day
    with PgClient() as pg:
        pg.execute(
            "DELETE FROM stock.listed_universe_snapshot WHERE snapshot_date=%s", (day,)
        )
        pg.upsert_df(
            f, "stock", "listed_universe_snapshot", ["snapshot_date", "ts_code"]
        )


def listed_universe():
    with PgClient(read_only=True) as pg:
        return pg.fetch_all("""SELECT * FROM stock.listed_universe_snapshot
            WHERE snapshot_date=(SELECT max(snapshot_date) FROM stock.listed_universe_snapshot)
            ORDER BY ts_code""")


def reference_gaps(codes, start, end, interval=60):
    """Per-symbol gaps; a market-wide date watermark cannot prove completeness."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            """SELECT b.ts_code,
            count(DISTINCT b.bar_end::date) FILTER (WHERE d.ts_code IS NULL) AS daily_missing,
            array_agg(DISTINCT b.bar_end::date) FILTER (WHERE d.ts_code IS NULL) AS daily_dates,
            count(DISTINCT b.bar_end::date) FILTER (WHERE a.ts_code IS NULL) AS factor_missing
            FROM stock.intraday_bar b
            LEFT JOIN stock.daily d ON d.ts_code=b.ts_code AND d.trade_date=b.bar_end::date
            LEFT JOIN stock.adj_factor a ON a.ts_code=b.ts_code AND a.trade_date=b.bar_end::date
            WHERE b.ts_code=ANY(%s) AND b.source='akshare-sina' AND b.adjustment='none'
            AND b.interval_minutes=%s AND b.bar_end>=%s::date AND b.bar_end<%s::date+1
            GROUP BY b.ts_code
            HAVING count(*) FILTER (WHERE d.ts_code IS NULL OR a.ts_code IS NULL)>0
            ORDER BY b.ts_code""",
            (codes, interval, start, end),
        )


def _read_intraday_gaps(pg, codes, start, end, interval):
    expected = INTRADAY_BARS_PER_DAY[interval]
    return pg.fetch_all(
        """SELECT d.ts_code,count(*) AS missing_days,
        array_agg(d.trade_date ORDER BY d.trade_date) AS missing_dates FROM stock.daily d
        LEFT JOIN (SELECT ts_code,bar_end::date AS day,count(*) AS n FROM stock.intraday_bar
          WHERE source='akshare-sina' AND adjustment='none' AND interval_minutes=%s
          AND ts_code=ANY(%s) AND bar_end>=%s::date AND bar_end<%s::date+1
          GROUP BY ts_code,bar_end::date) b ON d.ts_code=b.ts_code AND d.trade_date=b.day
        WHERE d.ts_code=ANY(%s) AND d.trade_date BETWEEN %s AND %s
        AND d.vol>0 AND coalesce(b.n,0)<>%s GROUP BY d.ts_code ORDER BY d.ts_code""",
        (interval, codes, start, end, codes, start, end, expected),
    )


def intraday_gaps_against_daily(codes, start, end, interval=60):
    """Traded dates with a missing or incomplete set of native minute bars."""
    with PgClient(read_only=True) as pg:
        return _read_intraday_gaps(pg, codes, start, end, interval)


def listed_audit(codes, start, end, interval=60):
    with PgClient(read_only=True) as pg:
        counts = pg.fetch_one(
            """SELECT count(*) AS rows,count(DISTINCT ts_code) AS stocks,
            min(bar_end) AS first_bar,max(bar_end) AS last_bar
            FROM stock.intraday_bar WHERE ts_code=ANY(%s) AND interval_minutes=%s
            AND source='akshare-sina' AND adjustment='none'
            AND bar_end>=%s::date AND bar_end<%s::date+1""",
            (codes, interval, start, end),
        )
        gaps = _read_intraday_gaps(pg, codes, start, end, interval)
        grid = pg.fetch_one(
            """SELECT count(*) AS invalid FROM stock.intraday_bar
            WHERE ts_code=ANY(%s) AND source='akshare-sina' AND adjustment='none'
            AND interval_minutes=%s AND bar_end>=%s::date AND bar_end<%s::date+1
            AND bar_end::time <> ALL(%s::time[])""",
            (codes, interval, start, end, grid_times(interval)),
        )
    return {
        "counts": counts,
        "gaps_against_daily": gaps,
        "reference_gaps": reference_gaps(codes, start, end, interval),
        "invalid_grid": grid["invalid"],
    }


def flag_intraday_gaps(rows, source, start, end, interval=60):
    """Keep fetched bars, but do not resume past a known incomplete symbol."""
    with PgClient() as pg:
        for row in rows:
            pg.execute(
                """UPDATE stock.intraday_sync_state SET status='error',
                error=%s,updated_at=now() WHERE ts_code=%s AND source=%s
                AND interval_minutes=%s AND adjustment='none'
                AND requested_start=%s AND requested_end=%s""",
                (
                    f"原生{interval}F缺根待核对: {row.get('missing_dates')}",
                    row["ts_code"],
                    source,
                    interval,
                    start,
                    end,
                ),
            )


def completed_codes(source: str, period: int, start: str, end: str) -> set[str]:
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            """SELECT ts_code FROM stock.intraday_sync_state
            WHERE source=%s AND interval_minutes=%s AND adjustment='none'
            AND requested_start=%s AND requested_end=%s AND status='ok'""",
            (source, period, start, end),
        )
    return {r["ts_code"] for r in rows}


def _upsert_bars(pg, frame: pd.DataFrame) -> None:
    cols = [
        "ts_code",
        "bar_end",
        "interval_minutes",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "source",
        "adjustment",
    ]
    values = [
        _normalize_row(tuple(r))
        for r in frame[cols].itertuples(index=False, name=None)
    ]
    execute_values(
        pg.cur,
        """INSERT INTO stock.intraday_bar
        (ts_code,bar_end,interval_minutes,open,high,low,close,volume,amount,source,adjustment)
        VALUES %s ON CONFLICT (ts_code,interval_minutes,bar_end,source,adjustment)
        DO UPDATE SET open=EXCLUDED.open,high=EXCLUDED.high,low=EXCLUDED.low,
            close=EXCLUDED.close,volume=EXCLUDED.volume,amount=EXCLUDED.amount,fetched_at=now()""",
        values,
        page_size=1000,
    )


def _write_state(pg, code, period, source, start, end, status, rows, first, last, error) -> None:
    pg.execute(
        """INSERT INTO stock.intraday_sync_state
        (ts_code,interval_minutes,source,adjustment,requested_start,requested_end,status,row_count,first_bar,last_bar,error)
        VALUES (%s,%s,%s,'none',%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (ts_code,interval_minutes,source,adjustment,requested_start,requested_end)
        DO UPDATE SET status=EXCLUDED.status,row_count=EXCLUDED.row_count,first_bar=EXCLUDED.first_bar,
            last_bar=EXCLUDED.last_bar,error=EXCLUDED.error,updated_at=now()""",
        (code, period, source, start, end, status, rows, first, last, error),
    )


def audit_intraday_frame(frame: pd.DataFrame | None, traded_days, interval: int) -> tuple:
    """Pure checkpoint decision: bars alone never prove a complete window.

    `traded_days` are dates whose stock.daily row shows volume; a non-empty
    provider response, an empty window without reference, or bars without any
    reference cannot be marked ok.
    """
    expected = INTRADAY_BARS_PER_DAY[interval]
    rows = 0 if frame is None else len(frame)
    meta = {"rows": rows, "amount_null": 0, "traded_days": len(traded_days)}
    if not rows:
        if traded_days:
            days = [str(d) for d in traded_days[:5]]
            return "error", f"供应商空响应但有成交: {days}", meta
        return "empty", None, meta
    labels = set(grid_times(interval))
    offgrid = sorted(set(frame.bar_end.dt.strftime("%H:%M")) - labels)
    meta["amount_null"] = int(frame.amount.isna().sum())
    if offgrid:
        return "error", f"网格外时点: {offgrid[:5]}", meta
    counts = frame.groupby(frame.bar_end.dt.date).size().to_dict()
    if not traded_days:
        return "error", "有K线但无日线参照，无法审计", meta
    incomplete = [
        (str(d), int(counts.get(d, 0)))
        for d in traded_days
        if counts.get(d, 0) != expected
    ]
    if incomplete:
        return "error", f"原生{interval}F缺根: {incomplete[:5]}", meta
    return "ok", None, meta


def save_result(
    code: str,
    period: int,
    source: str,
    start: str,
    end: str,
    frame: pd.DataFrame | None,
    error: str | None = None,
) -> dict:
    status = "error" if error else "empty" if frame is None or frame.empty else "ok"
    rows = 0 if frame is None else len(frame)
    first = frame.bar_end.min().to_pydatetime() if rows else None
    last = frame.bar_end.max().to_pydatetime() if rows else None
    with PgClient() as pg:
        if rows:
            _upsert_bars(pg, frame)
        _write_state(pg, code, period, source, start, end, status, rows, first, last, error)
    return {"ts_code": code, "status": status, "rows": rows}


def save_audited_result(
    code: str,
    period: int,
    source: str,
    start: str,
    end: str,
    frame: pd.DataFrame | None,
    *,
    index: bool = False,
) -> dict:
    """Persist bars, then mark ok only when every traded day is complete.

    The per-day expectation comes from stock.daily volume (stock.index_daily
    for an index) inside the same short transaction; fetched bars are kept even
    when the checkpoint ends up as error, so a later retry only fills what is
    really missing.
    """
    with PgClient() as pg:
        if frame is not None and not frame.empty:
            _upsert_bars(pg, frame)
        daily = pg.fetch_all(
            f"""SELECT trade_date,vol FROM {"stock.index_daily" if index else "stock.daily"}
            WHERE ts_code=%s AND trade_date BETWEEN %s AND %s ORDER BY trade_date""",
            (code, start, end),
        )
        traded = [row["trade_date"] for row in daily if row["vol"] and row["vol"] > 0]
        status, problem, meta = audit_intraday_frame(frame, traded, period)
        rows = meta["rows"]
        first = frame.bar_end.min().to_pydatetime() if rows else None
        last = frame.bar_end.max().to_pydatetime() if rows else None
        _write_state(pg, code, period, source, start, end, status, rows, first, last, problem)
    return {"ts_code": code, "status": status, "rows": rows,
            "amount_null": meta["amount_null"], "error": problem,
            "first_bar": first, "last_bar": last}


def save_closed_prefix(frame):
    """Store audited closed bars without claiming a complete daily sync."""
    with PgClient() as pg:
        return pg.upsert_df(frame, "stock", "intraday_bar",
                            ["ts_code", "interval_minutes", "bar_end", "source", "adjustment"])


def read_bars(
    code: str, start: str, end: str, period: int = 60, limit: int = 1000
) -> pd.DataFrame:
    with PgClient(read_only=True) as pg:
        return pg.fetch_df(
            """SELECT ts_code,bar_end,interval_minutes,open,high,low,close,volume,amount,source,adjustment
            FROM stock.intraday_bar WHERE ts_code=%s AND interval_minutes=%s AND adjustment='none'
            AND source='akshare-sina' AND bar_end >= %s::date AND bar_end < %s::date+1
            ORDER BY bar_end DESC LIMIT %s""",
            (code, period, start, end, min(max(limit, 1), 1000)),
        )


def audit(source: str, period: int, start: str, end: str) -> dict:
    expected = INTRADAY_BARS_PER_DAY[period]
    with PgClient(read_only=True) as pg:
        counts = pg.fetch_one(
            """SELECT count(*) rows,count(DISTINCT ts_code) stocks,
            min(bar_end) first_bar,max(bar_end) last_bar FROM stock.intraday_bar
            WHERE source=%s AND interval_minutes=%s AND adjustment='none'
            AND bar_end >= %s::date AND bar_end < %s::date+1""",
            (source, period, start, end),
        )
        states = pg.fetch_all(
            """SELECT status,count(*) stocks,sum(row_count) rows FROM stock.intraday_sync_state
            WHERE source=%s AND interval_minutes=%s AND requested_start=%s AND requested_end=%s
            GROUP BY status ORDER BY status""",
            (source, period, start, end),
        )
        gaps = pg.fetch_all(
            """WITH actual AS (
            SELECT ts_code,bar_end::date AS trade_day,count(*) n FROM stock.intraday_bar
            WHERE source=%s AND interval_minutes=%s AND adjustment='none'
            GROUP BY ts_code,bar_end::date)
            SELECT d.ts_code,count(*) missing_days FROM stock.daily d
            JOIN (SELECT DISTINCT ts_code FROM stock.index_membership_snapshot) u USING(ts_code)
            LEFT JOIN actual a ON a.ts_code=d.ts_code AND a.trade_day=d.trade_date
            WHERE d.trade_date BETWEEN %s AND %s AND d.vol > 0 AND coalesce(a.n,0) < %s
            GROUP BY d.ts_code ORDER BY missing_days DESC,d.ts_code""",
            (source, period, start, end, expected),
        )
        daily_end = pg.fetch_one("SELECT max(trade_date) AS trade_day FROM stock.daily")
        no_daily = pg.fetch_all(
            """SELECT DISTINCT m.ts_code FROM stock.index_membership_snapshot m
            WHERE NOT EXISTS (SELECT 1 FROM stock.daily d WHERE d.ts_code=m.ts_code
                              AND d.trade_date BETWEEN %s AND %s) ORDER BY m.ts_code""",
            (start, end),
        )
        calendar = pg.fetch_one(
            """SELECT count(DISTINCT cal_date) trading_days,max(cal_date) last_trade_date FROM stock.trade_calendar
            WHERE cal_date BETWEEN %s AND %s AND is_open=1""",
            (start, end),
        )
        latest_absent = pg.fetch_all(
            """SELECT ts_code,max(bar_end) last_bar FROM stock.intraday_bar
            WHERE source=%s AND interval_minutes=%s AND adjustment='none'
            GROUP BY ts_code HAVING max(bar_end)::date < %s ORDER BY ts_code""",
            (source, period, calendar["last_trade_date"]),
        )
        invalid_grid = pg.fetch_all(
            """SELECT ts_code,bar_end FROM stock.intraday_bar
            WHERE source=%s AND interval_minutes=%s AND adjustment='none'
            AND bar_end >= %s::date AND bar_end < %s::date+1
            AND bar_end::time <> ALL(%s::time[]) LIMIT 20""",
            (source, period, start, end, grid_times(period)),
        )
    return {
        "counts": counts,
        "states": states,
        "daily_reference_end": daily_end["trade_day"],
        "gaps_against_daily": gaps,
        "symbols_without_daily_reference": [r["ts_code"] for r in no_daily],
        "trading_days": calendar["trading_days"],
        "last_trade_date": calendar["last_trade_date"],
        "latest_day_absent": latest_absent,
        "invalid_grid_samples": invalid_grid,
    }
