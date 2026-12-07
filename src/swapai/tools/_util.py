"""Shared helpers for tool implementations: argument validation and result shaping."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
from typing import Any

from swapai.security.redact import get_default_redactor
from swapai.tools.base import ToolResult

MAX_OUTPUT_CHARS = 262_144


class ArgError(ValueError):
    """A tool argument is missing or has the wrong type/size."""


def err(message: str) -> ToolResult:
    return ToolResult(get_default_redactor().redact(message)[:2000], is_error=True)


def finish(text: str, cap: int = MAX_OUTPUT_CHARS) -> ToolResult:
    """Redact then size-limit a tool result."""
    out = get_default_redactor().redact(text)
    if len(out) > cap:
        out = out[:cap] + f"\n[output truncated at {cap} characters]"
    return ToolResult(out)


def get_str(args: dict[str, Any], key: str, *, max_len: int, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None:
        if required:
            raise ArgError(f"missing argument: {key}")
        return None
    if not isinstance(value, str):
        raise ArgError(f"{key} must be a string")
    if len(value) > max_len:
        raise ArgError(f"{key} too long")
    return value


def get_int(args: dict[str, Any], key: str, *, lo: int, hi: int) -> int | None:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ArgError(f"{key} must be an integer")
    if not lo <= value <= hi:
        raise ArgError(f"{key} out of range")
    return value


def get_bool(args: dict[str, Any], key: str, *, default: bool = False) -> bool:
    value = args.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ArgError(f"{key} must be a boolean")
    return value


async def kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill a child and its process tree (POSIX: process group; Windows taskkill UNVERIFIED)."""
    if sys.platform == "win32":
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/T", "/F", "/PID", str(proc.pid),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await killer.wait()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


def close_process(proc: asyncio.subprocess.Process) -> None:
    """Close the asyncio transport of a finished child (avoids ResourceWarning on GC)."""
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        transport.close()
