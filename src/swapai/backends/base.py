"""The backend contract (FR-10). CLI and API backends implement the same protocol."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable


class BackendKind(StrEnum):
    CLI = "cli"
    API = "api"


class PermissionLevel(StrEnum):
    """The single permission enum (requirements section 2). No bypass levels exist."""

    READ_ONLY = "read-only"
    ASK = "ask"
    EDIT_RESTRICTED = "edit-restricted"


class TaskType(StrEnum):
    EDIT = "edit"
    QA = "qa"


class HealthState(StrEnum):
    READY = "ready"
    WORKING = "working"
    COOLDOWN = "cooldown"
    DISABLED = "disabled"


@dataclass(frozen=True)
class Health:
    state: HealthState
    detail: str = ""


@dataclass(frozen=True)
class Capabilities:
    code_edit: bool = False
    tool_calling: bool = False
    streaming: bool = True
    max_context_tokens: int | None = None


@dataclass(frozen=True)
class Message:
    """Provider-agnostic history entry (FR-30)."""

    role: str  # "user" | "assistant" | "system" | "tool"
    content: str
    meta: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Context:
    """Everything a backend may use besides the task text."""

    project_root: Path
    messages: tuple[Message, ...] = ()
    permission: PermissionLevel = PermissionLevel.ASK
    task_type: TaskType = TaskType.QA
    handoff_path: Path | None = None  # set when continuing after a switch (FR-32)


@dataclass(frozen=True)
class Usage:
    """Counters. Token counts are estimates unless the provider reported them."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = True


@dataclass(frozen=True)
class Result:
    text: str
    backend: str
    usage: Usage = field(default_factory=Usage)
    native_session_id: str | None = None


class CancelToken:
    """Cooperative cancellation shared between the UI and a running backend."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        await self._event.wait()


ChunkCallback = Callable[[str], None]


@runtime_checkable
class Backend(Protocol):
    """A provider backend.

    ``run`` must raise ``LimitError``, ``AuthError``, ``TransientError`` or
    ``BackendError`` (never raw exceptions) and ``Cancelled`` when the token fires.
    Streaming output is delivered through ``on_chunk``.
    """

    name: str
    kind: BackendKind
    capabilities: Capabilities

    def is_available(self) -> bool: ...

    def health(self) -> Health: ...

    async def run(
        self,
        task: str,
        context: Context,
        cancel: CancelToken,
        on_chunk: ChunkCallback | None = None,
    ) -> Result: ...
