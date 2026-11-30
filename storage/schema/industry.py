"""Industry schema definitions; SQL moved without changing table names."""
# SW industry classification (SW2021) + stock-to-industry mapping
# ============================================================

DDL_INDEX_CLASSIFY = """
CREATE TABLE IF NOT EXISTS stock.index_classify (
    index_code     VARCHAR(16) PRIMARY KEY,  -- industry index code (801125.SI)
    industry_name  VARCHAR(32) NOT NULL,     -- industry name (e.g. liquor II)
    level          VARCHAR(4),               -- L1/L2/L3
    industry_code  VARCHAR(16),              -- industry code (340500)
    is_pub         SMALLINT,                 -- public industry or not
    parent_code    VARCHAR(16),              -- parent industry code (340000)
    src            VARCHAR(16),              -- source (SW2021)
    upd_date       VARCHAR(16)               -- update date
);
COMMENT ON TABLE stock.index_classify IS '申万行业分类 (SW2021)';
"""

DDL_STOCK_INDUSTRY = """
CREATE TABLE IF NOT EXISTS stock.stock_industry (
    index_code    VARCHAR(16) NOT NULL,   -- level-2 industry index code
    con_code      VARCHAR(16) NOT NULL,   -- constituent ts_code
    in_date       VARCHAR(16),            -- inclusion date (YYYYMMDD)
    out_date      VARCHAR(16),            -- exclusion date (empty = still in)
    is_new        VARCHAR(2),             -- N=no Y=yes (newly included)
    PRIMARY KEY (index_code, con_code)
);
CREATE INDEX IF NOT EXISTS idx_stock_ind_con ON stock.stock_industry (con_code);
COMMENT ON TABLE stock.stock_industry IS '个股 -> 申万二级行业映射';
"""


# ============================================================
# (industry DDL lives above: DDL_INDEX_CLASSIFY + DDL_STOCK_INDUSTRY)
# ============================================================


DDL_CHAIN_EXTRACT = """
CREATE TABLE IF NOT EXISTS fin.chain_extract (
    id          SERIAL PRIMARY KEY,
    report_id   INTEGER NOT NULL REFERENCES fin.report_meta(report_id) ON DELETE CASCADE,
    segment     VARCHAR(128) NOT NULL,       -- 环节/产品/材料 原文短语
    direction   VARCHAR(16),                 -- upstream/midstream/downstream/other
    companies   TEXT,                        -- 关联公司 (原文表述, 顿号分隔, 最多4个)
    confidence  NUMERIC(4,2),                -- 0-1 实质讨论程度
    created_at  TIMESTAMP DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chain_extract_segment ON fin.chain_extract (segment);
CREATE INDEX IF NOT EXISTS idx_chain_extract_report ON fin.chain_extract (report_id);
COMMENT ON TABLE fin.chain_extract IS '研报产业链环节抽取 (每篇报告x每环节一行, 幂等重抽)';
"""


_ensured = set()


def ensure_industry_schema() -> None:
    """Create the SW classification and mapping tables once per process."""
    if "industry" in _ensured:
        return
    from storage.schema.connection import ddl_cursor

    with ddl_cursor() as cursor:
        cursor.execute("SET lock_timeout='5s'")
        cursor.execute("SELECT to_regclass('stock.index_classify'), to_regclass('stock.stock_industry')")
        if not all(cursor.fetchone()):
            cursor.execute(DDL_INDEX_CLASSIFY)
            cursor.execute(DDL_STOCK_INDUSTRY)
    _ensured.add("industry")


def ensure_chain_extract_schema():
    """Create fin.chain_extract once per process; it used to be checked before every read."""
    if "chain_extract" in _ensured:
        return
    from storage.schema.connection import ddl_cursor

    with ddl_cursor() as cursor:
        cursor.execute("SET lock_timeout='5s'")
        cursor.execute("SELECT to_regclass('fin.chain_extract')")
        if not cursor.fetchone()[0]:
            cursor.execute(DDL_CHAIN_EXTRACT)
    _ensured.add("chain_extract")
