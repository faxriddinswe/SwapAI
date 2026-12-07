"""Router events and small redaction/format helpers (split from router.py)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    LimitError,
    TransientError,
)
from swapai.security.redact import get_default_redactor

DETAIL_MAX = 160


class EventKind(StrEnum):
    START = "start"
    LIMIT = "limit"
    SWITCH = "switch"
    RETRY = "retry"
    AUTH = "auth"
    CONFIG = "config"
    FAILURE = "failure"
    EXHAUSTED = "exhausted"
    RESTART = "restart"
    TOOLS_RAN = "tools_ran"


@dataclass(frozen=True)
class RouterEvent:
    kind: EventKind
    backend: str
    detail: str


EventListener = Callable[[RouterEvent], None]


def short(text: str) -> str:
    """Redact, collapse whitespace and truncate. Safe for events and stored strings."""
    return " ".join(get_default_redactor().redact(text).split())[:DETAIL_MAX]


def redact(text: str) -> str:
    return get_default_redactor().redact(text)


def clean(exc: BackendError) -> BackendError:
    """Fresh copy of ``exc`` (same class family) with redacted, truncated text; no chaining."""
    msg = short(str(exc))
    out: BackendError
    if isinstance(exc, LimitError):
        out = LimitError(msg, reset_at=exc.reset_at, backend=exc.backend)
    elif isinstance(exc, AuthError):
        hint = short(exc.fix_hint) if exc.fix_hint else None
        out = AuthError(msg, fix_hint=hint, backend=exc.backend)
    elif isinstance(exc, TransientError):
        out = TransientError(msg, retry_after=exc.retry_after, backend=exc.backend)
    elif isinstance(exc, BackendConfigError):
        out = BackendConfigError(msg, backend=exc.backend)
    else:
        out = BackendError(msg, backend=exc.backend)
    out.output_started = exc.output_started
    out.tools_ran = exc.tools_ran
    return out


def hhmm(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(epoch).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return "later"
