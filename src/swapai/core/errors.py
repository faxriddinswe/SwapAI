"""Typed errors shared by backends and the router (FR-11).

Backends classify failures into these types. The router never parses raw output.
Messages must never contain secrets; callers pass already-redacted text.
"""

from __future__ import annotations


class SwapAIError(Exception):
    """Base class for all SwapAI errors."""


class BackendError(SwapAIError):
    """A backend failed in a way that is not a limit, auth or transient problem."""

    def __init__(self, message: str, *, backend: str | None = None) -> None:
        super().__init__(message)
        self.backend = backend


class BackendConfigError(BackendError):
    """The backend is misconfigured (e.g. unsupported model, untrusted folder).

    Never treated as a usage limit; retrying on the same backend will not help.
    """


class LimitError(BackendError):
    """The backend hit a usage limit. ``reset_at`` is epoch seconds (UTC) if known."""

    def __init__(
        self,
        message: str = "usage limit reached",
        *,
        reset_at: float | None = None,
        backend: str | None = None,
    ) -> None:
        super().__init__(message, backend=backend)
        self.reset_at = reset_at


class AuthError(BackendError):
    """Credentials are missing or rejected. ``fix_hint`` tells the user what to do."""

    def __init__(
        self,
        message: str = "authentication failed",
        *,
        fix_hint: str | None = None,
        backend: str | None = None,
    ) -> None:
        super().__init__(message, backend=backend)
        self.fix_hint = fix_hint


class TransientError(BackendError):
    """A temporary failure (network blip, 5xx). Worth a limited retry."""

    def __init__(
        self,
        message: str = "transient backend error",
        *,
        retry_after: float | None = None,
        backend: str | None = None,
    ) -> None:
        super().__init__(message, backend=backend)
        self.retry_after = retry_after


class Cancelled(SwapAIError):
    """The user cancelled the running task (Ctrl+C)."""


class NoBackendAvailable(SwapAIError):
    """No backend could run the task. ``earliest_reset`` is epoch seconds if known."""

    def __init__(self, message: str, *, earliest_reset: float | None = None) -> None:
        super().__init__(message)
        self.earliest_reset = earliest_reset
