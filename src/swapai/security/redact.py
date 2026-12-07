"""Central redaction filter (ADR-0005, security.md section 6).

Phase-3 baseline; Phase 8 hardens and extends the pattern set. Two layers:

1. Exact values registered with :meth:`Redactor.register_secret` (loaded API keys).
2. Linear-time regex patterns for auth headers, key-bearing query strings and a few
   provider key shapes.

All regexes avoid nested quantifiers and overlapping alternatives so matching stays
linear on large inputs. Redaction is idempotent: the replacement text never matches
any pattern in a way that changes it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from urllib.parse import quote

REPLACEMENT = "[REDACTED]"
MIN_SECRET_LENGTH = 8
MIN_UNQUOTED_VALUE = 8  # shorter unquoted NAME=value values (e.g. counts) are left alone

# Characters that may not appear in an unquoted token value.
_TOKEN = r"[^\s\"'<>&,;\\]+"  # noqa: S105  # nosec B105 - regex fragment, not a password

# Coarse prefilter for candidate NAMEs (substring, case-insensitive). The precise,
# delimiter-aware decision is made by ``is_sensitive_name``.
_PREFILTER_WORDS = r"key|token|secret|passw|pwd|auth(?!or)|credential|cookie|bearer"

# Generic NAME=value / NAME: value / "NAME": "value". The lookahead bounds work to 64 chars
# per word start (linear overall).
_GENERIC = re.compile(
    r"(?<![A-Za-z0-9_.-])"
    rf"(?=[A-Za-z0-9_.-]{{0,64}}?(?:{_PREFILTER_WORDS}))"
    r"(?P<name>[A-Za-z0-9_.-]{1,64})[\"']?[ \t]*[:=][ \t]*(?P<vs>)"
    r"(?:\"(?P<dq>[^\"\\\n]+)\"|'(?P<sq>[^'\\\n]+)'|(?P<uq>" + _TOKEN + r"))",
    re.IGNORECASE,
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[_\-. ]+")
_ALWAYS = frozenset(
    {"secret", "password", "passwd", "pwd", "auth", "authorization", "credential",
     "credentials", "cookie", "bearer", "apikey"}
)  # fmt: skip
_EXEMPT_LAST = frozenset({"hint", "count", "type", "name", "id", "path", "file"})
_TOKEN_NOT_LAST = frozenset({"limit", "max", "budget", "usage", "count"})
_KEY_PREFIXES = frozenset({"api", "secret", "private", "access"})
_CLEAR_SECRET = frozenset({"secret", "password", "passwd", "pwd", "apikey"})


def _words(name: str) -> list[str]:
    return [w for w in _SPLIT.split(_CAMEL.sub("_", name).lower()) if w]


def is_sensitive_name(name: str) -> bool:
    """Delimiter-aware test: does this field NAME denote a secret value?"""
    words = _words(name)
    if not words or words[-1] in _EXEMPT_LAST:
        return False
    if _ALWAYS.intersection(words):
        return True
    if "token" in words and words[-1] not in _TOKEN_NOT_LAST:
        return True
    if words == ["key"]:
        return True
    return any(w == "key" and i > 0 and words[i - 1] in _KEY_PREFIXES for i, w in enumerate(words))


def _is_clearly_secret(name: str) -> bool:
    words = _words(name)
    if _CLEAR_SECRET.intersection(words) or "token" in words:
        return True
    return any(w == "key" and i > 0 and words[i - 1] == "api" for i, w in enumerate(words))


_AUTH_SCHEMES = frozenset({"bearer", "basic", "token"})

# (pattern, replacement). Group 1 (when present) is a prefix that is kept.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private key blocks. An unterminated block masks to end of input (fail closed).
    (
        re.compile(
            r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----[\s\S]*?"
            r"(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z)"
        ),
        REPLACEMENT,
    ),
    # Cookie / Set-Cookie header lines: mask the whole rest of the line.
    (re.compile(r"(\b(?:set-)?cookie[ \t]*:[ \t]*)[^\r\n]+", re.IGNORECASE), rf"\1{REPLACEMENT}"),
    # Authorization: Bearer xxx / Basic xxx / "authorization": "xxx"
    (
        re.compile(
            rf"(\bauthorization[\"']?[ \t]*[:=][ \t]*[\"']?(?:(?:bearer|basic|token)[ \t]+)?)"
            rf"{_TOKEN}",
            re.IGNORECASE,
        ),
        rf"\1{REPLACEMENT}",
    ),
    # Bare "Bearer <token>" outside a header line.
    (
        re.compile(r"(\bbearer[ \t]+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
        rf"\1{REPLACEMENT}",
    ),
    # x-goog-api-key / x-api-key / api-key headers (or key: value pairs).
    (
        re.compile(
            rf"(\b(?:x-goog-api-key|x-api-key|api-key)[\"']?[ \t]*[:=][ \t]*[\"']?){_TOKEN}",
            re.IGNORECASE,
        ),
        rf"\1{REPLACEMENT}",
    ),
    # URL query / form parameters: ?key=..., &api_key=..., &access_token=...
    (
        re.compile(
            r"([?&](?:key|api_key|apikey|access_token)=)[^&\s\"'<>]+",
            re.IGNORECASE,
        ),
        rf"\1{REPLACEMENT}",
    ),
    # JWT: three base64url segments, header starting "eyJ" (base64 of '{"').
    (
        re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
        REPLACEMENT,
    ),
    # Provider key shapes, from widely documented public formats; Phase 8 must
    # re-verify against current provider docs.
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"), REPLACEMENT),  # sk-..., sk-ant-...
    (re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}"), REPLACEMENT),  # Google API key
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{36,}"), REPLACEMENT),  # GitHub token
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), REPLACEMENT),  # AWS key id
    # UNVERIFIED: Groq keys are believed to start with "gsk_"; length/charset not confirmed.
    (re.compile(r"(?<![A-Za-z0-9])gsk_[A-Za-z0-9]{20,}"), REPLACEMENT),
)
# Not implemented (UNVERIFIED shapes): OpenRouter.


def _generic_sub(text: str) -> str:
    out: list[str] = []
    pos = 0  # start of text not yet copied
    scan = 0
    while (m := _GENERIC.search(text, scan)) is not None:
        name = m.group("name")
        group = next(g for g in ("dq", "sq", "uq") if m.group(g) is not None)
        value = m.group(group)
        mask = is_sensitive_name(name)
        if mask and group == "uq":
            if value.lower() in _AUTH_SCHEMES:
                mask = False
            elif len(value) < MIN_UNQUOTED_VALUE:
                mask = len(value) >= 4 and _is_clearly_secret(name)
        if not mask:
            scan = m.end("vs")  # keep scanning inside the value (e.g. a:b:password=...)
            continue
        out.append(text[pos : m.start(group)])
        out.append(REPLACEMENT)
        pos = scan = m.end(group)
    out.append(text[pos:])
    return "".join(out)


def _secret_forms(value: str) -> set[str]:
    """The value plus its URL-quoted and JSON-escaped spellings."""
    forms = {value, quote(value), quote(value, safe=""), json.dumps(value)[1:-1]}
    return {f for f in forms if len(f) >= MIN_SECRET_LENGTH}


class Redactor:
    """Masks registered secret values and known secret patterns."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()
        self._exact: re.Pattern[str] | None = None

    def register_secret(self, value: str) -> None:
        """Register an exact secret value. Values shorter than 8 chars are ignored."""
        if len(value) < MIN_SECRET_LENGTH:
            return
        forms = _secret_forms(value)
        if forms <= self._secrets:
            return
        self._secrets |= forms
        ordered = sorted(self._secrets, key=len, reverse=True)
        self._exact = re.compile("|".join(re.escape(s) for s in ordered))

    def redact(self, text: str) -> str:
        """Return ``text`` with secrets masked. Fails closed: errors drop the content."""
        try:
            if self._exact is not None:
                text = self._exact.sub(REPLACEMENT, text)
            for pattern, repl in _PATTERNS:
                text = pattern.sub(repl, text)
            return _generic_sub(text)
        except Exception:  # pragma: no cover - defensive fail-closed path
            return REPLACEMENT

    def redact_obj(self, obj: object) -> object:
        """Recursively redact a JSON-able structure, returning a new object.

        Values of sensitive-looking dict keys are masked outright. Non-JSON types are
        coerced with ``str()`` (bytes are decoded) before redaction so nothing is
        stringified after masking.
        """
        if obj is None or isinstance(obj, bool | int | float):
            return obj
        if isinstance(obj, str):
            return self.redact(obj)
        if isinstance(obj, bytes | bytearray):
            return self.redact(bytes(obj).decode("utf-8", errors="replace"))
        if isinstance(obj, Mapping):
            out: dict[str, object] = {}
            for k, v in obj.items():
                name = str(k)
                if v is not None and is_sensitive_name(name):
                    value: object = REPLACEMENT
                else:
                    value = self.redact_obj(v)
                key = base = self.redact(name)
                n = 1
                while key in out:  # never drop a value on key collision
                    n += 1
                    key = f"{base}#{n}"
                out[key] = value
            return out
        if isinstance(obj, Sequence):
            return [self.redact_obj(v) for v in obj]
        return self.redact(str(obj))


_default = Redactor()


def get_default_redactor() -> Redactor:
    """Process-wide redactor shared by all sinks."""
    return _default
