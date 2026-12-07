"""Tool contract for API backends (FR-15).

Every tool is confined to the project root and runs under the permission enum.
Tool arguments and results come from, and go to, an untrusted model: tools must
validate everything and must never be able to change config or approve themselves.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from swapai.backends.base import PermissionLevel


@dataclass(frozen=True)
class ToolSpec:
    """Provider-agnostic tool description; ``parameters`` is a JSON Schema object."""

    name: str
    description: str
    parameters: dict[str, Any]
    # Fail closed: tools are mutating unless they explicitly opt out with ``mutating=False``.
    # Read-only modes withhold every mutating tool (allow-list, not a name deny-list).
    mutating: bool = True


@dataclass(frozen=True)
class ToolResult:
    """What a tool returns to the model. ``text`` is already size-limited and redacted."""

    text: str
    is_error: bool = False


@dataclass(frozen=True)
class ApprovalRequest:
    """Shown to the user. Only the USER can approve; the model never can."""

    tool: str
    summary: str  # one line, e.g. "write src/app.py (120 lines)"
    detail: str = ""  # diff or command line, shown before approval


# Returns True if the user approves. Implemented by the UI layer (Phase 6).
Approver = Callable[[ApprovalRequest], Awaitable[bool]]


@dataclass
class ToolContext:
    """Per-task state shared by tools. ``allow_edits`` is a per-session user toggle."""

    root: Path
    permission: PermissionLevel = PermissionLevel.ASK
    approver: Approver | None = None
    allow_edits: bool = False


class Tool(Protocol):
    spec: ToolSpec

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...
