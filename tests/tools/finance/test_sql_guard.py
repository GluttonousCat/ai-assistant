"""Reject writes hidden inside otherwise plausible read-only queries."""
import pytest

from tools.finance.sql_guard import validate_sql


@pytest.mark.parametrize("sql", [
    "SELECT 1; DELETE FROM fin.income",
    "WITH removed AS (DELETE FROM fin.income RETURNING *) SELECT * FROM removed",
    "SELECT * INTO fin.copied_income FROM fin.income",
    "SELECT * FROM fin.income FOR UPDATE",
    "WITH users AS (SELECT 1) SELECT * FROM auth.users",
    "SELECT * FROM other_db.fin.income",
])
def test_rejects_hidden_mutation_and_schema_bypass(sql):
    assert not validate_sql(sql).valid


@pytest.mark.parametrize("sql", [
    "SELECT * FROM fin.income LIMIT 10",
    "WITH latest AS (SELECT * FROM fin.income) SELECT * FROM latest",
    "SELECT 1 UNION ALL SELECT 2",
    "SELECT round(close, 2), to_char(trade_date, 'YYYY-MM-DD') FROM stock.daily LIMIT 5",
    "SELECT pg_sleep_amount FROM stock.daily LIMIT 1",   # a column merely named like a banned family
])
def test_read_only_queries_still_work(sql):
    assert validate_sql(sql).valid


@pytest.mark.parametrize("sql", [
    "SELECT pg_sleep_for('1 hour')",
    "SELECT pg_catalog.pg_read_file('/etc/passwd')",
    "SELECT set_config('statement_timeout', '0', false)",
    "SELECT pg_advisory_lock(1)",
    "SELECT pg_terminate_backend(1)",
    "SELECT lo_import('/etc/passwd')",
])
def test_rejects_calls_that_a_read_only_transaction_still_allows(sql):
    assert not validate_sql(sql).valid
