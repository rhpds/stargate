"""Per-request MCP caller identity — audit attribution, not authentication.

The API key that authenticated an /mcp request is carried through the request
in a ContextVar so tool functions can attribute their work to the caller: the
durable MCPCall rows, the log line, and the ``reviewed_by`` signature on a
review.

It is a ContextVar and not a process global on purpose. ``os.environ`` is
shared by every request in the process, so a value written there belongs to
whichever request wrote it last: concurrent callers overwrote each other's
identity and the value survived the request. A ContextVar is copied per task,
so each request sees only its own key and nothing leaks to the next one.

The value is never an authentication decision. The /mcp middleware validates
``X-API-Key`` before setting it; a tool that needs a raw credential still gets
it from the header/dependency. This module exists so the audit trail names the
right key, and so scope guards (read-only vs write) evaluate the key that was
actually authenticated on this request rather than another request's.
"""

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator, Optional

_MCP_CALLER_KEY: ContextVar[Optional[str]] = ContextVar(
    "stargate_mcp_caller_key", default=None
)


def set_mcp_caller_key(api_key: Optional[str]) -> Token:
    """Bind the caller key to the current context. Returns the reset token."""
    return _MCP_CALLER_KEY.set(api_key or None)


def reset_mcp_caller_key(token: Token) -> None:
    """Restore the previous binding, so nothing survives the request."""
    _MCP_CALLER_KEY.reset(token)


def current_mcp_caller_key() -> str:
    """The key that authenticated this request, or "" outside one."""
    return _MCP_CALLER_KEY.get() or ""


@contextmanager
def mcp_caller(api_key: Optional[str]) -> Iterator[None]:
    """Scope a caller key to a block — for callers other than the middleware
    (tests, and any future non-HTTP entry point)."""
    token = set_mcp_caller_key(api_key)
    try:
        yield
    finally:
        reset_mcp_caller_key(token)
