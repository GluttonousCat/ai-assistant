"""A failed dictionary source is retried later; it does not empty the others or stay empty forever."""
from unittest.mock import Mock

from tools.finance import stock_kb

ENSURES = (
    "stock.ensure_stock_schema", "financial.ensure_fin_schema", "industry.ensure_industry_schema",
    "aliases.ensure_stock_alias", "views.ensure_views",
)


def wired(monkeypatch):
    calls = []
    for name in ENSURES:
        monkeypatch.setattr(
            f"storage.schema.{name}",
            Mock(side_effect=lambda name=name: calls.append(f"ensure {name}")),
        )
    monkeypatch.setattr("core.logger.get_logger", lambda name: Mock())
    kb = stock_kb.StockKB()

    def basic():
        calls.append("basic")
        kb._code_to_name.update({"600519.SH": "贵州茅台"})

    monkeypatch.setattr(kb, "_load_stock_basic", basic)
    monkeypatch.setattr(kb, "_load_aliases", lambda: calls.append("alias_rows"))
    monkeypatch.setattr(kb, "_load_industries", lambda: calls.append("industries"))
    return kb, calls


def test_the_schema_is_checked_once_before_the_dictionaries_are_read(monkeypatch):
    kb, calls = wired(monkeypatch)
    kb.load()
    kb.load()
    assert calls == [f"ensure {name}" for name in ENSURES] + ["basic", "alias_rows", "industries"]
    assert kb._loaded is True and kb._code_to_name == {"600519.SH": "贵州茅台"}


def test_a_failed_source_is_retried_later_and_the_others_are_kept(monkeypatch):
    kb, calls = wired(monkeypatch)
    attempts = []

    def industries():
        attempts.append(1)
        calls.append("industries")
        if len(attempts) == 1:
            raise RuntimeError("relation stock.index_classify does not exist")

    monkeypatch.setattr(kb, "_load_industries", industries)
    kb.load()
    assert kb._loaded is False and kb._code_to_name == {"600519.SH": "贵州茅台"}

    kb.load()                                    # inside the 30s pause nothing is retried
    assert len(attempts) == 1

    kb._retry_at = 0
    kb.load()
    assert len(attempts) == 2 and kb._loaded is True


def test_an_unreachable_database_skips_the_reads_and_waits_before_retrying(monkeypatch):
    kb, calls = wired(monkeypatch)
    refused = Mock(side_effect=RuntimeError("connection refused"))
    monkeypatch.setattr("storage.schema.stock.ensure_stock_schema", refused)

    kb.load()
    assert kb._loaded is False and refused.call_count == 1 and calls == []

    kb.load()
    assert refused.call_count == 1              # the pause keeps the request path from waiting again

    kb._retry_at = 0
    kb.load()
    assert refused.call_count == 2
