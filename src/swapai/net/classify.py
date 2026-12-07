"""Map HTTP failures to typed errors (FR-11, ADR-0004).

Only the Gemini facts in docs/known-limitations.md 2.1 are VERIFIED (array-shaped
error bodies, 404 retired model, 400 INVALID_ARGUMENT for a bad key, Groq 401 shape).
Everything else, in particular every 429 shape, ``Retry-After`` usage and whether a
429 means per-minute rate or daily quota, is UNVERIFIED: all 429 become LimitError.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    LimitError,
    TransientError,
)
from swapai.security.redact import get_default_redactor

MAX_MESSAGE_CHARS = 300
MAX_PARSE_CHARS = 65536
MAX_RETRY_AFTER_S = 7 * 24 * 3600.0
TRANSIENT_STATUS = frozenset({408, 409, 425, 500, 502, 503, 504, 529})
_LIMIT_MARKERS = (
    "rate_limit_exceeded",
    "insufficient_quota",
    "resource_exhausted",
    "quota_exceeded",
)  # string codes/status seen in bodies; all UNVERIFIED except RESOURCE_EXHAUSTED naming
_AUTH_MARKERS = ("api key", "api_key", "apikey", "invalid_api_key", "unauthenticated")


def safe_text(text: str) -> str:
    """Redact then truncate text that came from the network."""
    cleaned = get_default_redactor().redact(text[:MAX_PARSE_CHARS])
    if len(cleaned) > MAX_MESSAGE_CHARS:
        cleaned = cleaned[: MAX_MESSAGE_CHARS - 3] + "..."
    return cleaned


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Seconds (relative) from ``Retry-After`` (delta-seconds or HTTP-date), or None."""
    if not value:
        return None
    value = value.strip()
    now = time.time() if now is None else now
    try:
        secs = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        secs = when.timestamp() - now
    if secs != secs or secs in (float("inf"), float("-inf")):
        return None
    return min(max(secs, 0.0), MAX_RETRY_AFTER_S)


def _extract(body_text: str) -> tuple[str, str]:
    """Return (message, status_label) from object or array shaped error bodies."""
    head = body_text[:MAX_PARSE_CHARS].strip()
    if not head:
        return "", ""
    try:
        data: Any = json.loads(head)
    except ValueError:
        return head, ""
    if isinstance(data, list):
        data = next((d for d in data if isinstance(d, dict)), None)
    if not isinstance(data, dict):
        return head, ""
    err = data.get("error", data)
    if isinstance(err, str):
        return err, ""
    if isinstance(err, dict):
        msg = err.get("message")
        label = " ".join(
            str(err[k]) for k in ("status", "code", "type") if err.get(k) not in (None, "")
        )
        return (msg if isinstance(msg, str) else head), label
    return head, ""


def classify_http_error(
    status: int,
    headers: Mapping[str, str],
    body_text: str,
    provider: str,
    *,
    key_env_var: str | None = None,
    clock: Callable[[], float] = time.time,
) -> BackendError:
    """Build the typed error for an HTTP error response. Never includes headers."""
    msg, label = _extract(body_text)
    detail = safe_text(f"{provider}: HTTP {status} {label} {msg}".replace("  ", " ").strip())
    lowered = {str(k).lower(): v for k, v in headers.items()}
    retry = parse_retry_after(lowered.get("retry-after"), now=clock())
    hint = f"set {key_env_var} (or store the key in the keychain)" if key_env_var else None
    low = f"{label} {msg}".lower()
    if status in (401, 403) or (status == 400 and any(m in low for m in _AUTH_MARKERS)):
        return AuthError(detail, fix_hint=hint, backend=provider)
    if status == 402:  # UNVERIFIED (OpenRouter credits): treated as a billing/auth problem
        billing = "add credits / check billing for this provider account"
        return AuthError(detail, fix_hint=billing, backend=provider)
    if status == 404:
        return BackendConfigError(f"{detail} (model or endpoint not found)", backend=provider)
    if status == 429 or any(m in low for m in _LIMIT_MARKERS):
        return LimitError(
            detail, reset_at=None if retry is None else clock() + retry, backend=provider
        )
    if status in TRANSIENT_STATUS:
        return TransientError(detail, retry_after=retry, backend=provider)
    return BackendError(detail, backend=provider)


def classify_transport_error(exc: Exception, provider: str) -> BackendError:
    """Timeouts and connection failures are transient. Only the class name is reported."""
    kind = type(exc).__name__
    if isinstance(exc, httpx.TransportError):
        return TransientError(f"{provider}: network error ({kind})", backend=provider)
    return BackendError(f"{provider}: unexpected error ({kind})", backend=provider)
