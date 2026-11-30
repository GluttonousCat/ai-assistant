"""
Stock knowledge base (Stock KB)
Provides:
- Alias dictionary loading (PG stock_basic + stock_alias -> in-memory dict)
- Longest-match entity extraction (stock/metric/time)
- Dictionary lookup interfaces

Design:
- Dictionaries are loaded from PG into memory once (5000+ entries, negligible memory)
- Extraction uses "longest match" instead of regex: when multiple synonymous
  aliases hit, take the longest and most specific
- Pure rules, no LLM dependency, microseconds of CPU
"""
from __future__ import annotations

import re
import time
from typing import Dict, List, Optional, Tuple

from storage.pg import PgClient
from tools.finance.metrics import RULE_METRICS

# String matching constants
MAX_NAME_LEN = 12  # Max stock alias length (guards against false matches)


def _strip_roman_suffix(name: str) -> str:
    """Strip the trailing Roman numeral from an industry name (e.g. 'Baijiu II'
    variants -> 'Baijiu')"""
    for suf in ("Ⅲ", "Ⅱ", "ⅰ", "ⅱ", "III", "II", "ⅲ"):
        name = name.replace(suf, "")
    return name.strip()

# Time expression parsing (structuring only; the actual SQL is assembled by
# the rules engine)
# Returns: (kind, value)  kind: year/quarter/half/recent_years/previous_year/this_year/recent
def parse_time_phrase(text: str) -> Optional[Tuple[str, object]]:
    """Parse time phrases: bare year, annual report, quarterly report
    (2023Q1-style or Chinese-numeral style), half-year report, last N years,
    last year. Quarterly patterns are matched before plain years (avoids a
    "2023 Q1 report" being truncated into the 2023 annual report)"""
    text = text.strip()
    m = re.search(
        r"(?<!\d)(?P<year>(?:19|20)\d{2})\s*年?\s*"
        r"(?:[Qq]\s*(?P<number>[1-4])(?!\d)|(?:[Qq]\s*)?(?P<report>[一二三四1-4])\s*季)",
        text,
    )
    if m:
        token = m.group("number") or m.group("report")
        q = int(token) if token.isdigit() else "一二三四".index(token) + 1
        year = int(m.group("year"))
        if q == 4:
            return ("year", year)  # Q4 report = annual report
        return ("quarter", (year, q))
    # Interim/half-year report: 2023H1 and Chinese interim-report forms
    # (exact variants in the regex below)
    m = re.search(r"(19|20)\d{2}\s*年?\s*(?:半年报|中报|H1|h1)", text)
    if m:
        return ("half", int(m.group(0)[:4]))
    # Annual report / bare year
    m = re.search(r"(19|20)\d{2}\s*年", text)
    if m:
        return ("year", int(m.group(0).strip()[:4]))
    m = re.search(r"最近(\d{1,2})年|近(\d{1,2})年|近(\d{1,2})年", text)
    if m:
        n = int(next(g for g in m.groups() if g))
        return ("recent_years", n)
    if "去年" in text:
        return ("previous_year", None)
    if "今年" in text:
        return ("this_year", None)
    if "最近" in text or "最新" in text or "最近一期" in text:
        return ("recent", None)
    return None


class StockKB:
    """Stock knowledge base (singleton)"""

    _instance: Optional["StockKB"] = None

    def __init__(self):
        # alias (lowercase) -> ts_code
        self._stock_alias: Dict[str, str] = {}
        # ts_code -> canonical name (for stock_name in SQL)
        self._code_to_name: Dict[str, str] = {}
        # industry name (lowercase) -> (index_code, level)
        self._industry_dict: Dict[str, Tuple[str, str]] = {}
        self._loaded = False
        self._retry_at = 0.0

    def load(self, force: bool = False) -> None:
        """Load stock basics + aliases from PG.

        Each source is read on its own, so a missing table costs only that source.
        A failed load is not marked done: the next call retries, at most every 30s,
        instead of serving an empty dictionary for the rest of the process."""
        if not force and (self._loaded or time.monotonic() < self._retry_at):
            return
        if force:
            self._stock_alias, self._code_to_name, self._industry_dict = {}, {}, {}
        self._retry_at = time.monotonic() + 30
        from core.logger import get_logger
        from storage.schema.aliases import ensure_stock_alias
        from storage.schema.financial import ensure_fin_schema
        from storage.schema.industry import ensure_industry_schema
        from storage.schema.stock import ensure_stock_schema
        from storage.schema.views import ensure_views

        failures = []
        # The tables and views are checked once per process on the DDL connection.
        # After a failed connection the reads below cannot work either, so they are skipped.
        try:
            ensure_stock_schema()
            ensure_fin_schema()
            ensure_industry_schema()
            ensure_stock_alias()
            ensure_views()
        except Exception as e:
            failures.append("schema")
            get_logger(__name__).warning(f"StockKB 检查表结构失败: {e}")
            return
        sources = (
            ("stock_basic", self._load_stock_basic),
            ("stock_alias", self._load_aliases),
            ("index_classify", self._load_industries),
        )
        for name, load in sources:
            try:
                load()
            except Exception as e:
                failures.append(name)
                get_logger(__name__).warning(f"StockKB 加载 {name} 失败: {e}")
        self._loaded = not failures

    def _load_stock_basic(self) -> None:
        with PgClient(read_only=True) as pg:
            # Base table: canonical name -> code (all listed stocks)
            rows = pg.fetch_all("SELECT ts_code, name FROM stock.stock_basic")
        self._code_to_name = {r["ts_code"]: r["name"] for r in rows}
        for r in rows:
            self._stock_alias[r["name"].lower()] = r["ts_code"]
            # Bare 6-digit symbol counts too
            self._stock_alias[r["ts_code"].split(".")[0]] = r["ts_code"]

    def _load_aliases(self) -> None:
        with PgClient(read_only=True) as pg:
            rows = pg.fetch_all("SELECT alias, ts_code FROM stock.stock_alias")
        for r in rows:
            self._stock_alias[r["alias"].lower()] = r["ts_code"]

    def _load_industries(self) -> None:
        # Industry classification (L1/L2)
        with PgClient(read_only=True) as pg:
            rows = pg.fetch_all(
                "SELECT index_code, industry_name, level FROM stock.index_classify "
                "WHERE level IN ('L1','L2')"
            )
        for r in rows:
            self._industry_dict[r["industry_name"].lower()] = (r["index_code"], r["level"])

    # ---------- Stock matching ----------
    def match_stock(self, text: str) -> Optional[Tuple[str, str]]:
        """
        Find the longest-matching stock alias in the text
        Returns (ts_code, matched text) or None
        """
        self.load()
        text_l = text.lower()
        best = None  # (length, ts_code, matched)

        # First scan every alias name in the dict for substring matches
        for alias, code in self._stock_alias.items():
            if len(alias) > MAX_NAME_LEN:
                continue
            if alias in text_l:
                if best is None or len(alias) > best[0]:
                    best = (len(alias), code, alias)
        if best:
            return best[1], best[2]
        return None

    def match_stock_exact(self, name: str) -> Optional[str]:
        """Exact match (direct dictionary hit)"""
        self.load()
        return self._stock_alias.get(name.strip().lower())

    def count_stocks_in_text(self, text: str) -> int:
        """Number of distinct stocks appearing in the text (dedup by ts_code
        + mutually exclusive spans). Longer aliases claim their span first:
        once "Ping An Bank" matches, its substring "Ping An" (a different
        stock) is no longer counted"""
        self.load()
        text_l = text.lower()
        codes = set()
        occupied = []  # occupied character spans
        for alias, code in sorted(
            self._stock_alias.items(), key=lambda x: -len(x[0])
        ):
            if len(alias) > MAX_NAME_LEN or not alias:
                continue
            idx = text_l.find(alias.lower())
            if idx < 0:
                continue
            span = (idx, idx + len(alias))
            if any(s < span[1] and span[0] < e for s, e in occupied):
                continue  # overlaps a longer alias (substring false hit)
            codes.add(code)
            occupied.append(span)
        return len(codes)

    def get_name(self, ts_code: str) -> Optional[str]:
        self.load()
        return self._code_to_name.get(ts_code)

    METRIC_ALIASES = RULE_METRICS

    def match_metric(self, text: str) -> Optional[Tuple[str, str]]:
        """
        Find the longest-matching metric alias in the text
        Returns (canonical field, table prefix) or None
        """
        text_l = text.lower()
        best = None
        for alias, (field, prefix) in self.METRIC_ALIASES.items():
            if alias.lower() in text_l:
                if best is None or len(alias) > best[0]:
                    best = (len(alias), field, prefix)
        if best:
            return best[1], best[2]
        return None

    def all_metric_aliases(self) -> List[str]:
        return list(self.METRIC_ALIASES.keys())

    # ---------- Industry matching ----------
    def match_industry(self, text: str) -> Optional[Tuple[str, str]]:
        """
        Find an industry name in the text (Shenwan L1/L2)
        Returns (index_code, industry_name) or None
        Only matches in industry-related context: text containing an industry
        name plus a context word (industry/sector/field)
        """
        self.load()
        # Industry context words: users say "baijiu industry" / "semiconductor sector"
        if not self._industry_dict:
            return None
        # Trigger-word check: an industry/sector/field/track-style word must be
        # present, to avoid misreading an industry into a bare stock mention
        # like "Moutai"
        ctx_words = ["行业", "板块", "领域", "赛道", "概念"]
        if not any(w in text for w in ctx_words):
            return None
        text_l = text.lower()
        best = None
        for name, (code, level) in self._industry_dict.items():
            # Strip the Roman-numeral suffix from industry names: "Baijiu II" variants -> "Baijiu"
            base = _strip_roman_suffix(name)
            if base and base.lower() in text_l:
                if best is None or len(base) > best[0]:
                    best = (len(base), code, name, level)
        if best:
            return best[1], best[2], best[3]  # (index_code, name, level)
        return None

    def all_industries(self) -> List[Tuple[str, str, str]]:
        """All industries (name, code, level)"""
        self.load()
        return [(n, c, lv) for n, (c, lv) in self._industry_dict.items()]


# Singleton
_kb: Optional[StockKB] = None


def get_stock_kb() -> StockKB:
    global _kb
    if _kb is None:
        _kb = StockKB()
    return _kb


if __name__ == "__main__":
    kb = get_stock_kb()
    kb.load()
    print(f"词典条目: {len(kb._stock_alias)} 别名")
    for t in ["生益2023年毛利率", "兆易的营收", "招行最近三年净利率", "茅台市值"]:
        print(f"  '{t}' -> stock={kb.match_stock(t)}, metric={kb.match_metric(t)}, time={parse_time_phrase(t)}")
