"""Chat-client contract between the HTTP adapter and the agent loop.

Messages use the OpenAI chat wire shape (``role``/``content``/``tool_calls``/
``tool_call_id``) as plain dicts, because every supported API backend speaks it.
The HTTP adapter implements ``ChatClient``; the agent loop consumes it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from swapai.backends.base import CancelToken, Usage


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON text from the model (untrusted; the loop parses it)


@dataclass(frozen=True)
class Completion:
    text: str
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None


class ChatClient(Protocol):
    """One model call. Raises the typed errors from ``swapai.core.errors``.

    ``tools`` is a list of OpenAI-style function schemas (may be empty).
    ``on_chunk`` receives streamed assistant text as it arrives.
    """

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cancel: CancelToken,
        on_chunk: Callable[[str], None] | None = None,
    ) -> Completion: ...
