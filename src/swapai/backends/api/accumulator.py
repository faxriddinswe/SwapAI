"""Response accumulator for OpenAI-compatible chat replies (stream and non-stream).

Tool-call fragment convention is UNVERIFIED for all providers (see openai_compat.py).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from swapai.backends.api.chat import Completion, ToolCall
from swapai.backends.base import Usage

TRUNCATION_NOTICE = "[output truncated: max tokens reached]"


@dataclass(frozen=True)
class OpenAICompletion(Completion):
    """Completion plus the provider's assistant message (incl. ``extra_content``)."""

    raw_message: dict[str, Any] | None = None


def as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    return ""


class Acc:
    """Accumulates one response (stream or not) into a Completion."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.slots: list[dict[str, Any]] = []
        self.by_index: dict[int, int] = {}
        self.last: int | None = None
        self.finish: str | None = None
        self.usage: dict[str, Any] | None = None
        self.extra: Any = None

    def _new_slot(self) -> int:
        self.slots.append({"id": "", "name": "", "arguments": "", "extra": None})
        return len(self.slots) - 1

    def add_call(self, tc: dict[str, Any]) -> None:
        idx = as_int(tc.get("index"))
        tid = tc["id"] if isinstance(tc.get("id"), str) and tc["id"] else ""
        fn = tc.get("function")
        fn = fn if isinstance(fn, dict) else {}
        name = fn["name"] if isinstance(fn.get("name"), str) else ""
        args = fn["arguments"] if isinstance(fn.get("arguments"), str) else ""
        if idx is not None:
            pos = self.by_index.get(idx)
            if pos is None or (tid and self.slots[pos]["id"] and self.slots[pos]["id"] != tid):
                pos = self.by_index[idx] = self._new_slot()
        elif tid:
            known = [i for i, c in enumerate(self.slots) if c["id"] == tid]
            pos = known[0] if known else self._new_slot()
        elif self.last is not None:
            pos = self.last
        elif name or args:
            pos = self._new_slot()
        else:
            return  # nothing to attach to and nothing to say: no phantom call
        self.last = pos
        slot = self.slots[pos]
        if tid:
            slot["id"] = tid
        if name:
            slot["name"] = name
        slot["arguments"] += args
        if tc.get("extra_content") is not None:
            slot["extra"] = tc["extra_content"]

    def add_message(self, msg: dict[str, Any]) -> str:
        piece = content_text(msg.get("content"))
        self.text.append(piece)
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if isinstance(tc, dict):
                    self.add_call(tc)
        if msg.get("extra_content") is not None:
            self.extra = msg["extra_content"]
        return piece

    def add_choice(self, obj: dict[str, Any], key: str) -> str:
        piece = ""
        choices = obj.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choice = choices[0]
            part = choice.get(key)
            if isinstance(part, dict):
                piece = self.add_message(part)
            if isinstance(choice.get("finish_reason"), str):
                self.finish = choice["finish_reason"]
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]  # cumulative: the last one wins
        return piece

    def build(self, messages: list[dict[str, Any]]) -> OpenAICompletion:
        text = "".join(self.text)
        if self.finish == "length":
            text = f"{text}\n{TRUNCATION_NOTICE}" if text else TRUNCATION_NOTICE
        kept = [c for c in self.slots if c["id"] or c["name"]]  # drop phantom fragments
        used = {c["id"] for c in kept if c["id"]}
        n = 0
        for c in kept:
            if not c["id"]:
                n += 1
                while f"call_{n}" in used:
                    n += 1
                c["id"] = f"call_{n}"
                used.add(c["id"])
        calls = tuple(ToolCall(c["id"], c["name"], c["arguments"] or "{}") for c in kept)
        raw: dict[str, Any] = {"role": "assistant", "content": text or None}
        if kept:
            raw["tool_calls"] = []
            for c in kept:
                item: dict[str, Any] = {
                    "id": c["id"],
                    "type": "function",
                    "function": {"name": c["name"], "arguments": c["arguments"] or "{}"},
                }
                if c["extra"] is not None:
                    item["extra_content"] = c["extra"]
                raw["tool_calls"].append(item)
        if self.extra is not None:
            raw["extra_content"] = self.extra
        return OpenAICompletion(
            text=text,
            tool_calls=calls,
            usage=self._usage(text, messages),
            finish_reason=self.finish,
            raw_message=raw,
        )

    def _usage(self, text: str, messages: list[dict[str, Any]]) -> Usage:
        u = self.usage or {}
        pt, ct = as_int(u.get("prompt_tokens")), as_int(u.get("completion_tokens"))
        if pt is not None and ct is not None:
            return Usage(requests=1, input_tokens=pt, output_tokens=ct, estimated=False)
        prompt_chars = len(json.dumps(messages, default=str))
        return Usage(
            requests=1,
            input_tokens=pt if pt is not None else prompt_chars // 4,
            output_tokens=ct if ct is not None else len(text) // 4,
            estimated=True,
        )
