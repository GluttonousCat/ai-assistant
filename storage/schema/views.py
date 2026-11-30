"""Views schema definitions; SQL moved without changing table names."""
from storage.schema.connection import all_present, ddl_cursor

# Wide-table views (simplify Agent/LLM queries)
# ============================================================

DDL_VIEW_FINANCIAL_SUMMARY = """
CREATE OR REPLACE VIEW fin.v_financial_summary AS
SELECT
    i.ts_code,
    i.end_date,
    i.ann_date,
    i.total_revenue,
    i.revenue,
    i.operate_profit,
    i.total_profit,
    i.n_income,
    i.n_income_attr_p,
    i.basic_eps,
    i.rd_exp,
    b.total_assets,
    b.total_liab,
    b.total_hldr_eqy_exc_min_int,
    b.money_cap,
    b.accounts_receiv,
    b.inventories,
    b.goodwill,
    c.n_cashflow_act,
    c.n_cashflow_inv_act,
    c.n_cash_flows_fnc_act,
    f.roe,
    f.roe_waa,
    f.netprofit_yoy,
    f.or_yoy,
    f.grossprofit_margin,
    f.netprofit_margin,
    f.debt_to_assets,
    f.current_ratio,
    f.quick_ratio
FROM fin.income i
LEFT JOIN fin.balancesheet b
    ON i.ts_code = b.ts_code AND i.end_date = b.end_date AND i.report_type = b.report_type
LEFT JOIN fin.cashflow c
    ON i.ts_code = c.ts_code AND i.end_date = c.end_date AND i.report_type = c.report_type
LEFT JOIN fin.fina_indicator f
    ON i.ts_code = f.ts_code AND i.end_date = f.end_date AND i.report_type = f.report_type
WHERE i.report_type = '1';
"""

DDL_VIEW_DAILY_VALUATION = """
CREATE OR REPLACE VIEW stock.v_daily_valuation AS
SELECT
    d.trade_date,
    d.ts_code,
    s.name,
    s.industry,
    d.open, d.high, d.low, d.close, d.vol, d.amount, d.pct_chg,
    db.turnover_rate,
    db.pe_ttm,
    db.pb,
    db.ps_ttm,
    db.total_mv,
    db.circ_mv
FROM stock.daily d
LEFT JOIN stock.daily_basic db
    ON d.trade_date = db.trade_date AND d.ts_code = db.ts_code
LEFT JOIN stock.stock_basic s
    ON d.ts_code = s.ts_code;
"""

# The current SW industry of every stock: an L2 membership together with its L1
# parent, or a direct L1 membership. The Text-to-SQL rule engine, the Agent's data
# dictionary and tools/market/sync_industry read it. Until 2026-11-30 only the
# production database carried it; this is its definition, taken from there.
DDL_VIEW_INDUSTRY_CURRENT = """
CREATE OR REPLACE VIEW stock.v_industry_current AS
SELECT m.con_code AS ts_code,
       m.index_code AS index_l2,
       c.industry_name AS industry_l2,
       p.index_code AS index_l1,
       p.industry_name AS industry_l1
FROM stock.stock_industry m
JOIN stock.index_classify c
    ON m.index_code = c.index_code AND c.level = 'L2'
LEFT JOIN stock.index_classify p
    ON c.parent_code = p.industry_code AND p.level = 'L1'
WHERE m.out_date IS NULL
UNION
SELECT m.con_code AS ts_code,
       NULL::varchar AS index_l2,
       NULL::varchar AS industry_l2,
       m.index_code AS index_l1,
       ci.industry_name AS industry_l1
FROM stock.stock_industry m
JOIN stock.index_classify ci
    ON m.index_code = ci.index_code AND ci.level = 'L1'
WHERE m.out_date IS NULL;
"""

# (schema, DDL). A view is created only where it is missing: replacing an existing
# view takes an exclusive lock on it for the duration of the statement.
VIEW_DDL = [
    ("fin", DDL_VIEW_FINANCIAL_SUMMARY),
    ("stock", DDL_VIEW_DAILY_VALUATION),
    ("stock", DDL_VIEW_INDUSTRY_CURRENT),
]

_ensured = False


def ensure_views() -> None:
    """Create the wide-table and industry views once per process, on the dedicated DDL connection.

    Call it after the ensure step of the tables the views read."""
    global _ensured
    if _ensured:
        return
    with ddl_cursor() as cur:
        cur.execute("SET lock_timeout='5s'")
        for schema, ddl in VIEW_DDL:
            if not all_present(cur, schema, [ddl]):
                cur.execute(ddl)
    _ensured = True


def init_views(pg_client=None) -> None:
    """Kept for older imports; the DDL runs through ensure_views()."""
    ensure_views()


# ============================================================
