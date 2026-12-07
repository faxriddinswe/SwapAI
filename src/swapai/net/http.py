"""The single HTTP client factory (FR-68, NFR-06, security.md section 10).

Policy enforced here, for every request including any redirect hop:

* HTTPS only (``http://`` is rejected before anything is sent).
* Host must be in the allow-list derived from configured providers.
* ``follow_redirects=False``: a 3xx is returned to the caller, never followed, so
  credentials can never be forwarded to another host.
* Explicit connect/read/write/pool timeouts, bounded body and SSE line sizes.
* TLS verification stays on; ``verify`` is not exposed.
* ``trust_env=False``: proxy and CA environment variables (HTTP_PROXY, SSL_CERT_FILE,
  netrc) are NOT honoured. Trade-off (UNVERIFIED for real corporate setups): users behind
  a mandatory proxy cannot use API backends until explicit proxy config is added.
* Fixed ``User-Agent: swapai/<version>``; no telemetry, no personal information.
"""

from __future__ import annotations

import http.cookiejar
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx

from swapai import __version__
from swapai.core.errors import BackendConfigError, BackendError

USER_AGENT = f"swapai/{__version__}"
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_STREAM_BYTES = 32 * 1024 * 1024
MAX_SSE_LINE_BYTES = 1024 * 1024
DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)


class NetworkPolicyError(BackendConfigError):
    """A request was refused by the network policy before it was sent."""


def check_url(url: httpx.URL, allowed_hosts: frozenset[str]) -> None:
    """Raise :class:`NetworkPolicyError` unless ``url`` is HTTPS to an allowed host."""
    if url.scheme != "https":
        raise NetworkPolicyError("refusing non-HTTPS request (policy: HTTPS only)")
    host = (url.host or "").lower()
    # httpx reports port None for the scheme default (443). Any other port must be listed
    # explicitly as "host:port" in the allow-list.
    key = host if url.port in (None, 443) else f"{host}:{url.port}"
    if key not in allowed_hosts:
        raise NetworkPolicyError(f"refusing request to host/port not in allow-list: {key!r}")


class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    """Cookie policy that accepts and returns nothing: cookies are never stored or replayed."""

    def set_ok(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        return False

    def return_ok(self, cookie: http.cookiejar.Cookie, request: Any) -> bool:
        return False

    def domain_return_ok(self, domain: str, request: Any) -> bool:
        return False

    def path_return_ok(self, path: str, request: Any) -> bool:
        return False


class _PolicyClient(httpx.AsyncClient):
    """AsyncClient that checks the policy on every send (``stream()`` goes via ``send``)."""

    def __init__(self, allowed_hosts: frozenset[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self.cookies.jar.set_policy(_NoCookies())

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        check_url(request.url, self._allowed_hosts)
        return await super().send(request, **kwargs)


def make_client(
    allowed_hosts: frozenset[str],
    timeout: httpx.Timeout | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Build the policy-enforcing client. ``transport`` is for tests (MockTransport)."""
    return _PolicyClient(
        allowed_hosts,
        timeout=timeout or DEFAULT_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        headers={"User-Agent": USER_AGENT},
    )


async def read_body_capped(response: httpx.Response, limit: int = MAX_BODY_BYTES) -> bytes:
    """Read a (streamed) response body, refusing anything larger than ``limit``."""
    declared = response.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise BackendError("response body too large (refused)")
    buf = bytearray()
    async for part in response.aiter_bytes():
        buf += part
        if len(buf) > limit:
            raise BackendError("response body too large (refused)")
    return bytes(buf)


def _split_lines(buf: bytearray, final: bool) -> Iterator[bytes]:
    """Pop complete lines (``\\n``, ``\\r\\n`` or bare ``\\r``) off ``buf``."""
    while True:
        ends = [i for i in (buf.find(b"\n"), buf.find(b"\r")) if i != -1]
        if not ends:
            return
        i = min(ends)
        if buf[i] == 13:  # \r: a following \n may arrive in the next chunk
            if i + 1 == len(buf) and not final:
                return
            width = 2 if buf[i + 1 : i + 2] == b"\n" else 1
        else:
            width = 1
        line = bytes(buf[:i])
        del buf[: i + width]
        yield line


async def iter_sse_lines(
    response: httpx.Response,
    max_line: int = MAX_SSE_LINE_BYTES,
    max_total: int = MAX_STREAM_BYTES,
) -> AsyncIterator[str]:
    """Yield decoded lines (LF, CRLF or bare CR endings) with size caps."""
    buf = bytearray()
    total = 0
    async for part in response.aiter_bytes():
        total += len(part)
        if total > max_total:
            raise BackendError("stream too large (refused)")
        buf += part
        for line in _split_lines(buf, final=False):
            if len(line) > max_line:
                raise BackendError("stream line too long (refused)")
            yield line.decode("utf-8", errors="replace")
        if len(buf) > max_line:
            raise BackendError("stream line too long (refused)")
    for line in _split_lines(buf, final=True):
        yield line.decode("utf-8", errors="replace")
    if buf:
        yield bytes(buf).decode("utf-8", errors="replace")
