"""The pool survives a failed connect, and only a lost connection counts as a disconnect."""
from unittest.mock import MagicMock

import psycopg2
import pytest
from psycopg2.errors import (
    AdminShutdown, ConnectionFailure, DeadlockDetected, DiskFull, LockNotAvailable,
    QueryCanceled, SerializationFailure, TooManyConnections,
)
from psycopg2.pool import PoolError

from storage import pg
from storage.pg import PgClient, PgPool


class FakePool:
    """getconn/closeall in the shape of psycopg2's ThreadedConnectionPool."""

    maxconn = 2

    def __init__(self, connect=object):
        self.idle, self.used, self.closed, self.connect = [object(), object()], {}, False, connect

    def getconn(self, key=None):
        if self.closed:
            raise PoolError("connection pool is closed")
        if self.idle:
            conn = self.idle.pop()
        elif len(self.used) < self.maxconn:
            conn = self.connect()
        else:
            raise PoolError("connection pool exhausted")
        self.used[id(conn)] = conn
        return conn

    def closeall(self):
        self.closed, self.idle, self.used = True, [], {}


@pytest.fixture
def client(monkeypatch):
    connection = MagicMock()
    connection.closed = False
    monkeypatch.setattr(PgPool, "_pool", MagicMock())
    monkeypatch.setattr(PgPool, "get_conn", lambda: connection)
    returned = MagicMock()
    monkeypatch.setattr(PgPool, "put_conn", returned)
    return PgClient(), connection, returned


def test_a_failed_connect_leaves_the_pool_and_its_borrowed_connections_alone(monkeypatch):
    def refuse():
        raise psycopg2.OperationalError("could not connect to server")

    pool = FakePool(connect=refuse)
    monkeypatch.setattr(PgPool, "_pool", pool)
    held = PgPool.get_conn()
    pool.idle.clear()

    with pytest.raises(psycopg2.OperationalError, match="could not connect"):
        PgPool.get_conn()
    assert not pool.closed and pool.used == {id(held): held}


def test_exhaustion_waits_for_a_return_without_closing_anything(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(PgPool, "_pool", pool)
    for _ in range(pool.maxconn):
        PgPool.get_conn()

    with pytest.raises(PoolError, match="持续耗尽"):
        PgPool.get_conn(pool_wait_retries=3, pool_wait_sec=0)
    assert not pool.closed and len(pool.used) == pool.maxconn


def test_a_pool_closed_meanwhile_is_reopened(monkeypatch):
    fresh = FakePool()
    monkeypatch.setattr(PgPool, "_pool", None)
    monkeypatch.setattr(
        PgPool, "init", classmethod(lambda cls, *args, **kwargs: setattr(cls, "_pool", fresh))
    )
    assert PgPool.get_conn() in fresh.used.values()


@pytest.mark.parametrize("error, expected", [
    (psycopg2.InterfaceError("connection already closed"), True),
    (psycopg2.OperationalError("server closed the connection unexpectedly"), True),
    (ConnectionFailure("no route to host"), True),
    (TooManyConnections("remaining slots are reserved"), True),
    (AdminShutdown("terminating connection due to administrator command"), True),
    (QueryCanceled("canceling statement due to statement timeout"), False),
    (LockNotAvailable("canceling statement due to lock timeout"), False),
    (SerializationFailure("could not serialize access"), False),
    (DeadlockDetected("deadlock detected"), False),
    (DiskFull("could not extend file"), False),
    (ValueError("A string literal cannot contain NUL"), False),
])
def test_only_a_lost_connection_is_a_disconnect(error, expected):
    assert pg.is_disconnect(error) is expected


def test_disconnects_are_retried_and_timeouts_are_not(monkeypatch):
    sleeps = []
    monkeypatch.setattr(pg.time, "sleep", sleeps.append)
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise psycopg2.InterfaceError("connection already closed")
        return "done"

    assert pg.retry_on_disconnect(flaky) == "done"
    assert sleeps == [1, 2]

    attempts.clear()

    def timed_out():
        attempts.append(1)
        raise QueryCanceled("canceling statement due to statement timeout")

    with pytest.raises(psycopg2.OperationalError):
        pg.retry_on_disconnect(timed_out)
    assert len(attempts) == 1 and sleeps == [1, 2]


def test_a_statement_timeout_rolls_back_and_returns_the_connection(client):
    pg_client, connection, returned = client
    with pytest.raises(QueryCanceled):
        with pg_client:
            raise QueryCanceled("canceling statement due to statement timeout")
    # One rollback for the health check in __enter__, one for the failed work unit.
    assert connection.rollback.call_count == 2
    returned.assert_called_once_with(connection)
