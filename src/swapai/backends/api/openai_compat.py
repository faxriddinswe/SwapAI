"""OpenAI-compatible chat adapter implementing ``ChatClient`` (FR-13).

VERIFIED only for Gemini (known-limitations 2.1): non-stream, SSE with cumulative usage,
non-stream tool calls. UNVERIFIED for all providers: streamed tool-call deltas (assumed
OpenAI convention: ``index``; id/name once; ``arguments`` appended; parallel calls that all
reuse index 0 with distinct ids get separate slots), in-stream error shapes, and any Groq
or OpenRouter response shape. Unknown fields are tolerated everywhere.

Failure policy:
* An ``error`` key anywhere in a chunk or body becomes a typed error (also next to
  ``choices``). ``finish_reason`` ``error`` is transient, ``content_filter`` a BackendError.
* A stream with no ``[DONE]`` and no finish_reason was truncated: TransientError.
* ``finish_reason == "length"`` keeps the text and appends a fixed truncation notice.
* Once assistant text has been passed to ``on_chunk``, any later transient failure (reset,
  truncation, deadline) is raised with ``output_started=True`` so the router does not retry
  in place and print the text twice.
* The whole call, streaming included, has a wall-clock ``deadline_s`` (default 600 s).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx

from swapai.backends.api.accumulator import TRUNCATION_NOTICE, Acc, OpenAICompletion, as_int
from swapai.backends.base import CancelToken
from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    Cancelled,
    TransientError,
)
from swapai.net.classify import classify_http_error, classify_transport_error
from swapai.net.http import iter_sse_lines, read_body_capped

__all__ = ["TRUNCATION_NOTICE", "OpenAICompatClient", "OpenAICompletion", "classify_http_error"]

DEFAULT_DEADLINE_S = 600.0
_ERROR_BODY_LIMIT = 64 * 1024


class OpenAICompatClient:
    """``ChatClient`` for any OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key_getter: Callable[[], str | None],
        backend_name: str,
        client: httpx.AsyncClient,
        extra_headers: dict[str, str] | None = None,
        key_env_var: str | None = None,
        deadline_s: float = DEFAULT_DEADLINE_S,
    ) -> None:
        if not base_url.lower().startswith("https://"):
            raise BackendConfigError(
                f"{backend_name}: base_url must be https", backend=backend_name
            )
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._model = model
        self._key = api_key_getter
        self._name = backend_name
        self._client = client
        self._extra = dict(extra_headers or {})
        self._key_env = key_env_var
        self._deadline = deadline_s

    def __repr__(self) -> str:
        return f"OpenAICompatClient(backend={self._name!r}, model={self._model!r})"

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cancel: CancelToken,
        on_chunk: Callable[[str], None] | None = None,
    ) -> OpenAICompletion:
        if cancel.cancelled:
            raise Cancelled
        key = self._key()
        if not key:
            hint = f"set {self._key_env}" if self._key_env else "configure an API key"
            raise AuthError(
                f"{self._name}: no API key available", fix_hint=hint, backend=self._name
            )
        payload: dict[str, Any] = {"model": self._model, "messages": messages}
        if tools:
            payload["tools"] = tools
        if on_chunk is not None:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        headers = {**self._extra, "Authorization": f"Bearer {key}"}

        call = asyncio.ensure_future(self._call(payload, headers, messages, on_chunk))
        waiter = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait({call, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if not call.done():
                raise Cancelled
            return call.result()
        finally:
            for t in (call, waiter):
                if not t.done():
                    t.cancel()
            await asyncio.gather(call, waiter, return_exceptions=True)

    async def _call(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
        messages: list[dict[str, Any]],
        on_chunk: Callable[[str], None] | None,
    ) -> OpenAICompletion:
        started = False

        def emit(piece: str) -> None:
            nonlocal started
            if piece and on_chunk is not None:
                started = True
                on_chunk(piece)

        try:
            async with asyncio.timeout(self._deadline):
                return await self._exchange(payload, headers, messages, on_chunk, emit)
        except TimeoutError:
            raise TransientError(
                f"{self._name}: call exceeded {self._deadline:g}s deadline",
                output_started=started,
                backend=self._name,
            ) from None
        except BackendError as exc:
            exc.output_started = exc.output_started or started
            raise
        except httpx.HTTPError as exc:
            err = classify_transport_error(exc, self._name)
            if isinstance(err, TransientError):
                err.output_started = started
            raise err from None

    async def _exchange(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
        messages: list[dict[str, Any]],
        on_chunk: Callable[[str], None] | None,
        emit: Callable[[str], None],
    ) -> OpenAICompletion:
        async with self._client.stream("POST", self._url, json=payload, headers=headers) as resp:
            if resp.status_code >= 300:
                body = await read_body_capped(resp, _ERROR_BODY_LIMIT)
                raise classify_http_error(
                    resp.status_code,
                    resp.headers,
                    body.decode("utf-8", errors="replace"),
                    self._name,
                    key_env_var=self._key_env,
                )
            acc = Acc()
            streamed = False
            ctype = resp.headers.get("content-type", "").lower()
            if on_chunk is not None and "json" not in ctype:
                streamed = True
                await self._read_stream(resp, acc, emit)
            else:
                self._read_json(await read_body_capped(resp), acc)
        self._check_finish(acc, started=streamed and bool("".join(acc.text)))
        done = acc.build(messages)
        if on_chunk is not None and not streamed:
            emit("".join(acc.text))  # JSON reply although streaming was requested: emit once
        if acc.finish == "length" and on_chunk is not None:
            emit(TRUNCATION_NOTICE)
        return done

    def _check_finish(self, acc: Acc, *, started: bool) -> None:
        if acc.finish == "error":
            raise TransientError(
                f"{self._name}: provider reported finish_reason=error",
                output_started=started,
                backend=self._name,
            )
        if acc.finish == "content_filter":
            raise BackendError(
                f"{self._name}: response blocked by provider content filter", backend=self._name
            )

    def _read_json(self, body: bytes, acc: Acc) -> None:
        try:
            data = json.loads(body)
        except ValueError:
            raise BackendError(
                f"{self._name}: response was not valid JSON", backend=self._name
            ) from None
        if not isinstance(data, dict):
            raise BackendError(f"{self._name}: unexpected response shape", backend=self._name)
        self._raise_if_error(data)
        acc.add_choice(data, "message")

    def _raise_if_error(self, obj: dict[str, Any]) -> None:
        err = obj.get("error")
        if err is None:
            return
        raw_code = err.get("code") if isinstance(err, dict) else None
        code = as_int(raw_code)
        if code is None and isinstance(raw_code, str) and raw_code.isdigit():
            code = int(raw_code)
        raise classify_http_error(
            code if code and 400 <= code < 600 else 502,
            {},
            json.dumps(obj)[:_ERROR_BODY_LIMIT],
            self._name,
            key_env_var=self._key_env,
        )

    async def _read_stream(
        self, resp: httpx.Response, acc: Acc, emit: Callable[[str], None]
    ) -> None:
        pending: list[str] = []
        valid = invalid = 0
        done = False

        def dispatch() -> bool:
            nonlocal valid, invalid
            data = "\n".join(pending)
            pending.clear()
            if data == "[DONE]":
                return True
            try:
                obj = json.loads(data)
            except ValueError:
                invalid += 1
                return False
            if not isinstance(obj, dict):
                invalid += 1
                return False
            valid += 1
            self._raise_if_error(obj)
            emit(acc.add_choice(obj, "delta"))
            return False

        async for line in iter_sse_lines(resp):
            if line == "":
                if pending and dispatch():
                    done = True
                    break
            elif line.startswith("data:"):
                pending.append(line[5:].removeprefix(" "))
            # comments (":") and event:/id:/retry: fields are ignored
        if pending and not done:
            done = dispatch()
        if invalid and not valid:
            raise BackendError(f"{self._name}: stream had no valid chunks", backend=self._name)
        if not done and acc.finish is None:
            raise TransientError(
                f"{self._name}: stream ended without completion (truncated)",
                output_started=bool("".join(acc.text)),
                backend=self._name,
            )
