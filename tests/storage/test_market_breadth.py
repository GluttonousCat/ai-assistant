from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from core.config import get_config
from storage.pg import PgClient
from storage.repositories import market_breadth


@pytest.mark.integration
def test_breadth_thresholds_unknown_bars_and_prior_hot_history():
    fixture = """
        WITH daily(ts_code,trade_date,open,high,low,close,pre_close,vol) AS (
            SELECT '000001.SZ', DATE '2026-01-01'+n, 100,110,99,
                   CASE WHEN n<=5 THEN 109.5 ELSE 100 END,100,10
            FROM generate_series(1,20) n
            UNION ALL VALUES
                ('000001.SZ', DATE '2026-10-09', 100,120,99,109.5,100,10),
                ('000002.SZ', DATE '2026-10-09', 110,110,110,110,100,10),
                ('000003.SZ', DATE '2026-10-09', 100,101,90,90.5,100,10),
                ('600001.SH', DATE '2026-10-09', 100,NULL,90,91,100,10),
                ('600002.SH', DATE '2026-10-09', 110,110,110,110,100,10)
        ), daily_basic(ts_code,trade_date,turnover_rate) AS (
            VALUES ('600002.SH', DATE '2026-10-09',0.5)
        ), daily_price_limit(ts_code,trade_date,up_limit,down_limit) AS (
            VALUES ('000001.SZ', DATE '2026-10-09',110,90)
        ), stock_basic(ts_code,list_date,delist_date) AS (
            SELECT DISTINCT ts_code,DATE '2025-01-01',NULL::date FROM daily
        ), index_daily(ts_code,trade_date,close) AS (
            VALUES ('000300.SH', DATE '2026-10-09', 95.0),
                   ('000300.SH', DATE '2026-09-30', 100.0)
        ), trade_calendar(exchange,is_open,cal_date,pretrade_date) AS (
            VALUES ('SSE',1,DATE '2026-10-09',DATE '2026-09-30'),
                   ('SSE',1,DATE '2026-10-12',DATE '2026-10-09')
        ),
    """
    get_config()
    with PgClient(read_only=True) as pg:
        def read_fixture(query, params):
            query = fixture + query.lstrip().removeprefix("WITH ").replace("stock.", "")
            return pg.fetch_df_stream(query, params)

        with patch.object(market_breadth, "PgClient") as client:
            client.return_value = nullcontext(SimpleNamespace(fetch_df_stream=read_fixture))
            result = market_breadth.market_breadth_inputs("2026-10-09", "2026-10-12")
            client.assert_called_once_with(read_only=True)
    first, missing = result.itertuples(index=False)
    assert (first.universe_count, first.observed_count, first.history_count) == (5, 3, 1)
    assert (first.limit_up_count, first.limit_down_count, first.high_face_count) == (1, 1, 1)
    assert (first.actual_limit_observed_count, first.actual_limit_up_count) == (1, 0)
    assert float(first.hs300_return) == pytest.approx(-0.05)
    assert missing.universe_count == 0 and pd.isna(missing.limit_up_count)
    assert pd.isna(missing.hs300_return)
