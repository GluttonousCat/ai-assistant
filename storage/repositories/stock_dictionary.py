"""Reference rows behind the stock dictionary: names, aliases and industry levels."""

from storage.pg import PgClient


def stock_names() -> list[dict]:
    """ts_code and name of every stock in stock_basic."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all("SELECT ts_code, name FROM stock.stock_basic")


def stock_codes() -> list[str]:
    """Every ts_code in stock_basic; the table itself is the tradable whitelist."""
    return [row["ts_code"] for row in stock_names()]


def listed_stocks() -> list[dict]:
    """ts_code and name of the stocks listed today, by code."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT ts_code, name FROM stock.stock_basic "
            "WHERE delist_date IS NULL OR delist_date > current_date "
            "ORDER BY ts_code"
        )


def stocks_in(codes) -> list[dict]:
    """ts_code and name of the given stocks."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT ts_code, name FROM stock.stock_basic WHERE ts_code = ANY(%s)",
            (list(codes),),
        )


def stock_aliases() -> list[dict]:
    """alias and ts_code of every extra name a stock goes by."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all("SELECT alias, ts_code FROM stock.stock_alias")


def industry_levels() -> list[dict]:
    """Shenwan level-1 and level-2 industries: index_code, industry_name, level."""
    with PgClient(read_only=True) as pg:
        return pg.fetch_all(
            "SELECT index_code, industry_name, level FROM stock.index_classify "
            "WHERE level IN ('L1','L2')"
        )
