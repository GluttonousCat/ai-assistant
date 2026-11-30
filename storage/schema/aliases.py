"""Aliases schema definitions; SQL moved without changing table names."""
# Stock alias dictionary (short names / nicknames -> ts_code)
# ============================================================

DDL_STOCK_ALIAS = """
CREATE TABLE IF NOT EXISTS stock.stock_alias (
    alias       VARCHAR(32) PRIMARY KEY,   -- alias (short name / nickname)
    ts_code     VARCHAR(16) NOT NULL,      -- canonical code
    alias_type  VARCHAR(8) DEFAULT 'nick', -- nickname/abbr/cypher
    created_at  TIMESTAMP DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_stock_alias_ts ON stock.stock_alias (ts_code);
COMMENT ON TABLE stock.stock_alias IS '股票别名词典(简称/外号/谐音)';
"""

# Seed aliases (initial coverage of common short names; extend manually later)
SEED_ALIASES: dict = {
    # Banks
    "平安银行": "000001.SZ", "平银": "000001.SZ",
    "招商银行": "600036.SH", "招行": "600036.SH",
    "工商银行": "601398.SH", "工行": "601398.SH",
    "建设银行": "601939.SH", "建行": "601939.SH",
    "农业银行": "601288.SH", "农行": "601288.SH",
    "中国银行": "601988.SH", "中行": "601988.SH",
    "交通银行": "601328.SH", "交行": "601328.SH",
    "浦发银行": "600000.SH", "浦发": "600000.SH",
    "兴业银行": "601166.SH", "兴业": "601166.SH",
    "民生银行": "600016.SH", "民生": "600016.SH",
    "宁波银行": "002142.SZ", "宁波": "002142.SZ",
    # Baijiu liquor
    "贵州茅台": "600519.SH", "茅台": "600519.SH", "毛子": "600519.SH", "贵茅": "600519.SH",
    "五粮液": "000858.SZ", "五粮": "000858.SZ",
    "泸州老窖": "000568.SZ", "泸州": "000568.SZ", "泸老窖": "000568.SZ",
    "洋河股份": "002304.SZ", "洋河": "002304.SZ",
    "山西汾酒": "600809.SH", "汾酒": "600809.SH",
    "古井贡酒": "000596.SZ", "古井": "000596.SZ",
    # Tech / semiconductors
    "宁德时代": "300750.SZ", "宁德": "300750.SZ", "曾毓群家": "300750.SZ",
    "比亚迪": "002594.SZ", "比王": "002594.SZ", "BYD": "002594.SZ",
    "中芯国际": "688981.SH", "中芯": "688981.SH",
    "北方华创": "002371.SZ", "北华": "002371.SZ",
    "韦尔股份": "603501.SH", "韦尔": "603501.SH",
    "兆易创新": "603986.SH", "兆易": "603986.SH", "赵毅": "603986.SH", "赵姨": "603986.SH",
    "汇顶科技": "603160.SH", "汇顶": "603160.SH",
    "卓胜微": "300782.SZ", "卓胜": "300782.SZ",
    "圣邦股份": "300661.SZ", "圣邦": "300661.SZ",
    # Consumer electronics / PCB
    "立讯精密": "002475.SZ", "立讯": "002475.SZ",
    "歌尔股份": "002241.SZ", "歌尔": "002241.SZ",
    "京东方A": "000725.SZ", "京东方": "000725.SZ", "京东方A": "000725.SZ",
    "深南电路": "002916.SZ", "深南": "002916.SZ",
    "沪电股份": "002463.SZ", "沪电": "002463.SZ",
    "生益科技": "600183.SH", "生益": "600183.SH",
    "胜宏科技": "300476.SZ", "胜宏": "300476.SZ",
    "鹏鼎控股": "002938.SZ", "鹏鼎": "002938.SZ",
    # New energy
    "隆基绿能": "601012.SH", "隆基": "601012.SH",
    "通威股份": "600438.SH", "通威": "600438.SH",
    "阳光电源": "300274.SZ", "阳光": "300274.SZ",
    "亿纬锂能": "300014.SZ", "亿纬": "300014.SZ",
    "赣锋锂业": "002460.SZ", "赣锋": "002460.SZ",
    "天齐锂业": "002466.SZ", "天齐": "002466.SZ",
    # Pharma
    "药明康德": "603259.SH", "药明": "603259.SH",
    "恒瑞医药": "600276.SH", "恒瑞": "600276.SH",
    "迈瑞医疗": "300760.SZ", "迈瑞": "300760.SZ",
    "爱尔眼科": "300015.SZ", "爱尔": "300015.SZ",
    "片仔癀": "600436.SH", "片仔癀": "600436.SH",
    # Home appliances / consumer
    "美的集团": "000333.SZ", "美的": "000333.SZ",
    "格力电器": "000651.SZ", "格力": "000651.SZ",
    "海尔智家": "600690.SH", "海尔": "600690.SH",
    # Internet / brokers
    "东方财富": "300059.SZ", "东财": "300059.SZ", "东方财富": "300059.SZ",
    "同花顺": "300033.SZ",
    "中信证券": "600030.SH", "中信": "600030.SH",
    "中国平安": "601318.SH", "平安": "601318.SH", "平保": "601318.SH",
    "万科A": "000002.SZ", "万科": "000002.SZ",
    "深振业A": "000006.SZ", "深振业": "000006.SZ",
}

_ensured = False


def ensure_stock_alias() -> None:
    """Create the alias table and load the seed where the table is new or empty (once per process)."""
    global _ensured
    if _ensured:
        return
    from storage.schema.connection import all_present, ddl_cursor

    with ddl_cursor() as cur:
        cur.execute("SET lock_timeout='5s'")
        present = all_present(cur, "stock", [DDL_STOCK_ALIAS])
        if not present:
            cur.execute(DDL_STOCK_ALIAS)
        cur.execute("SELECT 1 FROM stock.stock_alias LIMIT 1")
        if cur.fetchone() is None:
            # Aliases that exist keep theirs; the seed only fills an empty dictionary.
            cur.executemany(
                "INSERT INTO stock.stock_alias (alias, ts_code) VALUES (%s, %s) "
                "ON CONFLICT (alias) DO NOTHING",
                list(SEED_ALIASES.items()),
            )
    _ensured = True


# ============================================================
