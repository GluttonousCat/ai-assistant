"""Market persistence: one stock per transaction, idempotent and retryable."""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
from psycopg2.extras import execute_values
from storage.pg import PgClient, _normalize_row

# Closed bar-end count for one full A-share session (09:30-11:30, 13:00-15:00).
INTRADAY_BARS_PER_DAY = {5: 48, 15: 16, 30: 8, 60: 4}


def grid_times(interval: int) -> list[str]:
    """Legal Asia/Shanghai bar-end labels ('HH:MM') for one full session."""
    if interval not in INTRADAY_BARS_PER_DAY:
        raise ValueError("unsupported minute interval")
    labels = []
    step = timedelta(minutes=interval)
    for opens, closes in ((datetime(2000, 1, 1, 9, 30), datetime(2000, 1, 1, 11, 30)),
                          (datetime(2000, 1, 1, 13, 0), datetime(2000, 1, 1, 15, 0))):
        current = opens + step
        while current <= closes:
            labels.append(current.strftime("%H:%M"))
            current += step
    return labels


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


def listed_audit(codes, start, end, interval=60):
    expected = INTRADAY_BARS_PER_DAY[interval]
    with PgClient(read_only=True) as pg:
        counts = pg.fetch_one(
            """SELECT count(*) AS rows,count(DISTINCT ts_code) AS stocks,
            min(bar_end) AS first_bar,max(bar_end) AS last_bar
            FROM stock.intraday_bar WHERE ts_code=ANY(%s) AND interval_minutes=%s
            AND source='akshare-sina' AND adjustment='none'
            AND bar_end>=%s::date AND bar_end<%s::date+1""",
            (codes, interval, start, end),
        )
        gaps = pg.fetch_all(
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
) -> dict:
    """Persist bars, then mark ok only when every traded day is complete.

    The per-day expectation comes from stock.daily volume inside the same
    short transaction; fetched bars are kept even when the checkpoint ends
    up as error, so a later retry only fills what is really missing.
    """
    with PgClient() as pg:
        if frame is not None and not frame.empty:
            _upsert_bars(pg, frame)
        daily = pg.fetch_all(
            """SELECT trade_date,vol FROM stock.daily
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
            "amount_null": meta["amount_null"], "error": problem}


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


def interval_last_days(interval: int) -> dict:
    """Actual last bar date per symbol; never a market-wide watermark."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            """SELECT ts_code,max(bar_end)::date AS last_day FROM stock.intraday_bar
            WHERE interval_minutes=%s AND source='akshare-sina' AND adjustment='none'
            GROUP BY ts_code""",
            (interval,),
        )
    return {row["ts_code"]: row["last_day"] for row in rows}


_COVERAGE_CORE = """
WITH uni AS (
    SELECT ts_code,list_date FROM stock.listed_universe_snapshot
    WHERE snapshot_date=(SELECT max(snapshot_date) FROM stock.listed_universe_snapshot)
), cal AS (
    SELECT cal_date FROM stock.trade_calendar
    WHERE exchange='SSE' AND is_open=1 AND cal_date BETWEEN %(start)s AND %(end)s
), bars AS (
    SELECT ts_code,bar_end::date AS day,count(*) n,
           count(*) FILTER (WHERE amount IS NULL) amount_null
    FROM stock.intraday_bar
    WHERE interval_minutes=%(interval)s AND source='akshare-sina' AND adjustment='none'
      AND bar_end >= %(start)s::date AND bar_end < %(end)s::date + 1
    GROUP BY 1,2
), pairs AS (
    SELECT uni.ts_code,cal.cal_date,d.ts_code AS daily_code,d.vol,
           coalesce(b.n,0) AS n,coalesce(b.amount_null,0) AS amount_null
    FROM uni CROSS JOIN cal
    LEFT JOIN stock.daily d ON d.ts_code=uni.ts_code AND d.trade_date=cal.cal_date
    LEFT JOIN bars b ON b.ts_code=uni.ts_code AND b.day=cal.cal_date
    WHERE uni.list_date IS NOT NULL AND uni.list_date <= cal.cal_date
)"""


def interval_coverage_summary(interval: int, start, end) -> dict:
    """Bucket every stock x trading-day pair against daily volume and listing."""
    expected = INTRADAY_BARS_PER_DAY[interval]
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            _COVERAGE_CORE + """
            SELECT count(*) AS expected_pairs,
            count(DISTINCT ts_code) AS universe_stocks,
            count(*) FILTER (WHERE vol > 0 AND n = %(expected)s) AS complete,
            count(*) FILTER (WHERE vol > 0 AND n BETWEEN 1 AND %(less)s) AS partial,
            count(*) FILTER (WHERE vol > 0 AND n = 0) AS traded_zero_bars,
            count(*) FILTER (WHERE daily_code IS NULL) AS daily_row_missing,
            count(*) FILTER (WHERE daily_code IS NOT NULL AND vol IS NULL) AS daily_null_volume,
            count(*) FILTER (WHERE daily_code IS NOT NULL AND vol = 0) AS daily_zero_volume,
            sum(amount_null) AS amount_null_bars
            FROM pairs""",
            {"start": start, "end": end, "interval": interval,
             "expected": expected, "less": expected - 1},
        )


def interval_coverage_details(interval: int, start, end, bucket: str, limit: int = 500) -> list:
    """Sample rows for one coverage bucket; used for suspension triage."""
    conditions = {
        "partial": "vol > 0 AND n BETWEEN 1 AND %(less)s",
        "traded_zero_bars": "vol > 0 AND n = 0",
        "daily_row_missing": "daily_code IS NULL",
    }
    if bucket not in conditions:
        raise ValueError("unknown coverage bucket")
    expected = INTRADAY_BARS_PER_DAY[interval]
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            _COVERAGE_CORE + f"""
            SELECT ts_code,cal_date,n,vol FROM pairs
            WHERE {conditions[bucket]}
            ORDER BY ts_code,cal_date LIMIT %(limit)s""",
            {"start": start, "end": end, "interval": interval,
             "expected": expected, "less": expected - 1, "limit": limit},
        )


_MERGE_CORE = """
WITH b30 AS (
    SELECT ts_code,bar_end,open,high,low,close,volume,amount FROM stock.intraday_bar
    WHERE interval_minutes=30 AND source='akshare-sina' AND adjustment='none'
      AND bar_end >= %(start)s::timestamp AND bar_end < %(end)s::timestamp
      AND (%(codes)s::text[] IS NULL OR ts_code = ANY(%(codes)s::text[]))
), b60 AS (
    SELECT ts_code,bar_end,open,high,low,close,volume,amount FROM stock.intraday_bar
    WHERE interval_minutes=60 AND source='akshare-sina' AND adjustment='none'
      AND bar_end >= %(start)s::timestamp AND bar_end < %(end)s::timestamp
      AND (%(codes)s::text[] IS NULL OR ts_code = ANY(%(codes)s::text[]))
), merged AS (
    -- Pair two consecutive 30F bars by bar_end; the strict 30-minute step
    -- cannot cross the lunch break or overnight gap by construction.
    SELECT s.ts_code,f.bar_end AS bar_end,
           s.open AS open,greatest(s.high,f.high) AS high,least(s.low,f.low) AS low,
           f.close AS close,s.volume + f.volume AS volume,s.amount + f.amount AS amount
    FROM b30 s JOIN b30 f ON f.ts_code = s.ts_code
      AND f.bar_end = s.bar_end + interval '30 minutes'
    WHERE f.bar_end::time IN ('10:30','11:30','14:00','15:00')
), joined AS (
    SELECT m.ts_code AS m_code,m.bar_end AS m_end,m.open AS m_open,m.high AS m_high,
           m.low AS m_low,m.close AS m_close,m.volume AS m_volume,m.amount AS m_amount,
           g.ts_code AS g_code,g.bar_end AS g_end,g.open AS g_open,g.high AS g_high,
           g.low AS g_low,g.close AS g_close,g.volume AS g_volume,g.amount AS g_amount
    FROM merged m FULL JOIN b60 g ON g.ts_code = m.ts_code AND g.bar_end = m.bar_end
)
"""


def compare_30f_merge_60f(start, end, codes=None, amount_tolerance: float = 0.01) -> dict:
    """Aggregate two 30F bars into one 60F bar and compare with native 60F."""
    mismatch = ("m_code IS NOT NULL AND g_code IS NOT NULL AND (m_open <> g_open "
                "OR m_high <> g_high OR m_low <> g_low OR m_close <> g_close)")
    params = {"start": start, "end": end, "codes": codes}
    with PgClient(read_only=True) as pg:
        summary = pg.fetch_one(
            _MERGE_CORE + f"""
            SELECT
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL) AS comparable,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL
                AND m_open = g_open AND m_high = g_high AND m_low = g_low AND m_close = g_close
                AND m_volume = g_volume
                AND abs(coalesce(m_amount,0) - coalesce(g_amount,0)) <= {amount_tolerance}) AS consistent,
            count(*) FILTER (WHERE {mismatch}) AS price_mismatch,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL AND m_volume <> g_volume
                AND NOT ({mismatch})) AS volume_mismatch_only,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL
                AND abs(coalesce(m_amount,0) - coalesce(g_amount,0)) > {amount_tolerance}) AS amount_mismatch,
            max(abs(coalesce(m_amount,0) - coalesce(g_amount,0)))
                FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL) AS max_amount_diff,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NULL) AS merged_without_native,
            count(*) FILTER (WHERE m_code IS NULL AND g_code IS NOT NULL) AS native_without_pair
            FROM joined""",
            params,
        )
        samples = pg.fetch_all(
            _MERGE_CORE + f"""
            SELECT * FROM joined
            WHERE ({mismatch} OR m_volume <> g_volume
                   OR abs(coalesce(m_amount,0) - coalesce(g_amount,0)) > {amount_tolerance})
            ORDER BY m_code,m_end LIMIT 20""",
            params,
        )
    return {"summary": summary, "samples": samples}
