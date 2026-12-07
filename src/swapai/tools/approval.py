"""Approval helpers. Only ``ctx.approver`` (the user's UI) can approve; the model cannot.

All text shown to the user goes through :func:`sanitize` (control characters, ANSI/OSC
escapes and bidi/zero-width characters are rendered as visible ``\\x..``/``\\u....`` text).

Redaction in approval text masks only exact registered secret values: pattern/span redaction
(e.g. PEM blocks) could hide executed content, so it is never applied to what the user approves.

Truncation policy: an approval prompt must never hide what will execute or be written. If the
argv line or the diff exceeds its display cap, the request is marked ``TRUNCATED`` (summary
prefix, head+tail, sizes and sha256 of the full text) and the TOOLS REFUSE the call whenever
a prompt would be shown (``is_truncated``). write_file under EDIT_RESTRICTED shows no prompt
(except for execution-bearing files, which always prompt), so large writes stay possible there.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import shlex
import unicodedata
from collections.abc import Sequence

from swapai.security.redact import REPLACEMENT, get_default_redactor
from swapai.tools.base import ApprovalRequest, ToolContext

MAX_DIFF_CHARS = 6000
MAX_DETAIL_CHARS = 8000
MAX_ARGV_CHARS = 2000
MAX_SUMMARY_CHARS = 120
MAX_MARKS = 3  # longest run of combining marks shown before the rest is escaped
_NAMED = {0x1B: "\\x1b", 0x0D: "\\r", 0x0A: "\\n", 0x09: "\\t", 0x5C: "\\\\"}
# Invisible/confusable characters outside the escaped categories (combining grapheme joiner,
# variation selectors, Hangul fillers).
_EXTRA = frozenset({0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0})
_EXTRA_RANGES = ((0xFE00, 0xFE0F), (0xE0100, 0xE01EF))
_ESCAPE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def _escape(ch: str) -> str:
    o = ord(ch)
    if o in _NAMED:
        return _NAMED[o]
    if o < 0x100:
        return f"\\x{o:02x}"
    return f"\\u{o:04x}" if o < 0x10000 else f"\\U{o:08x}"


def sanitize(text: str, *, keep_newlines: bool = False) -> str:
    """Make ``text`` safe to print in a terminal prompt; nothing is silently dropped.

    Escapes control/format/surrogate/private/unassigned characters, line/paragraph separators,
    every space other than U+0020, runs of combining marks longer than ``MAX_MARKS`` and the
    backslash itself (so literal ``\\x1b`` text differs from a real ESC).
    """
    out: list[str] = []
    marks = 0
    for ch in text:
        cat = unicodedata.category(ch)
        marks = marks + 1 if cat == "Mn" else 0
        if ch == "\n" and keep_newlines:
            out.append(ch)
        elif (
            ch == "\\"
            or cat in _ESCAPE_CATEGORIES
            or (cat == "Zs" and ch != " ")
            or ord(ch) in _EXTRA
            or any(lo <= ord(ch) <= hi for lo, hi in _EXTRA_RANGES)
            or marks > MAX_MARKS
        ):
            out.append(_escape(ch))
        else:
            out.append(ch)
    return "".join(out)


def _redact_exact(text: str) -> tuple[str, int]:
    """Mask ONLY exact registered secret values (never span patterns, which can hide code).

    Returns the masked text and the number of characters it removed. Uses the redactor's
    private exact-match pattern: there is no public exact-only API.
    """
    pattern = getattr(get_default_redactor(), "_exact", None)
    if pattern is None:
        return text, 0
    saved = 0

    def sub(m: re.Match[str]) -> str:
        nonlocal saved
        saved += len(m.group(0)) - len(REPLACEMENT)
        return REPLACEMENT

    return pattern.sub(sub, text), saved


def _clean(text: str, *, keep_newlines: bool) -> str:
    safe = sanitize(text, keep_newlines=keep_newlines)
    shown, saved = _redact_exact(safe)
    if len(shown) + saved < len(safe) or len(safe) < len(text):  # pragma: no cover - invariant
        raise ValueError("approval text lost content")
    return shown


def _clip(text: str, cap: int, *, keep_newlines: bool = True) -> tuple[str, bool]:
    """Sanitize + mask exact secrets + cap. Truncated text has head, tail, sizes and sha256."""
    full = _clean(text, keep_newlines=keep_newlines)
    if len(full) <= cap:
        return full, False
    digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
    half = cap // 2
    note = f"showing {2 * half} of {len(full)} chars; sha256 of full text {digest}"
    mid = f"\n[TRUNCATED: {note}]\n"
    return full[:half] + mid + full[-half:], True


def _one_line(text: str, *, truncated: bool = False) -> str:
    text = _clean(text, keep_newlines=False)
    text = text if len(text) <= MAX_SUMMARY_CHARS else text[: MAX_SUMMARY_CHARS - 3] + "..."
    return f"TRUNCATED {text}" if truncated else text


def is_truncated(request: ApprovalRequest) -> bool:
    return request.summary.startswith("TRUNCATED ")


def describe_write(
    rel: str, old: str | None, new: str, *, executes: bool = False
) -> ApprovalRequest:
    """Approval request for writing ``new`` to ``rel`` (``old`` is None for a new file)."""
    lines = len(new.splitlines())
    verb = "create" if old is None else "overwrite"
    diff = "".join(
        difflib.unified_diff(
            (old or "").splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{rel}" if old is not None else "/dev/null",
            tofile=f"b/{rel}",
            n=2,
        )
    )
    detail, cut = _clip(diff, MAX_DIFF_CHARS)
    note = "[executes on next command/commit] " if executes else ""
    summary = _one_line(f"{note}{verb} {rel} ({lines} lines)", truncated=cut)
    if executes:
        detail = "WARNING: this file executes on the next command/commit.\n" + detail
    return ApprovalRequest("write_file", summary, detail)


def describe_command(argv: Sequence[str], cwd: str, timeout: float) -> ApprovalRequest:
    line = shlex.join(argv)  # raw; sanitized exactly once below
    cut = len(line) > MAX_ARGV_CHARS
    shown, _ = _clip(line, MAX_ARGV_CHARS, keep_newlines=False)
    detail = f"argv: {shown}\ncwd: {_clean(cwd, keep_newlines=False)}\ntimeout: {timeout:g}s"
    return ApprovalRequest(
        "run_command", _one_line(f"run {line}", truncated=cut), detail[:MAX_DETAIL_CHARS]
    )


def describe_read(rel: str, reason: str = "sensitive file") -> ApprovalRequest:
    return ApprovalRequest(
        "read_file", _one_line(f"read {reason} {rel}"), "Matches the credential/safety deny list."
    )


class AutoDenyApprover:
    """Always denies. Safe default for non-TTY use and tests."""

    async def __call__(self, request: ApprovalRequest) -> bool:
        return False


async def request_approval(ctx: ToolContext, request: ApprovalRequest) -> bool:
    """True only if the user's approver returns exactly True. No approver or errors deny."""
    if ctx.approver is None:
        return False
    try:
        return (await ctx.approver(request)) is True
    except Exception:
        return False
