"""In-memory per-backend usage counters for /usage. Never stores raw output or secrets."""

from __future__ import annotations

from dataclasses import dataclass

from swapai.backends.base import Usage
from swapai.security.redact import get_default_redactor

_MAX_ERROR = 200


@dataclass(frozen=True)
class UsageRow:
    backend: str
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False
    last_error: str | None = None


class UsageTracker:
    def __init__(self) -> None:
        self._rows: dict[str, UsageRow] = {}

    def _row(self, backend: str) -> UsageRow:
        return self._rows.get(backend, UsageRow(backend=backend))

    def record(self, backend: str, usage: Usage) -> None:
        old = self._row(backend)
        self._rows[backend] = UsageRow(
            backend=backend,
            requests=old.requests + max(usage.requests, 1),
            input_tokens=old.input_tokens + usage.input_tokens,
            output_tokens=old.output_tokens + usage.output_tokens,
            estimated=old.estimated or usage.estimated,
            last_error=old.last_error,
        )

    def record_error(self, backend: str, message: str) -> None:
        old = self._row(backend)
        short = " ".join(get_default_redactor().redact(message).split())[:_MAX_ERROR]
        self._rows[backend] = UsageRow(
            backend=backend,
            requests=old.requests,
            input_tokens=old.input_tokens,
            output_tokens=old.output_tokens,
            estimated=old.estimated,
            last_error=short,
        )

    def snapshot(self) -> tuple[UsageRow, ...]:
        return tuple(self._rows[k] for k in sorted(self._rows))
