"""SQL boundary for trend inputs and atomically published scan results."""

from datetime import datetime

from psycopg2.extras import Json, execute_values
from storage.pg import PgClient
from storage.schema.trend import TRACKING_SCORE_PREDICATE


def cutoffs(now: datetime) -> dict:
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(
            """SELECT
                (SELECT max(bar_end) FROM stock.intraday_bar
                 WHERE source='akshare-sina' AND adjustment='none' AND interval_minutes=60
                 AND bar_end<=%s) AS bar_end,
                (SELECT max(trade_date) FROM stock.adj_factor) AS factor_date,
                (SELECT max(trade_date) FROM stock.daily
                 WHERE trade_date <= (%s::timestamp - interval '15 hours')::date) AS daily_end""",
            (now, now),
        )


def digest_stock_context(codes, trade_date):
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            """SELECT u.ts_code, NULLIF(trim(s.industry_l2), '') AS industry_l2,
                      b.total_mv, b.pe_ttm, b.pb, d.pct_chg
               FROM unnest(%s::text[]) AS u(ts_code)
               LEFT JOIN stock.stock_basic s USING (ts_code)
               LEFT JOIN stock.daily_basic b ON b.ts_code=u.ts_code AND b.trade_date=%s
               LEFT JOIN stock.daily d ON d.ts_code=u.ts_code AND d.trade_date=%s""",
            (codes, trade_date, trade_date),
        )
    return {row["ts_code"]: row for row in rows}


def universe(as_of: str, listed=False, *, exact_listed=False) -> list[dict]:
    with PgClient(read_only=True) as pg:
        if listed and pg.table_exists("stock", "listed_universe_snapshot"):
            snapshot_date = as_of if exact_listed else None
            # This is a current observed universe, not reconstructed historical
            # membership. Allow an earlier quote cutoff, recording fetched_at.
            rows = pg.fetch_df_stream("""WITH dates AS (
                SELECT index_code,max(as_of_date) AS as_of_date
                FROM stock.index_membership_snapshot WHERE as_of_date<=coalesce(%s::date,'infinity'::date)
                GROUP BY index_code
            ), membership AS (
                SELECT m.ts_code,array_agg(DISTINCT m.index_code::text ORDER BY m.index_code::text) AS indices
                FROM stock.index_membership_snapshot m JOIN dates d USING(index_code,as_of_date)
                GROUP BY m.ts_code
            ) SELECT u.ts_code,u.name,u.industry,u.board,
                u.snapshot_date AS membership_date,u.fetched_at AS observed_at,
                coalesce(m.indices,ARRAY[]::text[]) AS indices
                FROM stock.listed_universe_snapshot u
                LEFT JOIN membership m USING(ts_code)
                WHERE u.snapshot_date=coalesce(%s::date,(SELECT max(snapshot_date) FROM stock.listed_universe_snapshot))
                ORDER BY u.ts_code""", (snapshot_date, snapshot_date)).to_dict(orient="records")
            if rows:
                return rows
        if exact_listed:
            return []
        return pg.fetch_df_stream(
            """WITH dates AS (
            SELECT index_code,max(as_of_date) AS as_of_date FROM stock.index_membership_snapshot
            WHERE as_of_date<=%s AND source='tushare' GROUP BY index_code)
            SELECT m.ts_code,coalesce(b.name,m.ts_code) AS name,coalesce(b.industry_l1,b.industry,'未分类') AS industry,
                array_agg(m.index_code ORDER BY m.index_code) AS indices,
                min(m.as_of_date) AS membership_date
            FROM stock.index_membership_snapshot m JOIN dates d USING(index_code,as_of_date)
            LEFT JOIN stock.stock_basic b USING(ts_code) WHERE m.source='tushare'
            GROUP BY m.ts_code,b.name,b.industry_l1,b.industry ORDER BY m.ts_code""",
            (as_of,),
        ).to_dict(orient="records")


def hourly_returns(codes, cutoff, previous, prior_bar):
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all("""
            SELECT b.ts_code, (100 * (b.close * f.adj_factor / (d.close * p.adj_factor) - 1))::float AS day_pct,
                   (100 * (b.close * f.adj_factor / (h.close * hf.adj_factor) - 1))::float AS hour_pct
            FROM stock.intraday_bar b JOIN stock.daily d ON d.ts_code=b.ts_code AND d.trade_date=%s
            JOIN stock.adj_factor p ON p.ts_code=d.ts_code AND p.trade_date=d.trade_date
            JOIN stock.adj_factor f ON f.ts_code=b.ts_code AND f.trade_date=b.bar_end::date
            JOIN stock.intraday_bar h ON h.ts_code=b.ts_code AND h.bar_end=%s AND h.interval_minutes=60
                AND h.source=b.source AND h.adjustment=b.adjustment AND h.close>0 AND h.volume>0
            JOIN stock.adj_factor hf ON hf.ts_code=h.ts_code AND hf.trade_date=h.bar_end::date AND hf.adj_factor>0
            WHERE b.ts_code=ANY(%s) AND b.bar_end=%s AND b.interval_minutes=60
              AND b.source='akshare-sina' AND b.adjustment='none' AND b.volume>0
              AND b.close>0 AND d.close>0 AND f.adj_factor>0 AND p.adj_factor>0
        """, (previous, prior_bar, codes, cutoff))
    return {r["ts_code"]: (r["day_pct"], r["hour_pct"]) for r in rows}


def previous_screen_breadth(start, end):
    with PgClient(read_only=True) as pg:
        seed = pg.fetch_one("""
            SELECT payload->'guard_seed' AS days FROM stock.backtest_run
            WHERE strategy_id='dual_volume_release' AND universe_mode='combined'
              AND end_date<=%s AND payload ? 'guard_seed'
            ORDER BY end_date DESC,created_at DESC LIMIT 1""", (end,)) if pg.table_exists("stock", "backtest_run") else None
        rows = pg.fetch_all("""
            SELECT DISTINCT ON (as_of::date) as_of::date AS day,
                   (metadata#>>'{market_breadth,day,advance}')::float AS advance
            FROM stock.trend_scan WHERE as_of::date BETWEEN %s AND %s
              AND metadata#>>'{market_breadth,day,advance}' IS NOT NULL
              AND metadata#>>'{config,universe_scope}'='sh_sz_non_st'
            ORDER BY as_of::date,created_at DESC""", (start, end)) if pg.table_exists("stock", "trend_scan") else []
    return {**((seed or {}).get("days") or {}), **{str(r["day"]): r["advance"] for r in rows}}


def inputs(codes: list[str], start: str, end: str, *, interval: int = 60):
    with PgClient(read_only=True) as pg:
        return pg.fetch_df_stream(
            """SELECT b.ts_code,b.bar_end,b.open,b.high,b.low,b.close,b.volume,b.amount,f.adj_factor
            FROM stock.intraday_bar b LEFT JOIN stock.adj_factor f
            ON f.ts_code=b.ts_code AND f.trade_date=b.bar_end::date
            WHERE b.ts_code=ANY(%s) AND b.interval_minutes=%s AND b.source='akshare-sina' AND b.adjustment='none'
            AND b.bar_end>=%s::date AND b.bar_end<=%s::timestamp ORDER BY b.ts_code,b.bar_end""",
            (codes, interval, start, end),
        )


def daily_inputs(codes: list[str], start: str, end: str):
    """Native daily bars; Tushare lots/thousand CNY become shares/CNY."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_df_stream(
            """SELECT d.ts_code,d.trade_date::timestamp+interval '15 hours' AS bar_end,
            d.open,d.high,d.low,d.close,d.vol*100 AS volume,d.amount*1000 AS amount,f.adj_factor
            FROM stock.daily d LEFT JOIN stock.adj_factor f USING(ts_code,trade_date)
            WHERE d.ts_code=ANY(%s) AND d.trade_date>=%s::date AND d.trade_date::timestamp+interval '15 hours'<=%s::timestamp
            AND d.vol>0 ORDER BY d.ts_code,d.trade_date""",
            (codes, start, end),
        )


def missing_adjustments(start: str, end: str):
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            """SELECT b.ts_code,array_agg(DISTINCT b.bar_end::date ORDER BY b.bar_end::date) AS dates
            FROM stock.intraday_bar b LEFT JOIN stock.adj_factor f
            ON f.ts_code=b.ts_code AND f.trade_date=b.bar_end::date
            WHERE b.interval_minutes=60 AND b.source='akshare-sina' AND b.adjustment='none'
            AND b.bar_end>=%s::date AND b.bar_end<%s::date+1 AND f.adj_factor IS NULL
            GROUP BY b.ts_code ORDER BY b.ts_code""",
            (start, end),
        )


def missing_daily_adjustments(start: str, end: str):
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            """SELECT d.ts_code,array_agg(d.trade_date ORDER BY d.trade_date) AS dates
            FROM stock.daily d LEFT JOIN stock.adj_factor f USING(ts_code,trade_date)
            WHERE d.trade_date BETWEEN %s::date AND %s::date AND d.vol>0 AND f.adj_factor IS NULL
            GROUP BY d.ts_code ORDER BY d.ts_code""", (start, end))


def save_adjustments(frame):
    with PgClient() as pg:
        pg.upsert_df(frame, "stock", "adj_factor", ["ts_code", "trade_date"])


def publish(run_id: str, as_of: str, version: str, metadata: dict, rows: list[dict]):
    with PgClient() as pg:
        _insert_snapshot(pg, run_id, as_of, version, metadata, rows)


def _insert_snapshot(pg, run_id, as_of, version, metadata, rows):
    pg.execute("INSERT INTO stock.trend_scan(run_id,as_of,version,metadata) VALUES (%s,%s,%s,%s)",
               (run_id, as_of, version, Json(metadata)))
    execute_values(pg.cur, "INSERT INTO stock.trend_signal(run_id,ts_code,payload) VALUES %s",
                   [(run_id, r["ts_code"], Json(r)) for r in rows], page_size=500)


def replace_official_history(snapshots, *, version, release, execution, old_screens, old_releases):
    """Switch validated history and expire its superseded official accounts in one transaction."""
    with PgClient() as pg:
        pg.execute("SELECT pg_advisory_xact_lock(hashtext('official_trend_history'))")
        if not pg.fetch_one("""SELECT 1 FROM stock.backtest_run WHERE strategy_id='dual_volume_release'
                AND universe_mode='combined' AND payload->>'strategy_version'=%s
                AND payload->>'execution_version'=%s LIMIT 1""", (release, execution)):
            raise ValueError("The audited replacement account has not been published")
        old = pg.fetch_all("SELECT run_id::text,as_of::date AS day FROM stock.trend_scan WHERE version=ANY(%s)",
                           (old_screens,))
        days = set()
        for run_id, as_of, metadata, rows in snapshots:
            day = as_of[:10]
            if day in days or metadata.get("strategy_version") != version or not metadata.get("reconstructed"):
                raise ValueError("Invalid staged screen")
            days.add(day)
            # Preserve an actual publication if a live scan already exists for the cutoff.
            if pg.fetch_one("""SELECT 1 FROM stock.trend_scan WHERE version=%s AND as_of=%s
                      AND metadata->'reconstructed' IS DISTINCT FROM 'true'::jsonb""", (version, as_of)):
                continue
            pg.execute("""DELETE FROM stock.trend_scan WHERE run_id=%s AND version=%s
                          AND metadata->'reconstructed'='true'::jsonb""", (run_id, version))
            _insert_snapshot(pg, run_id, as_of, version, metadata, rows)
        if not days or any(str(row["day"]) not in days for row in old):
            raise ValueError("Missing a replacement for an existing official snapshot")
        pg.execute("DELETE FROM stock.trend_scan WHERE version=ANY(%s)", (old_screens,))
        pg.execute("""DELETE FROM stock.backtest_run WHERE strategy_id='dual_volume_release'
                   AND payload->>'strategy_version'=ANY(%s)""", (old_releases,))
        return {"days": len(days), "removed_runs": [r["run_id"] for r in old], "removed_backtests": pg.cur.rowcount}


def latest_snapshot(run_id: str | None = None, include_rows: bool = True, *,
                    min_numeric_score: int | None = None, code: str | None = None):
    with PgClient(read_only=True) as pg:
        # Missing schema is a friendly first-run state, without request-time DDL.
        if not pg.fetch_one("SELECT to_regclass('stock.trend_scan') AS name")["name"]:
            return None
        run = pg.fetch_one(
            """SELECT run_id::text,created_at,as_of,version,metadata FROM stock.trend_scan
            WHERE (%s::uuid IS NULL OR run_id=%s::uuid)
            ORDER BY as_of DESC,created_at DESC,run_id DESC LIMIT 1""",
            (run_id, run_id),
        )
        if run is None:
            return None
        rows = []
        if include_rows:
            sql = "SELECT payload FROM stock.trend_signal WHERE run_id=%s"
            params = [run["run_id"]]
            if code is not None:
                sql += " AND ts_code=%s"
                params.append(code)
            if min_numeric_score is not None:
                # Historical strings and missing scores still go through the caller's rules.
                sql += """ AND (jsonb_typeof(payload->'score') IS DISTINCT FROM 'number'
                             OR payload->'score' >= to_jsonb(%s::int))"""
                params.append(min_numeric_score)
            rows = pg.fetch_all(sql + " ORDER BY ts_code", params, as_dict=False)
    return {**_public_run(run), "data": [payload for (payload,) in rows]}


def published_chart_events(run_id, code):
    with PgClient(read_only=True) as pg:
        return pg.fetch_all("""
            WITH versions(version, release_order) AS (VALUES
                ('60f-dual-volume-v1.0', 0), ('60f-v4-dual-volume-regime-1', 0),
                ('60f-resonance-v1.1', 1), ('60f-resonance-v1.2', 2), ('60f-resonance-v1.3', 3),
                ('60f-resonance-v1.4', 4), ('60f-resonance-v1.5', 5), ('60f-resonance-v1.6', 6)
            ), anchor AS (
                SELECT as_of,created_at,version FROM stock.trend_scan WHERE run_id=%s
            ), runs AS (
                SELECT DISTINCT ON (scan.as_of,scan.version) scan.run_id,scan.version,scan.as_of,scan.created_at,
                       coalesce(scan.metadata->'reconstructed'='true'::jsonb,false) AS reconstructed
                FROM anchor LEFT JOIN versions a ON a.version=anchor.version
                JOIN stock.trend_scan scan ON scan.as_of <= anchor.as_of
                    AND (scan.created_at <= anchor.created_at OR
                         (scan.version=anchor.version AND scan.metadata->'reconstructed'='true'::jsonb))
                    AND (scan.version=anchor.version OR scan.version IN
                        (SELECT version FROM versions WHERE release_order < a.release_order))
                ORDER BY scan.as_of,scan.version,scan.created_at DESC,scan.run_id DESC
            ), snapshots AS (
                SELECT runs.*,signal.payload FROM runs
                JOIN stock.trend_signal signal ON signal.run_id=runs.run_id AND signal.ts_code=%s
            ), baseline AS (
                SELECT s.* FROM snapshots s, anchor
                WHERE anchor.version IN (SELECT version FROM versions WHERE release_order > 0)
                    AND s.version IN (SELECT version FROM versions WHERE release_order = 0)
                ORDER BY as_of DESC,created_at DESC,run_id DESC LIMIT 1
            ), events AS (
                SELECT version,payload#>>'{trend60,origin}' AS origin,payload->>'bar_end' AS at,
                       payload->>'pattern' AS family,payload->'eligible'='true'::jsonb AS entry,reconstructed AS replay
                FROM snapshots WHERE payload->'setup_watch'='true'::jsonb
                UNION ALL
                SELECT version,e->>'origin',e->>'at',e->>'family',(e->>'entry')::boolean,reconstructed
                FROM snapshots CROSS JOIN LATERAL jsonb_array_elements(payload->'screen_events') e
                WHERE version IN (SELECT version FROM versions WHERE release_order > 0)
                UNION ALL
                SELECT version,e->>'origin',e->>'at',e->>'family',(e->>'entry')::boolean,true
                FROM baseline CROSS JOIN LATERAL jsonb_array_elements(payload->'screen_events') e
            )
            SELECT DISTINCT * FROM events WHERE origin IS NOT NULL
        """, (run_id, code))


def _public_run(run):
    # JSONB metadata and payloads are already decoded. Only these SQL timestamps
    # need the historical wire format (space separator and session UTC offset).
    return {**run, "as_of": str(run["as_of"]), "created_at": str(run["created_at"])}


def visible_close_snapshot(session_day, published_by):
    with PgClient(read_only=True) as pg:
        row = pg.fetch_one(
            """SELECT run_id::text,as_of,created_at,version,metadata FROM stock.trend_scan
            WHERE as_of < %s::date AND created_at <= %s AND metadata->'reconstructed' IS DISTINCT FROM 'true'::jsonb
            ORDER BY as_of DESC,created_at DESC,run_id DESC LIMIT 1""",
            (session_day, published_by),
        )
    return _public_run(row) if row else None


def history_days(end: str, limit: int = 260):
    """One published snapshot per signal date, retaining its original version."""
    with PgClient(read_only=True) as pg:
        if not pg.fetch_one("SELECT to_regclass('stock.trend_scan') AS name")["name"]:
            return []
        rows = pg.fetch_all(
            """SELECT DISTINCT ON (as_of::date) run_id::text,as_of,created_at,version
            FROM stock.trend_scan WHERE as_of<=%s::timestamp
            ORDER BY as_of::date DESC,as_of DESC,created_at DESC,run_id DESC LIMIT %s""",
            (end, limit),
        )
    return [_public_run(row) for row in rows]


def trading_days(start: str, end: str):
    with PgClient(read_only=True) as pg:
        return [str(r["cal_date"]) for r in pg.fetch_all(
            """SELECT cal_date FROM stock.trade_calendar WHERE exchange='SSE'
            AND is_open=1 AND cal_date>=%s::date AND cal_date<=%s::date ORDER BY cal_date""",
            (start, end),
        )]


def tracking_history(end: str, limit=120, *, published_only=False):
    """Bounded historical candidates in two reads, including empty scan days."""
    with PgClient(read_only=True) as pg:
        if not pg.fetch_one("SELECT to_regclass('stock.trend_scan') AS name")["name"]:
            return []
        runs = pg.fetch_all(
            """SELECT DISTINCT ON (as_of::date) run_id::text,as_of,created_at,version,metadata
            FROM stock.trend_scan WHERE as_of<=%s::timestamp
              AND (NOT %s OR metadata->'reconstructed' IS DISTINCT FROM 'true'::jsonb)
            ORDER BY as_of::date DESC,as_of DESC,created_at DESC,run_id DESC LIMIT %s""", (end, published_only, limit))
        if not runs:
            return []
        rows = pg.fetch_all(
            f"""SELECT run_id::text,payload - ARRAY['evidence','checks','screen_events']::text[] AS payload FROM stock.trend_signal
            WHERE run_id=ANY(%s::uuid[]) AND {TRACKING_SCORE_PREDICATE}
            ORDER BY run_id,ts_code""", ([r["run_id"] for r in runs],))
    grouped = {r["run_id"]: [] for r in runs}
    for row in rows:
        grouped[row["run_id"]].append(row["payload"])
    return [{**_public_run(r), "data": grouped[r["run_id"]]} for r in runs]
