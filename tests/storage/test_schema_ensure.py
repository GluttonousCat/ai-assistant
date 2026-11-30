"""Schema is created on the dedicated DDL connection, and only where something is missing."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from storage.schema import connection, financial, industry, reports, stock


class Cursor:
    """Answers the two probe shapes and records every statement."""

    def __init__(self, present, columns=2):
        self.present, self.columns, self.statements, self.params = present, columns, [], None

    def execute(self, sql, params=None):
        self.statements.append(" ".join(sql.split()))
        self.params = params

    def fetchone(self):
        if self.params is None:                                   # the stock_basic column probe
            return (self.columns,)
        return (len(self.params[1]) if self.present else 0,)      # objects that already exist


@pytest.fixture
def ddl(monkeypatch):
    state = {"cursor": None, "opened": []}

    @contextmanager
    def ddl_cursor():
        state["opened"].append(True)
        yield state["cursor"]

    for module in (stock, financial, reports):
        monkeypatch.setattr(module, "ddl_cursor", ddl_cursor)
    monkeypatch.setattr(connection, "ddl_cursor", ddl_cursor)
    monkeypatch.setattr(stock, "_ensured", False)
    monkeypatch.setattr(financial, "_ensured", False)
    monkeypatch.setattr(reports, "_report_schema_ensured", False)
    monkeypatch.setattr(industry, "_ensured", set())

    def use(present, columns=2):
        state["cursor"] = Cursor(present, columns)
        return state["cursor"]

    use.opened = state["opened"]
    return use


def normalized(statements):
    return [" ".join(statement.split()) for statement in statements]


def test_presence_covers_every_table_index_and_view_the_ddl_creates():
    statements = [
        "CREATE TABLE IF NOT EXISTS fin.income (id int)",
        "CREATE INDEX IF NOT EXISTS idx_a ON fin.income (id)",
        "CREATE OR REPLACE VIEW fin.v AS SELECT 1",
    ]
    present, missing = Cursor(present=True), Cursor(present=False)
    assert connection.all_present(present, "fin", statements)
    assert present.params == ("fin", ["income", "idx_a", "v"])
    assert not connection.all_present(missing, "fin", statements)


def test_stock_schema_runs_no_ddl_when_everything_is_present(ddl):
    cursor = ddl(present=True)
    stock.ensure_stock_schema()
    stock.ensure_stock_schema()
    assert len(cursor.statements) == 3          # lock timeout and the two probes
    assert cursor.statements[0] == "SET lock_timeout='5s'"
    assert ddl.opened == [True]                 # checked once per process


def test_missing_stock_objects_are_created_on_the_ddl_connection(ddl):
    cursor = ddl(present=False)
    stock.ensure_stock_schema()
    assert cursor.statements[3:] == normalized(stock.ALL_DDL)


def test_a_database_predating_the_industry_columns_gets_only_the_alter(ddl):
    cursor = ddl(present=True, columns=1)
    stock.ensure_stock_schema()
    assert len(cursor.statements) == 4
    assert cursor.statements[-1].startswith(
        "ALTER TABLE stock.stock_basic ADD COLUMN IF NOT EXISTS industry_l1"
    )


def test_financial_schema_runs_no_ddl_when_everything_is_present(ddl):
    cursor = ddl(present=True)
    financial.ensure_fin_schema()
    financial.ensure_fin_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_financial_objects_are_created_on_the_ddl_connection(ddl):
    cursor = ddl(present=False)
    financial.ensure_fin_schema()
    assert cursor.statements[2:] == normalized(financial.FIN_ALL_DDL)


def test_report_schema_runs_no_ddl_when_everything_is_present(ddl):
    cursor = ddl(present=True)
    reports.ensure_report_schema()
    reports.ensure_report_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_report_objects_are_created_on_the_ddl_connection(ddl):
    cursor = ddl(present=False)
    reports.ensure_report_schema()
    assert cursor.statements[2:] == normalized(reports.REPORT_DDL)


def test_industry_tables_are_checked_once_per_process(ddl):
    cursor = ddl(present=True)
    industry.ensure_industry_schema()
    industry.ensure_industry_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_industry_tables_are_created_on_the_ddl_connection(ddl):
    cursor = ddl(present=False)
    industry.ensure_industry_schema()
    assert cursor.statements[2:] == normalized(
        [industry.DDL_INDEX_CLASSIFY, industry.DDL_STOCK_INDUSTRY]
    )


def test_chain_extract_is_checked_once_per_process(ddl):
    cursor = ddl(present=True)
    industry.ensure_chain_extract_schema()
    industry.ensure_chain_extract_schema()
    assert len(cursor.statements) == 2 and ddl.opened == [True]


def test_missing_chain_extract_is_created_on_the_ddl_connection(ddl):
    cursor = ddl(present=False)
    industry.ensure_chain_extract_schema()
    assert cursor.statements[2:] == normalized([industry.DDL_CHAIN_EXTRACT])


def test_legacy_initialisers_leave_the_business_connection_alone(ddl):
    cursor = ddl(present=True)
    business = Mock()
    stock.init_schema(business)
    financial.init_fin_schema(business)
    reports.init_report_schema(business)
    assert business.mock_calls == [] and len(cursor.statements) == 3 + 2 + 2
