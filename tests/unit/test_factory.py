from __future__ import annotations

import httpx
import pytest

from swapai.backends.api.factory import build_api_backend, build_http_client_for
from swapai.backends.base import Backend, BackendKind, HealthState, PermissionLevel
from swapai.core.errors import BackendConfigError
from swapai.net.http import NetworkPolicyError
from swapai.tools import ReadFileTool, default_tools


class Secrets:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get(self, name: str) -> str | None:
        return self.values.get(name)


def _build(preset: str, secrets: Secrets, **kw: object):  # type: ignore[no-untyped-def]
    http = build_http_client_for(
        preset, httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    )
    kw.setdefault("model", None)
    return build_api_backend(
        preset,
        secret_provider=secrets,
        http_client=http,
        approver_getter=lambda: None,
        **kw,  # type: ignore[arg-type]
    )


def test_availability_follows_key_presence() -> None:
    secrets = Secrets({})
    b = _build("gemini-api", secrets)
    assert isinstance(b, Backend) and b.kind is BackendKind.API
    assert b.name == "gemini-api"
    assert not b.is_available() and b.health().state is HealthState.DISABLED
    secrets.values["GEMINI_API_KEY"] = "k" * 20
    assert b.is_available() and b.health().state is HealthState.READY


def test_capabilities_depend_on_tools() -> None:
    full = _build("gemini-api", Secrets({}))
    assert full.capabilities.code_edit and full.capabilities.tool_calling
    ro = _build("gemini-api", Secrets({}), tools=[ReadFileTool()], name="ro")
    assert not ro.capabilities.code_edit and ro.capabilities.tool_calling
    assert ro.name == "ro"
    assert len(default_tools()) == 5


def test_unknown_preset() -> None:
    with pytest.raises(BackendConfigError, match="unknown API provider preset"):
        _build("nope", Secrets({}))
    with pytest.raises(BackendConfigError):
        build_http_client_for("nope")


def test_missing_model_names_config_key() -> None:
    with pytest.raises(BackendConfigError, match=r"backends\.groq\.model"):
        _build("groq", Secrets({}))
    assert _build("groq", Secrets({}), model="llama-x").name == "groq"


def test_permission_passthrough_and_http_client_hosts() -> None:
    assert _build("gemini-api", Secrets({}), permission=PermissionLevel.READ_ONLY)
    client = build_http_client_for("groq", httpx.MockTransport(lambda r: httpx.Response(200)))
    assert client.follow_redirects is False


async def test_http_client_rejects_other_hosts() -> None:
    client = build_http_client_for("groq", httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(NetworkPolicyError):
        await client.get("https://evil.example/x")
