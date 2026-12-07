from __future__ import annotations

import httpx
import pytest

from swapai.backends.api.presets import PRESETS, build_client
from swapai.backends.base import CancelToken
from swapai.core.errors import AuthError, BackendConfigError
from swapai.net.http import make_client


class _Secrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: str) -> str | None:
        return self.values.get(name)


def test_preset_table() -> None:
    g = PRESETS["gemini-api"]
    assert g.default_model == "gemini-3.5-flash-lite"
    assert g.key_env_var == "GEMINI_API_KEY"
    assert g.verified
    assert PRESETS["groq"].default_model is None
    assert PRESETS["openrouter"].key_env_var == "OPENROUTER_API_KEY"
    for p in PRESETS.values():
        assert p.base_url.startswith("https://")
        assert p.allowed_hosts


async def test_build_client_gemini_end_to_end() -> None:
    p = PRESETS["gemini-api"]
    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

    http = make_client(p.allowed_hosts, transport=httpx.MockTransport(h))
    c = build_client(p, None, _Secrets({"GEMINI_API_KEY": "gem-key-123456789"}), http)
    out = await c.complete([{"role": "user", "content": "ping"}], [], CancelToken())
    assert out.text == "pong"
    assert str(seen[0].url) == (
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert b"gemini-3.5-flash-lite" in seen[0].content


async def test_missing_key_hint_and_model_override() -> None:
    p = PRESETS["groq"]
    http = make_client(
        p.allowed_hosts, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    c = build_client(p, "some-model", _Secrets({}), http)
    with pytest.raises(AuthError) as ei:
        await c.complete([], [], CancelToken())
    assert ei.value.fix_hint is not None
    assert "GROQ_API_KEY" in ei.value.fix_hint


def test_model_required_when_no_default() -> None:
    p = PRESETS["openrouter"]
    http = make_client(
        p.allowed_hosts, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    with pytest.raises(BackendConfigError):
        build_client(p, None, _Secrets({}), http)
