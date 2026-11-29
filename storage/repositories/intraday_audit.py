"""Read-only minute-bar coverage and reconciliation against daily and native 60F bars."""
from __future__ import annotations

from datetime import datetime, timedelta

from storage.pg import PgClient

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


def interval_last_days(interval: int, codes=None) -> dict:
    """Actual last bar date per symbol; never a market-wide watermark.

    Given codes the read goes through the primary key; without them the whole
    interval is aggregated (hundreds of milliseconds on the current table).
    """
    scope = "AND ts_code=ANY(%s)" if codes is not None else ""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            f"""SELECT ts_code,max(bar_end)::date AS last_day FROM stock.intraday_bar
            WHERE interval_minutes=%s AND source='akshare-sina' AND adjustment='none'
            {scope} GROUP BY ts_code""",
            (interval, codes) if codes is not None else (interval,),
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


_COVERAGE_BUCKETS = ("partial", "traded_zero_bars", "daily_row_missing")
_COVERAGE_CLASSIFICATION = """
, classified AS (
    SELECT pairs.*, CASE
        WHEN vol > 0 AND n = %(expected)s THEN 'complete'
        WHEN vol > 0 AND n BETWEEN 1 AND %(expected)s - 1 THEN 'partial'
        WHEN vol > 0 AND n = 0 THEN 'traded_zero_bars'
        WHEN daily_code IS NULL THEN 'daily_row_missing'
        WHEN vol IS NULL THEN 'daily_null_volume'
        WHEN vol = 0 THEN 'daily_zero_volume'
    END AS bucket
    FROM pairs
)"""
_COVERAGE_TOTALS = """
SELECT count(*) AS expected_pairs, count(DISTINCT ts_code) AS universe_stocks,
       count(*) FILTER (WHERE bucket = 'complete') AS complete,
       count(*) FILTER (WHERE bucket = 'partial') AS partial,
       count(*) FILTER (WHERE bucket = 'traded_zero_bars') AS traded_zero_bars,
       count(*) FILTER (WHERE bucket = 'daily_row_missing') AS daily_row_missing,
       count(*) FILTER (WHERE bucket = 'daily_null_volume') AS daily_null_volume,
       count(*) FILTER (WHERE bucket = 'daily_zero_volume') AS daily_zero_volume,
       sum(amount_null) AS amount_null_bars
FROM classified"""


def _coverage_params(interval, start, end):
    return {"interval": interval, "start": start, "end": end,
            "expected": INTRADAY_BARS_PER_DAY[interval]}


def interval_coverage_summary(interval: int, start, end) -> dict:
    """Bucket every stock x trading-day pair against daily volume and listing."""
    params = _coverage_params(interval, start, end)
    with PgClient(read_only=True) as pg:
        return pg.fetch_one(_COVERAGE_CORE + _COVERAGE_CLASSIFICATION + _COVERAGE_TOTALS,
                            params)


def interval_coverage_details(interval: int, start, end, bucket: str, limit: int = 500) -> list:
    """Sample rows for one coverage bucket; used for suspension triage."""
    if bucket not in _COVERAGE_BUCKETS:
        raise ValueError("unknown coverage bucket")
    params = {**_coverage_params(interval, start, end), "bucket": bucket, "limit": limit}
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            _COVERAGE_CORE + _COVERAGE_CLASSIFICATION + """
            SELECT ts_code,cal_date,n,vol FROM classified WHERE bucket = %(bucket)s
            ORDER BY ts_code,cal_date LIMIT %(limit)s""",
            params,
        )


def interval_coverage_report(interval: int, start, end) -> tuple[dict, dict]:
    """Read totals and up to 500 ordered rows per detail bucket from one snapshot."""
    with PgClient(read_only=True) as pg:
        rows = pg.fetch_all(
            _COVERAGE_CORE + _COVERAGE_CLASSIFICATION + ", totals AS (" + _COVERAGE_TOTALS + """),
            samples AS (
                SELECT bucket, ts_code, cal_date, n, vol,
                       row_number() OVER (PARTITION BY bucket ORDER BY ts_code,cal_date) AS rn
                FROM classified WHERE bucket = ANY(%(buckets)s)
            )
            SELECT totals.*, s.bucket, s.ts_code, s.cal_date, s.n, s.vol
            FROM totals LEFT JOIN samples s ON s.rn <= 500
            ORDER BY s.bucket, s.ts_code, s.cal_date""",
            {**_coverage_params(interval, start, end), "buckets": list(_COVERAGE_BUCKETS)},
        )

    # The left join always returns totals, even when every bucket is empty.
    detail_fields = ("ts_code", "cal_date", "n", "vol")
    totals = {k: v for k, v in rows[0].items() if k != "bucket" and k not in detail_fields}
    buckets = {name: [] for name in _COVERAGE_BUCKETS}
    for row in rows:
        if row["bucket"] is not None:
            buckets[row["bucket"]].append({key: row[key] for key in detail_fields})
    return totals, buckets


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
    amount_diff = "abs(coalesce(m_amount,0) - coalesce(g_amount,0))"
    sample_filter = f"({mismatch}) OR m_volume <> g_volume OR {amount_diff} > %(amount_tolerance)s"
    params = {"start": start, "end": end, "codes": codes, "amount_tolerance": amount_tolerance}
    # The aggregate selects the symbols to sample; both reads need the same bars.
    with PgClient(read_snapshot=True) as pg:
        summary = pg.fetch_one(
            _MERGE_CORE + f"""
            SELECT
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL) AS comparable,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL
                AND m_open = g_open AND m_high = g_high AND m_low = g_low AND m_close = g_close
                AND m_volume = g_volume
                AND {amount_diff} <= %(amount_tolerance)s) AS consistent,
            count(*) FILTER (WHERE {mismatch}) AS price_mismatch,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL AND m_volume <> g_volume
                AND NOT ({mismatch})) AS volume_mismatch_only,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL
                AND {amount_diff} > %(amount_tolerance)s) AS amount_mismatch,
            max({amount_diff})
                FILTER (WHERE m_code IS NOT NULL AND g_code IS NOT NULL) AS max_amount_diff,
            count(*) FILTER (WHERE m_code IS NOT NULL AND g_code IS NULL) AS merged_without_native,
            count(*) FILTER (WHERE m_code IS NULL AND g_code IS NOT NULL) AS native_without_pair,
            array_agg(DISTINCT coalesce(m_code,g_code)) FILTER (WHERE {sample_filter}) AS sample_codes
            FROM joined""",
            params,
        )
        sample_codes = summary.pop("sample_codes")
        if not sample_codes:
            return {"summary": summary, "samples": []}
        samples = pg.fetch_all(
            _MERGE_CORE + f"""
            SELECT * FROM joined
            WHERE {sample_filter}
            ORDER BY m_code,m_end LIMIT 20""",
            {**params, "codes": sample_codes},
        )
    return {"summary": summary, "samples": samples}


def day_histogram(day: str) -> dict:
    """Pure bar-count histogram for one day, independent of daily reference."""
    with PgClient(read_only=True) as pg:
        def histogram(interval: int) -> list[dict]:
            return pg.fetch_all(
                """SELECT n,count(*) AS stocks FROM (
                     SELECT ts_code,count(*) AS n FROM stock.intraday_bar
                     WHERE interval_minutes=%s AND source='akshare-sina' AND adjustment='none'
                       AND bar_end >= %s::date AND bar_end < %s::date+1
                     GROUP BY ts_code) t GROUP BY n ORDER BY n""",
                (interval, day, day),
            )
        return {
            "day": day,
            "bars_30f": histogram(30),
            "bars_60f": histogram(60),
        }
