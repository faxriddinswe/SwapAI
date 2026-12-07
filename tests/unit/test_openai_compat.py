from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from swapai.backends.api.openai_compat import OpenAICompatClient, OpenAICompletion
from swapai.backends.base import CancelToken
from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    Cancelled,
    LimitError,
    TransientError,
)
from swapai.net.http import make_client
from swapai.security.redact import get_default_redactor

HOST = "api.example.com"
BASE = f"https://{HOST}/v1"
MSGS = [{"role": "user", "content": "hi"}]


def make(
    handler: Callable[[httpx.Request], httpx.Response],
    key: str | None = "test-key-0123456789",
    base: str = BASE,
) -> tuple[OpenAICompatClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def h(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    http = make_client(frozenset({HOST}), transport=httpx.MockTransport(h))
    c = OpenAICompatClient(base, "m1", lambda: key, "prov", http, key_env_var="PROV_KEY")
    return c, seen


def sse(*events: Any) -> httpx.Response:
    lines = []
    for e in events:
        lines.append(e if isinstance(e, str) else "data: " + json.dumps(e))
        lines.append("")
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content="\n".join(lines).encode()
    )


def chunk(content: str | None = None, **kw: Any) -> dict[str, Any]:
    delta: dict[str, Any] = {"role": "assistant"}
    if content is not None:
        delta["content"] = content
    delta.update(kw.pop("delta", {}))
    usage = kw.pop("usage", None)
    out: dict[str, Any] = {"choices": [{"delta": delta, "index": 0, **kw}]}
    if usage is not None:
        out["usage"] = usage
    return out


async def test_non_stream_text_and_request_shape() -> None:
    body = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": "pong",
                    "extra_content": {"google": {"thought_signature": "s"}},
                },
            }
        ],
        "usage": {"prompt_tokens": 6, "completion_tokens": 1, "total_tokens": 7},
        "unknown": {"x": 1},
    }
    c, seen = make(lambda r: httpx.Response(200, json=body))
    out = await c.complete(MSGS, [], CancelToken())
    assert isinstance(out, OpenAICompletion)
    assert out.text == "pong"
    assert out.finish_reason == "stop"
    assert (out.usage.requests, out.usage.input_tokens, out.usage.output_tokens) == (1, 6, 1)
    assert out.usage.estimated is False
    assert out.raw_message is not None
    assert out.raw_message["extra_content"] == {"google": {"thought_signature": "s"}}
    req = seen[0]
    assert str(req.url) == BASE + "/chat/completions"
    assert req.headers["authorization"] == "Bearer test-key-0123456789"
    sent = json.loads(req.content)
    assert sent == {"model": "m1", "messages": MSGS}


async def test_non_stream_tool_call_and_tools_sent() -> None:
    body = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path":"notes.txt"}'},
                            "extra_content": {"google": {"thought_signature": "t"}},
                        }
                    ],
                },
            }
        ]
    }
    c, seen = make(lambda r: httpx.Response(200, json=body))
    tools = [{"type": "function", "function": {"name": "read_file"}}]
    out = await c.complete(MSGS, tools, CancelToken())
    assert json.loads(seen[0].content)["tools"] == tools
    assert [(t.id, t.name, t.arguments) for t in out.tool_calls] == [
        ("call_1", "read_file", '{"path":"notes.txt"}')
    ]
    assert out.usage.estimated is True
    assert out.raw_message is not None
    assert out.raw_message["tool_calls"][0]["extra_content"] == {
        "google": {"thought_signature": "t"}
    }


async def test_content_list_parts() -> None:
    body = {"choices": [{"message": {"content": [{"text": "a"}, {"type": "x"}, {"text": "b"}]}}]}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    assert (await c.complete(MSGS, [], CancelToken())).text == "ab"


async def test_stream_text_usage_done() -> None:
    chunks: list[str] = []
    resp = sse(
        ": keepalive comment",
        {"id": "x"},  # no choices
        chunk("Hel", usage={"prompt_tokens": 1, "completion_tokens": 1}),
        "event: ping",
        "data: not json",
        "data: [1]",
        chunk("lo", finish_reason="stop", usage={"prompt_tokens": 5, "completion_tokens": 2}),
        "data: [DONE]",
        chunk("AFTER DONE"),
    )
    c, seen = make(lambda r: resp)
    out = await c.complete(MSGS, [], CancelToken(), on_chunk=chunks.append)
    assert chunks == ["Hel", "lo"]
    assert out.text == "Hello"
    assert out.finish_reason == "stop"
    assert (out.usage.input_tokens, out.usage.output_tokens, out.usage.estimated) == (5, 2, False)
    sent = json.loads(seen[0].content)
    assert sent["stream"] is True
    assert sent["stream_options"] == {"include_usage": True}


async def test_stream_fragmented_tool_calls() -> None:
    def tc(index: int, **fn: str) -> dict[str, Any]:
        return {"index": index, "function": fn}

    resp = sse(
        chunk(delta={"tool_calls": [{**tc(0, name="read_file", arguments='{"pa'), "id": "c0"}]}),
        chunk(delta={"tool_calls": [{**tc(1, name="grep", arguments=""), "id": "c1"}]}),
        chunk(delta={"tool_calls": [tc(0, arguments='th":"a"}')]}),
        chunk(delta={"tool_calls": [tc(1, arguments='{"q":1}')]}),
        chunk(finish_reason="tool_calls"),
        "data: [DONE]",
    )
    c, _ = make(lambda r: resp)
    out = await c.complete(MSGS, [], CancelToken(), on_chunk=lambda s: None)
    assert [(t.id, t.name, t.arguments) for t in out.tool_calls] == [
        ("c0", "read_file", '{"path":"a"}'),
        ("c1", "grep", '{"q":1}'),
    ]
    assert out.finish_reason == "tool_calls"
    assert out.usage.estimated is True


async def test_stream_whole_tool_calls_without_index() -> None:
    whole = {"id": "a", "function": {"name": "f", "arguments": "{}"}, "extra_content": {"g": 1}}
    whole2 = {"id": "b", "function": {"name": "g"}}
    resp = sse(
        chunk(delta={"tool_calls": [whole, whole2], "extra_content": {"m": 1}}),
        "data: [DONE]",
    )
    c, _ = make(lambda r: resp)
    out = await c.complete(MSGS, [], CancelToken(), on_chunk=lambda s: None)
    assert [(t.id, t.name, t.arguments) for t in out.tool_calls] == [
        ("a", "f", "{}"),
        ("b", "g", "{}"),
    ]
    assert out.raw_message is not None
    assert out.raw_message["extra_content"] == {"m": 1}
    assert out.raw_message["tool_calls"][0]["extra_content"] == {"g": 1}


async def test_stream_requested_but_json_returned() -> None:
    body = {"choices": [{"message": {"content": "plain"}}]}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    got: list[str] = []
    out = await c.complete(MSGS, [], CancelToken(), on_chunk=got.append)
    assert out.text == "plain"


async def test_mid_stream_error_object() -> None:
    resp = sse(chunk("a"), {"error": {"code": 429, "message": "slow down"}})
    c, _ = make(lambda r: resp)
    with pytest.raises(LimitError):
        await c.complete(MSGS, [], CancelToken(), on_chunk=lambda s: None)


async def test_200_with_error_object_and_bad_json() -> None:
    c, _ = make(lambda r: httpx.Response(200, json={"error": {"message": "boom"}}))
    with pytest.raises(TransientError):
        await c.complete(MSGS, [], CancelToken())
    c, _ = make(lambda r: httpx.Response(200, content=b"<html>"))
    with pytest.raises(BackendError):
        await c.complete(MSGS, [], CancelToken())
    c, _ = make(lambda r: httpx.Response(200, json=[1]))
    with pytest.raises(BackendError):
        await c.complete(MSGS, [], CancelToken())


@pytest.mark.parametrize(
    ("status", "exc"),
    [(401, AuthError), (403, AuthError), (404, BackendConfigError), (429, LimitError),
     (500, TransientError), (503, TransientError), (422, BackendError)],
)  # fmt: skip
async def test_status_classes(status: int, exc: type[BackendError]) -> None:
    c, _ = make(lambda r: httpx.Response(status, json={"error": {"message": "nope"}}))
    for cb in (None, lambda s: None):
        with pytest.raises(exc) as ei:
            await c.complete(MSGS, [], CancelToken(), on_chunk=cb)
        assert ei.value.backend == "prov"


async def test_array_shaped_gemini_errors() -> None:
    body = [{"error": {"code": 404, "message": "gone", "status": "NOT_FOUND"}}]
    c, _ = make(lambda r: httpx.Response(404, json=body))
    with pytest.raises(BackendConfigError):
        await c.complete(MSGS, [], CancelToken())
    body = [
        {
            "error": {
                "code": 400,
                "message": "Please pass a valid API key",
                "status": "INVALID_ARGUMENT",
            }
        }
    ]
    c, _ = make(lambda r: httpx.Response(400, json=body))
    with pytest.raises(AuthError):
        await c.complete(MSGS, [], CancelToken())


async def test_429_retry_after_to_reset_at() -> None:
    c, _ = make(lambda r: httpx.Response(429, headers={"retry-after": "60"}, text="{}"))
    with pytest.raises(LimitError) as ei:
        await c.complete(MSGS, [], CancelToken())
    assert ei.value.reset_at is not None


async def test_missing_key_is_auth_error() -> None:
    c, seen = make(lambda r: httpx.Response(200), key=None)
    with pytest.raises(AuthError) as ei:
        await c.complete(MSGS, [], CancelToken())
    assert ei.value.fix_hint is not None
    assert "PROV_KEY" in ei.value.fix_hint
    assert seen == []
    http = make_client(
        frozenset({HOST}), transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    c2 = OpenAICompatClient(BASE, "m", lambda: None, "p", http)
    with pytest.raises(AuthError):
        await c2.complete(MSGS, [], CancelToken())


async def test_timeouts_and_connect_errors_are_transient() -> None:
    def boom(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    c, _ = make(boom)
    with pytest.raises(TransientError):
        await c.complete(MSGS, [], CancelToken())

    def refused(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no")

    c, _ = make(refused)
    with pytest.raises(TransientError):
        await c.complete(MSGS, [], CancelToken(), on_chunk=lambda s: None)


async def test_redirect_refused() -> None:
    c, seen = make(lambda r: httpx.Response(302, headers={"location": "https://evil.example.org/"}))
    with pytest.raises(BackendError):
        await c.complete(MSGS, [], CancelToken())
    assert len(seen) == 1


async def test_policy_refusals() -> None:
    http = make_client(
        frozenset({"other.example.com"}),
        transport=httpx.MockTransport(lambda r: httpx.Response(200)),
    )
    c = OpenAICompatClient(BASE, "m", lambda: "k" * 12, "p", http)
    with pytest.raises(BackendConfigError):
        await c.complete(MSGS, [], CancelToken())
    with pytest.raises(BackendConfigError):
        OpenAICompatClient("http://api.example.com/v1", "m", lambda: "k", "p", http)


async def test_oversized_body_refused() -> None:
    c, _ = make(lambda r: httpx.Response(200, content=b"x" * (9 * 1024 * 1024)))
    with pytest.raises(BackendError):
        await c.complete(MSGS, [], CancelToken())


async def test_secret_not_in_errors() -> None:
    key = "sk-test-ECHOEDSECRET0123456789"
    get_default_redactor().register_secret(key)
    c, _ = make(
        lambda r: httpx.Response(500, text=f"echo {key} and {r.headers['authorization']}"), key=key
    )
    with pytest.raises(TransientError) as ei:
        await c.complete(MSGS, [], CancelToken())
    assert key not in str(ei.value)
    assert key not in repr(c)


class _Hang(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        await asyncio.Event().wait()  # blocks until cancelled
        yield b"never"  # pragma: no cover


async def test_cancel_mid_stream() -> None:
    c, _ = make(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Hang())
    )
    tok = CancelToken()
    got: list[str] = []

    def on_chunk(s: str) -> None:
        got.append(s)
        tok.cancel()

    with pytest.raises(Cancelled):
        await asyncio.wait_for(c.complete(MSGS, [], tok, on_chunk=on_chunk), 5)
    assert got == ["a"]


async def test_pre_cancelled() -> None:
    c, seen = make(lambda r: httpx.Response(200))
    tok = CancelToken()
    tok.cancel()
    with pytest.raises(Cancelled):
        await c.complete(MSGS, [], tok)
    assert seen == []


# ---- round 2: stream/body errors, truncation, tool-call merging, deadline ----


def _stream(c: OpenAICompatClient, got: list[str] | None = None) -> Any:
    return c.complete(MSGS, [], CancelToken(), on_chunk=(got if got is not None else []).append)


async def test_openrouter_style_error_next_to_choices() -> None:
    ev = {"error": {"code": 429, "message": "rate"}, "choices": [{"finish_reason": "error"}]}
    c, _ = make(lambda r: sse(ev))
    with pytest.raises(LimitError):
        await _stream(c)


async def test_finish_reason_error_and_content_filter() -> None:
    c, _ = make(lambda r: sse(chunk("a"), chunk(finish_reason="error")))
    got: list[str] = []
    with pytest.raises(TransientError) as ei:
        await _stream(c, got)
    assert ei.value.output_started is True
    c, _ = make(lambda r: sse(chunk(finish_reason="error")))
    with pytest.raises(TransientError) as ei:
        await _stream(c)
    assert ei.value.output_started is False
    c, _ = make(lambda r: sse(chunk(finish_reason="content_filter"), "data: [DONE]"))
    with pytest.raises(BackendError, match="content filter"):
        await _stream(c)
    body = {"choices": [{"finish_reason": "content_filter", "message": {"content": ""}}]}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    with pytest.raises(BackendError):
        await c.complete(MSGS, [], CancelToken())


async def test_non_stream_200_error_with_choices() -> None:
    body = {"error": {"message": "x", "code": "429"}, "choices": []}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    with pytest.raises(LimitError):
        await c.complete(MSGS, [], CancelToken())


async def test_finish_length_appends_notice() -> None:
    from swapai.backends.api.openai_compat import TRUNCATION_NOTICE

    c, _ = make(lambda r: sse(chunk("abc", finish_reason="length"), "data: [DONE]"))
    got: list[str] = []
    out = await _stream(c, got)
    assert out.finish_reason == "length"
    assert out.text == "abc\n" + TRUNCATION_NOTICE
    assert got[-1] == TRUNCATION_NOTICE
    body = {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    assert (await c.complete(MSGS, [], CancelToken())).text == TRUNCATION_NOTICE


async def test_truncated_streams() -> None:
    c, _ = make(lambda r: sse(chunk("partial")))
    got: list[str] = []
    with pytest.raises(TransientError) as ei:
        await _stream(c, got)
    assert ei.value.output_started is True
    c, _ = make(lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}))
    with pytest.raises(TransientError) as ei:
        await _stream(c)
    assert ei.value.output_started is False


async def test_multiline_data_event_and_trailing_event_without_blank() -> None:
    obj = json.dumps(chunk("hi", finish_reason="stop"), indent=1).splitlines()
    raw = "\n".join("data: " + ln for ln in obj) + "\n\n" + "data: [DONE]"  # no final blank
    c, _ = make(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=raw)
    )
    assert (await _stream(c)).text == "hi"


async def test_bare_cr_line_endings() -> None:
    raw = "data: " + json.dumps(chunk("x", finish_reason="stop")) + "\r\r" + "data: [DONE]\r\r"
    c, _ = make(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=raw)
    )
    assert (await _stream(c)).text == "x"


async def test_only_undecodable_events() -> None:
    c, _ = make(lambda r: sse("data: junk", "data: more junk", "data: [DONE]"))
    with pytest.raises(BackendError) as ei:
        await _stream(c)
    assert not isinstance(ei.value, TransientError)


async def test_same_index_parallel_calls_and_synth_ids() -> None:
    def call(i: str, name: str, args: str) -> dict[str, Any]:
        return {"index": 0, "id": i, "function": {"name": name, "arguments": args}}

    resp = sse(
        chunk(delta={"tool_calls": [call("a", "f", '{"x":')]}),
        chunk(delta={"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}),
        chunk(delta={"tool_calls": [call("b", "g", "{}")]}),
        chunk(finish_reason="tool_calls"),
        "data: [DONE]",
    )
    c, _ = make(lambda r: resp)
    out = await _stream(c)
    assert [(t.id, t.name, t.arguments) for t in out.tool_calls] == [
        ("a", "f", '{"x":1}'),
        ("b", "g", "{}"),
    ]


async def test_no_index_fragments_phantoms_and_missing_ids() -> None:
    nm = {"function": {"name": "f", "arguments": "{"}}
    resp = sse(
        chunk(delta={"tool_calls": [{}]}),  # phantom: nothing to attach, nothing to say
        chunk(delta={"tool_calls": [nm]}),
        chunk(delta={"tool_calls": [{"function": {"arguments": '"a":1}'}}]}),  # appends to last
        chunk(delta={"tool_calls": [{"function": {"name": "g"}}]}),  # no id/index: appends
        chunk(delta={"tool_calls": [{"index": 5, "id": "call_1", "function": {"name": "h"}}]}),
        "data: [DONE]",
    )
    c, _ = make(lambda r: resp)
    out = await _stream(c)
    ids = [t.id for t in out.tool_calls]
    assert len(set(ids)) == len(ids) == 2
    assert out.tool_calls[0].arguments == '{"a":1}'
    assert out.raw_message is not None
    assert [t["id"] for t in out.raw_message["tool_calls"]] == ids


async def test_reset_after_partial_output() -> None:
    class Boom(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
            raise httpx.ReadError("reset")

    c, _ = make(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Boom())
    )
    with pytest.raises(TransientError) as ei:
        await _stream(c)
    assert ei.value.output_started is True


@pytest.mark.parametrize(
    ("err", "exc"),
    [
        ({"code": "rate_limit_exceeded", "message": "x"}, LimitError),
        ({"type": "insufficient_quota", "message": "x"}, LimitError),
        ({"status": "RESOURCE_EXHAUSTED", "message": "x"}, LimitError),
        ({"code": "quota_exceeded", "message": "x"}, LimitError),
        ({"code": 402, "message": "need credits"}, AuthError),
    ],
)
async def test_in_stream_string_codes(err: dict[str, Any], exc: type[BackendError]) -> None:
    c, _ = make(lambda r: sse({"error": err}))
    with pytest.raises(exc):
        await _stream(c)


async def test_http_402_is_auth_with_billing_hint() -> None:
    c, _ = make(lambda r: httpx.Response(402, json={"error": {"message": "credits"}}))
    with pytest.raises(AuthError) as ei:
        await c.complete(MSGS, [], CancelToken())
    assert ei.value.fix_hint is not None
    assert "credits" in ei.value.fix_hint


async def test_overall_deadline() -> None:
    http = make_client(
        frozenset({HOST}),
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=_Hang()
            )
        ),
    )
    c = OpenAICompatClient(BASE, "m", lambda: "k" * 12, "p", http, deadline_s=0.05)
    with pytest.raises(TransientError, match="deadline") as ei:
        await asyncio.wait_for(_stream(c), 5)
    assert ei.value.output_started is True


# ---- round 3 ----


async def test_output_started_set_on_any_typed_error_after_text() -> None:
    err = {"error": {"code": "rate_limit_exceeded", "message": "x"}}
    c, _ = make(lambda r: sse(chunk("half"), err))
    with pytest.raises(LimitError) as ei:
        await _stream(c)
    assert ei.value.output_started is True
    c, _ = make(lambda r: sse(chunk("half"), chunk(finish_reason="content_filter")))
    with pytest.raises(BackendError) as ei2:
        await _stream(c)
    assert ei2.value.output_started is True
    c, _ = make(lambda r: sse(chunk("half"), {"error": {"code": 500, "message": "x"}}))
    with pytest.raises(TransientError) as ei3:
        await _stream(c)
    assert ei3.value.output_started is True
    c, _ = make(lambda r: sse({"error": {"code": 429, "message": "x"}}))
    with pytest.raises(LimitError) as ei4:
        await _stream(c)
    assert ei4.value.output_started is False


async def test_json_reply_with_on_chunk_emits_once() -> None:
    body = {"choices": [{"message": {"content": "whole"}, "finish_reason": "stop"}]}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    got: list[str] = []
    out = await _stream(c, got)
    assert got == ["whole"]
    assert out.text == "whole"
    body = {"choices": [{"message": {"content": "cut"}, "finish_reason": "length"}]}
    c, _ = make(lambda r: httpx.Response(200, json=body))
    got = []
    await _stream(c, got)
    assert got == ["cut", "[output truncated: max tokens reached]"]
