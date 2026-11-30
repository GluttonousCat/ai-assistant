"""Schema is created on the dedicated DDL connection, and only where something is missing."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from storage.schema import connection, financial, industry, stock


class Cursor:
    """Answers the existence probes in order and records every statement."""

    def __init__(self, answers):
        self.answers, self.statements = iter(answers), []

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))

    def fetchone(self):
        return next(self.answers)


@pytest.fixture
def ddl(monkeypatch):
    state = {"cursor": None, "opened": []}

    @contextmanager
    def ddl_cursor():
        state["opened"].append(True)
        yield state["cursor"]

    monkeypatch.setattr(stock, "ddl_cursor", ddl_cursor)
    monkeypatch.setattr(financial, "ddl_cursor", ddl_cursor)
    monkeypatch.setattr(connection, "ddl_cursor", ddl_cursor)
    monkeypatch.setattr(stock, "_ensured", False)
    monkeypatch.setattr(financial, "_ensured", False)
    monkeypatch.setattr(industry, "_ensured", set())

    def use(*answers):
        state["cursor"] = Cursor(list(answers))
        return state["cursor"]

    use.opened = state["opened"]
    return use


def normalized(statements):
    return [" ".join(statement.split()) for statement in statements]


def test_stock_schema_runs_no_ddl_when_everything_is_present(ddl):
    cursor = ddl((object(),) * 7, (2,))
    stock.ensure_stock_schema()
    stock.ensure_stock_schema()
    assert len(cursor.statements) == 3          # lock timeout and the two probes
    assert cursor.statements[0] == "SET lock_timeout='5s'"
    assert ddl.opened == [True]                 # checked once per process


def test_missing_stock_tables_and_columns_are_added_on_the_ddl_connection(ddl):
    cursor = ddl((None,) * 7, (0,))
    stock.ensure_stock_schema()
    assert cursor.statements[3:-1] == normalized(stock.ALL_DDL)     # after the two probes
    assert cursor.statements[-1].startswith(
        "ALTER TABLE stock.stock_basic ADD COLUMN IF NOT EXISTS industry_l1"
    )


def test_financial_schema_runs_no_ddl_when_everything_is_present(ddl):
    cursor = ddl((object(),) * 5)
    financial.ensure_fin_schema()
    financial.ensure_fin_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_financial_tables_are_created_on_the_ddl_connection(ddl):
    cursor = ddl((None,) * 5)
    financial.ensure_fin_schema()
    assert cursor.statements[0] == "SET lock_timeout='5s'"
    assert cursor.statements[2:] == normalized(financial.FIN_ALL_DDL)


def test_industry_tables_are_checked_once_per_process(ddl):
    cursor = ddl((object(), object()))
    industry.ensure_industry_schema()
    industry.ensure_industry_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_industry_tables_are_created_on_the_ddl_connection(ddl):
    cursor = ddl((None, None))
    industry.ensure_industry_schema()
    assert cursor.statements[2:] == normalized(
        [industry.DDL_INDEX_CLASSIFY, industry.DDL_STOCK_INDUSTRY]
    )


def test_chain_extract_is_checked_once_per_process(ddl):
    cursor = ddl((object(),))
    industry.ensure_chain_extract_schema()
    industry.ensure_chain_extract_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_chain_extract_is_created_on_the_ddl_connection(ddl):
    cursor = ddl((None,))
    industry.ensure_chain_extract_schema()
    assert cursor.statements[2:] == normalized([industry.DDL_CHAIN_EXTRACT])


def test_legacy_initialisers_leave_the_business_connection_alone(ddl):
    cursor = ddl((object(),) * 7, (2,), (object(),) * 5)
    business = Mock()
    stock.init_schema(business)
    financial.init_fin_schema(business)
    assert business.mock_calls == [] and len(cursor.statements) == 3 + 2
