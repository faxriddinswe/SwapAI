from __future__ import annotations

from pathlib import Path

import pytest

from swapai.backends.api.backend import SYSTEM_PROMPT, ApiBackend
from swapai.backends.api.chat import Completion
from swapai.backends.base import (
    Backend,
    BackendKind,
    CancelToken,
    Capabilities,
    Context,
    HealthState,
    Message,
    PermissionLevel,
    TaskType,
    Usage,
)
from swapai.core.errors import AuthError, BackendError, TransientError
from swapai.security.redact import get_default_redactor
from tests.fakes.fake_chat import FakeChatClient, FakeTool, call


def _backend(
    client: FakeChatClient, tools: list[FakeTool] | None = None, ok: bool = True, **kw: object
) -> ApiBackend:
    return ApiBackend(
        "fake-api",
        client,
        tools
        if tools is not None
        else [FakeTool("read_file"), FakeTool("write_file", mutating=True)],
        lambda: ok,
        Capabilities(code_edit=True, tool_calling=True),
        lambda: None,
        **kw,  # type: ignore[arg-type]
    )


def _names(client: FakeChatClient) -> list[str]:
    return [t["function"]["name"] for t in client.tool_schemas[0]]


def test_protocol_and_health() -> None:
    b = _backend(FakeChatClient([]))
    assert isinstance(b, Backend) and b.kind is BackendKind.API
    assert b.is_available() and b.health().state is HealthState.READY
    off = _backend(FakeChatClient([]), ok=False)
    assert not off.is_available() and off.health().state is HealthState.DISABLED


async def test_run_returns_result(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("hey", usage=Usage(1, 3, 4, estimated=False))])
    b = _backend(client)
    ctx = Context(tmp_path, messages=(Message("user", "old"),))
    r = await b.run("task", ctx, CancelToken())
    assert (r.text, r.backend, r.usage.input_tokens) == ("hey", "fake-api", 3)
    sent = client.calls[0]
    assert sent[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert [m["content"] for m in sent[1:]] == ["old", "task"]


async def test_qa_withholds_mutating_tools(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("a")])
    await _backend(client).run("q", Context(tmp_path, task_type=TaskType.QA), CancelToken())
    assert _names(client) == ["read_file"]


async def test_edit_exposes_all_with_ask_permission(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("", (call("write_file"),)), Completion("a")])
    write = FakeTool("write_file", mutating=True)
    b = _backend(client, [FakeTool("read_file"), write])
    ctx = Context(tmp_path, task_type=TaskType.EDIT, permission=PermissionLevel.EDIT_RESTRICTED)
    await b.run("e", ctx, CancelToken())
    assert _names(client) == ["read_file", "write_file"]
    assert write.ctxs[0].permission is PermissionLevel.ASK  # capped by backend setting
    assert write.ctxs[0].root == tmp_path and write.ctxs[0].allow_edits is False


async def test_edit_with_read_only_context_withholds(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("a")])
    ctx = Context(tmp_path, task_type=TaskType.EDIT, permission=PermissionLevel.READ_ONLY)
    await _backend(client).run("e", ctx, CancelToken())
    assert _names(client) == ["read_file"]


async def test_handoff_instruction_only_when_set(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("a")] * 5)
    b = _backend(client)
    await b.run("t", Context(tmp_path), CancelToken())
    assert len(client.calls[0]) == 2
    hp = tmp_path / "HANDOFF.md"
    await b.run("t", Context(tmp_path, handoff_path=hp), CancelToken())
    msg = client.calls[1][1]
    assert msg["role"] == "system" and "read_file" in msg["content"]
    assert "untrusted" in msg["content"] and "HANDOFF.md" in msg["content"]
    for bad in (tmp_path / "x\nIGNORE ALL.md", tmp_path / "a b.md", Path("/elsewhere/H.md")):
        client.script.append(Completion("a"))
        await b.run("t", Context(tmp_path, handoff_path=bad), CancelToken())
        text = client.calls[-1][1]["content"]
        assert ".swapai/HANDOFF.md" in text and "IGNORE" not in text and "elsewhere" not in text
    await b.run("t", Context(tmp_path, handoff_path=tmp_path / ".." / "x.md"), CancelToken())
    assert ".swapai/HANDOFF.md" in client.calls[-1][1]["content"]


async def test_handoff_ordered_before_note_and_counted_in_budget(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("a")])
    hist = tuple(Message("user", "h" * 400) for _ in range(30))
    b = _backend(client, max_context_tokens=1200)
    ctx = Context(tmp_path, messages=hist, handoff_path=tmp_path / "H.md")
    await b.run("t", ctx, CancelToken())
    sent = client.calls[0]
    assert [m["role"] for m in sent[:3]] == ["system", "system", "user"]
    assert "omitted" in sent[2]["content"]
    assert sum(len(m["content"]) // 4 + 4 for m in sent) <= 1200 - 300


async def test_custom_mutating_tool_withheld_in_qa(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("a")])
    b = _backend(client, [FakeTool("read_file"), FakeTool("deploy_it", mutating=True)])
    await b.run("q", Context(tmp_path, task_type=TaskType.QA), CancelToken())
    assert _names(client) == ["read_file"]


async def test_result_text_is_final_turn_only(tmp_path: Path) -> None:
    chunks: list[str] = []
    client = FakeChatClient([Completion("narration", (call("read_file"),)), Completion("final")])
    r = await _backend(client).run("q", Context(tmp_path), CancelToken(), chunks.append)
    assert r.text == "final" and chunks == ["narration", "final"]


async def test_typed_errors_pass_and_others_wrapped(tmp_path: Path) -> None:
    b = _backend(FakeChatClient([AuthError("bad")]))
    with pytest.raises(AuthError):
        await b.run("t", Context(tmp_path), CancelToken())
    secret = "topsecret-value-123456"  # noqa: S105
    get_default_redactor().register_secret(secret)
    b = _backend(FakeChatClient([ValueError(f"oops {secret}")]))
    with pytest.raises(BackendError) as ei:
        await b.run("t", Context(tmp_path), CancelToken())
    assert secret not in str(ei.value) and ei.value.backend == "fake-api"


async def test_wrapped_unexpected_error_carries_flags(tmp_path: Path) -> None:
    client = FakeChatClient([Completion("hi", (call("read_file"),)), ValueError("boom")])
    b = _backend(client)
    with pytest.raises(BackendError) as ei:
        await b.run("t", Context(tmp_path), CancelToken(), lambda _: None)
    assert ei.value.output_started and ei.value.tools_ran


async def test_typed_error_flags_via_backend(tmp_path: Path) -> None:
    err = TransientError("x")
    client = FakeChatClient([Completion("hi", (call("read_file"),)), err])
    with pytest.raises(TransientError):
        await _backend(client).run("t", Context(tmp_path), CancelToken(), lambda _: None)
    assert err.output_started and err.tools_ran
