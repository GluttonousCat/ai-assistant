"""Read daily Shanghai/Shenzhen A-share breadth on the exchange calendar."""

from storage.pg import PgClient


def market_breadth_inputs(start, end):
    """Return fixed 9.5% price-event counts and independent actual-limit coverage.

    One-word up moves require turnover >= 1 percent. A missing turnover observation
    only makes the up flag unknown when the turnover test could change it.
    """
    with PgClient(read_only=True) as pg:
        return pg.fetch_df_stream(
            """
            WITH sessions AS (
                SELECT cal_date, pretrade_date FROM stock.trade_calendar
                WHERE exchange='SSE' AND is_open=1
                  AND cal_date BETWEEN %(start)s AND %(end)s
            ), requested AS (
                SELECT d.ts_code, d.trade_date, d.open, d.high, d.low, d.close, d.pre_close
                FROM stock.daily d JOIN sessions s ON s.cal_date=d.trade_date
                WHERE d.vol>0 AND d.ts_code ~ '^(6[0-9]{5}[.]SH|[03][0-9]{5}[.]SZ)$'
            ), with_history AS (
                SELECT * FROM requested
                UNION ALL
                SELECT h.* FROM (SELECT DISTINCT ts_code FROM requested) c
                CROSS JOIN LATERAL (
                    SELECT p.ts_code, p.trade_date, p.open, p.high, p.low, p.close, p.pre_close
                    FROM stock.daily p
                    WHERE p.ts_code=c.ts_code AND p.trade_date<%(start)s AND p.vol>0
                    ORDER BY p.trade_date DESC LIMIT 20
                ) h
            ), bars AS (
                SELECT d.ts_code, d.trade_date, d.open, d.high, d.close, d.pre_close,
                       b.turnover_rate, l.up_limit, l.down_limit,
                       (d.open>0 AND d.close>0 AND d.low>0 AND d.pre_close>0
                        AND d.high>=greatest(d.open,d.close)
                        AND d.low<=least(d.open,d.close)) IS TRUE AS valid
                FROM with_history d
                LEFT JOIN stock.daily_basic b USING(trade_date,ts_code)
                LEFT JOIN stock.daily_price_limit l USING(trade_date,ts_code)
            ), flags AS (
                SELECT *,
                       CASE WHEN NOT valid THEN NULL
                            WHEN close < 1.095 * pre_close THEN false
                            WHEN open=high AND high=close THEN
                                CASE WHEN turnover_rate >= 0 THEN turnover_rate >= 1 END
                            ELSE true END AS is_up,
                       CASE WHEN valid THEN close <= 0.905 * pre_close END AS is_down,
                       (valid AND up_limit > down_limit AND down_limit > 0)
                           IS TRUE AS limits_known
                FROM bars
            ), recent_events AS (
                SELECT *, count(is_up) OVER history AS prior_count,
                       count(*) FILTER (WHERE is_up) OVER history AS prior_up
                FROM flags WINDOW history AS (
                    PARTITION BY ts_code ORDER BY trade_date
                    ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
                )
            ), breadth AS (
                SELECT trade_date, count(*) AS universe_count,
                       count(is_up) AS observed_count,
                       count(*) FILTER (WHERE valid AND prior_count=20) AS history_count,
                       count(*) FILTER (WHERE is_up) AS limit_up_count,
                       count(*) FILTER (WHERE is_down) AS limit_down_count,
                       count(*) FILTER (WHERE valid AND prior_count=20 AND prior_up>=5
                                         AND high-close >= 0.08*pre_close) AS high_face_count,
                       count(*) FILTER (WHERE limits_known) AS actual_limit_observed_count,
                       count(*) FILTER (WHERE limits_known AND close=up_limit) AS actual_limit_up_count,
                       count(*) FILTER (WHERE limits_known AND close=down_limit) AS actual_limit_down_count
                FROM recent_events WHERE trade_date >= %(start)s GROUP BY trade_date
            )
            SELECT s.cal_date AS trade_date, s.pretrade_date AS previous_trade_date,
                   (SELECT count(*) FROM stock.stock_basic u
                    WHERE u.ts_code ~ '^(6[0-9]{5}[.]SH|[03][0-9]{5}[.]SZ)$'
                      AND u.list_date <= s.cal_date
                      AND (u.delist_date IS NULL OR u.delist_date >= s.cal_date))
                       AS listing_reference_count,
                   coalesce(b.universe_count,0) AS universe_count,
                   coalesce(b.observed_count,0) AS observed_count,
                   coalesce(b.history_count,0) AS history_count,
                   b.limit_up_count, b.limit_down_count, b.high_face_count,
                   coalesce(b.actual_limit_observed_count,0) AS actual_limit_observed_count,
                   CASE WHEN b.actual_limit_observed_count>0 THEN b.actual_limit_up_count END
                       AS actual_limit_up_count,
                   CASE WHEN b.actual_limit_observed_count>0 THEN b.actual_limit_down_count END
                       AS actual_limit_down_count,
                   CASE WHEN idx.close>0 AND prev.close>0 THEN idx.close/prev.close-1 END
                       AS hs300_return
            FROM sessions s LEFT JOIN breadth b ON b.trade_date=s.cal_date
            LEFT JOIN stock.index_daily idx ON idx.trade_date=s.cal_date AND idx.ts_code='000300.SH'
            LEFT JOIN stock.index_daily prev ON prev.trade_date=s.pretrade_date AND prev.ts_code='000300.SH'
            ORDER BY s.cal_date
            """,
            {"start": start, "end": end},
        )


def closing_review_days():
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all("""
            SELECT DISTINCT s.as_of::date AS day FROM stock.trend_scan s
            WHERE s.as_of::time >= time '15:00' AND EXISTS (
                SELECT 1 FROM stock.listed_universe_snapshot u WHERE u.snapshot_date=s.as_of::date
            ) ORDER BY day DESC LIMIT 20
        """)
    return [row["day"] for row in rows]


def closing_review_rows(day):
    with PgClient(read_only=True) as pg:
        return pg.fetch_all("""
            WITH sessions AS (
                SELECT cal_date FROM stock.trade_calendar WHERE exchange='SSE' AND is_open=1
                  AND cal_date < %(day)s ORDER BY cal_date DESC LIMIT 20
            ), history AS (
                SELECT d.ts_code, min(d.close*a.adj_factor) AS prior_low, count(*) AS bars
                FROM sessions h JOIN stock.daily d ON d.trade_date=h.cal_date
                JOIN stock.adj_factor a ON a.trade_date=d.trade_date AND a.ts_code=d.ts_code
                WHERE d.vol>0 AND d.close>0 AND a.adj_factor>0 GROUP BY d.ts_code
            )
            SELECT u.ts_code, u.name, nullif(trim(s.industry_l2),'') AS industry,
                   CASE WHEN d.vol>0 AND d.close>0 AND d.pre_close>0
                        THEN d.pct_chg::float END AS move,
                   b.circ_mv::float AS weight,
                   CASE WHEN h.bars=20 AND a.adj_factor>0 AND d.close>0 AND d.vol>0
                        THEN d.close*a.adj_factor < h.prior_low*(1-1e-10) END AS new_low
            FROM stock.listed_universe_snapshot u
            LEFT JOIN stock.stock_basic s USING(ts_code)
            LEFT JOIN stock.daily d ON d.ts_code=u.ts_code AND d.trade_date=u.snapshot_date
            LEFT JOIN stock.adj_factor a ON a.ts_code=d.ts_code AND a.trade_date=d.trade_date
            LEFT JOIN stock.daily_basic b ON b.ts_code=u.ts_code AND b.trade_date=(SELECT max(cal_date) FROM sessions)
            LEFT JOIN history h ON h.ts_code=u.ts_code
            WHERE u.snapshot_date=%(day)s ORDER BY u.ts_code
        """, {"day": day})
