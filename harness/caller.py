"""Who is talking to the Agent; tools use it to scope what a caller may read."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Optional


@dataclass(frozen=True)
class Caller:
    """`scope` prefixes the trajectory files this caller may replay (None: a local
    CLI or MCP client, which is trusted with everything); `role` is the account role."""

    scope: Optional[str]
    role: str = "admin"


_current: ContextVar[Optional[Caller]] = ContextVar("agent_caller", default=None)


def current_caller() -> Optional[Caller]:
    return _current.get()


@contextmanager
def as_caller(caller: Caller) -> Iterator[None]:
    """Mark one conversation. Set it in the task that consumes the Agent stream:
    asyncio.to_thread copies the context into the threads running the tools."""
    token = _current.set(caller)
    try:
        yield
    finally:
        _current.reset(token)
