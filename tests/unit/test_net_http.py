from __future__ import annotations

import time
from collections.abc import AsyncIterator

import httpx
import pytest

from swapai.core.errors import (
    AuthError,
    BackendConfigError,
    BackendError,
    LimitError,
    TransientError,
)
from swapai.net.classify import classify_http_error, classify_transport_error, parse_retry_after
from swapai.net.http import (
    USER_AGENT,
    NetworkPolicyError,
    iter_sse_lines,
    make_client,
    read_body_capped,
)
from swapai.security.redact import get_default_redactor

HOSTS = frozenset({"api.example.com"})


def client(handler: httpx.MockTransport | None = None) -> httpx.AsyncClient:
    h = handler or httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ua": r.headers["user-agent"]})
    )
    return make_client(HOSTS, transport=h)


async def test_ok_and_user_agent() -> None:
    async with client() as c:
        r = await c.get("https://api.example.com/x")
    assert r.json() == {"ua": USER_AGENT}
    assert USER_AGENT.startswith("swapai/")


async def test_http_refused() -> None:
    async with client() as c:
        with pytest.raises(NetworkPolicyError):
            await c.get("http://api.example.com/x")


async def test_host_not_allowed() -> None:
    async with client() as c:
        with pytest.raises(NetworkPolicyError):
            await c.get("https://evil.example.org/x")


async def test_redirect_not_followed() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(302, headers={"location": "https://evil.example.org/"})

    async with client(httpx.MockTransport(handler)) as c:
        r = await c.get("https://api.example.com/x")
    assert r.status_code == 302
    assert seen == ["https://api.example.com/x"]


async def test_body_cap() -> None:
    t = httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 100))
    async with client(t) as c, c.stream("GET", "https://api.example.com/") as r:
        with pytest.raises(BackendError):
            await read_body_capped(r, 10)
    t2 = httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 100))
    async with client(t2) as c, c.stream("GET", "https://api.example.com/") as r:
        assert len(await read_body_capped(r, 1000)) == 100


async def test_body_cap_content_length() -> None:
    t = httpx.MockTransport(
        lambda r: httpx.Response(200, content=b"x", headers={"content-length": "999"})
    )
    async with client(t) as c, c.stream("GET", "https://api.example.com/") as r:
        r.headers["content-length"] = "999"
        with pytest.raises(BackendError):
            await read_body_capped(r, 10)


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, parts: list[bytes]) -> None:
        self.parts = parts

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for p in self.parts:
            yield p


async def _lines(parts: list[bytes], **kw: int) -> list[str]:
    t = httpx.MockTransport(lambda r: httpx.Response(200, stream=_Chunks(parts)))
    async with client(t) as c, c.stream("GET", "https://api.example.com/") as r:
        return [x async for x in iter_sse_lines(r, **kw)]


async def test_sse_lines_fragmented() -> None:
    out = await _lines([b"data: a\r\n\nda", b"ta: b\n", b"tail"])
    assert out == ["data: a", "", "data: b", "tail"]


async def test_sse_line_too_long() -> None:
    with pytest.raises(BackendError):
        await _lines([b"x" * 50 + b"\n"], max_line=10)
    with pytest.raises(BackendError):
        await _lines([b"x" * 50], max_line=10)


async def test_stream_total_cap() -> None:
    with pytest.raises(BackendError):
        await _lines([b"a\n" * 20], max_total=10)


# ---- classification ----


def cls(status: int, body: str = "", headers: dict[str, str] | None = None) -> BackendError:
    return classify_http_error(status, headers or {}, body, "p", key_env_var="P_KEY")


@pytest.mark.parametrize("status", [401, 403])
def test_auth(status: int) -> None:
    e = cls(status, '{"error":{"message":"Invalid API Key","code":"invalid_api_key"}}')
    assert isinstance(e, AuthError)
    assert e.fix_hint is not None
    assert "P_KEY" in e.fix_hint
    assert e.backend == "p"


def test_gemini_bad_key_400_is_auth() -> None:
    body = (
        '[{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.",'
        '"status":"INVALID_ARGUMENT"}}]'
    )
    assert isinstance(cls(400, body), AuthError)


def test_400_other_is_backend_error() -> None:
    e = cls(400, '{"error":{"message":"bad request"}}')
    assert type(e) is BackendError


def test_404_gemini_array_is_config_error() -> None:
    body = (
        '[{"error":{"code":404,"message":"model is no longer available to new users",'
        '"status":"NOT_FOUND"}}]'
    )
    e = cls(404, body)
    assert isinstance(e, BackendConfigError)
    assert not isinstance(e, LimitError)
    assert "NOT_FOUND" in str(e)


@pytest.mark.parametrize("status", [408, 409, 425, 500, 502, 503, 504, 529])
def test_transient(status: int) -> None:
    e = cls(status, "oops", {"retry-after": "7"})
    assert isinstance(e, TransientError)
    assert e.retry_after == 7.0


def test_429_limit_variants() -> None:
    now = time.time()
    e = cls(429, "{}", {"retry-after": "30"})
    assert isinstance(e, LimitError)
    assert e.reset_at is not None
    assert now + 29 < e.reset_at < now + 32
    assert cls(429).reset_at is None  # type: ignore[attr-defined]
    assert cls(429, "", {"retry-after": "garbage"}).reset_at is None  # type: ignore[attr-defined]


def test_retry_after_parsing() -> None:
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("-5") == 0.0
    assert parse_retry_after("99999999999") == 7 * 24 * 3600.0
    assert parse_retry_after("nan") is None
    assert parse_retry_after("inf") is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=1445412480 - 60) == 60.0
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=1445412480 + 60) == 0.0
    assert parse_retry_after("not a date at all") is None


def test_other_4xx_and_odd_bodies() -> None:
    assert type(cls(422, "plain text")) is BackendError
    assert type(cls(418, "")) is BackendError
    assert type(cls(422, "[1,2]")) is BackendError
    assert type(cls(422, '{"error":"just a string"}')) is BackendError
    assert type(cls(422, '{"error":5}')) is BackendError
    assert "just a string" in str(cls(422, '{"error":"just a string"}'))


def test_huge_body_truncated() -> None:
    e = cls(500, "A" * 5_000_000)
    assert len(str(e)) <= 300


def test_secret_never_in_error() -> None:
    key = "sk-test-SECRETSECRETSECRET12345"
    get_default_redactor().register_secret(key)
    for body in (
        key,
        f'{{"error":{{"message":"bad {key}"}}}}',
        f'[{{"error":{{"message":"{key}"}}}}]',
    ):
        for status in (400, 401, 404, 429, 500, 422):
            assert key not in str(cls(status, body))


def test_transport_errors() -> None:
    assert isinstance(classify_transport_error(httpx.ReadTimeout("t"), "p"), TransientError)
    assert isinstance(classify_transport_error(httpx.ConnectError("c"), "p"), TransientError)
    assert type(classify_transport_error(ValueError("x"), "p")) is BackendError


async def test_cookies_never_stored_or_replayed() -> None:
    seen: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, headers={"Set-Cookie": "sid=abc; Path=/"}, json={})

    async with make_client(HOSTS, transport=httpx.MockTransport(h)) as c:
        await c.get("https://api.example.com/a")
        await c.get("https://api.example.com/b")
        assert len(c.cookies.jar) == 0
    assert all("cookie" not in r.headers for r in seen)


async def test_port_policy() -> None:
    ok = httpx.MockTransport(lambda r: httpx.Response(200))
    async with make_client(HOSTS, transport=ok) as c:
        await c.get("https://api.example.com:443/x")
        with pytest.raises(NetworkPolicyError):
            await c.get("https://api.example.com:8443/x")
    async with make_client(frozenset({"api.example.com:8443"}), transport=ok) as c:
        await c.get("https://api.example.com:8443/x")
        with pytest.raises(NetworkPolicyError):
            await c.get("https://api.example.com/x")


def test_reset_at_uses_injected_clock() -> None:
    e = classify_http_error(429, {"retry-after": "30"}, "", "p", clock=lambda: 1e6)
    assert isinstance(e, LimitError)
    assert e.reset_at == 1e6 + 30


async def test_bare_cr_split_across_chunks() -> None:
    assert await _lines([b"a\r", b"\nb\rc\r"]) == ["a", "b", "c"]


def test_retry_after_http_date_uses_injected_clock_and_headers_case() -> None:
    date = "Thu, 01 Jan 1970 00:20:00 GMT"  # epoch 1200
    e = classify_http_error(429, {"Retry-After": date}, "", "p", clock=lambda: 1000.0)
    assert isinstance(e, LimitError)
    assert e.reset_at == 1200.0
    h = httpx.Headers({"RETRY-AFTER": "5"})
    e2 = classify_http_error(429, h, "", "p", clock=lambda: 10.0)
    assert isinstance(e2, LimitError)
    assert e2.reset_at == 15.0
