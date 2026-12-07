"""Build ready-to-register API backends from provider presets (FR-10, FR-13).

Wires preset + OpenAICompatClient + default tools + secret presence check. The key value
is never read for availability beyond a truthiness check inside the provider, and is never
stored or logged here.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx

from swapai.backends.api.backend import ApiBackend
from swapai.backends.api.presets import PRESETS, ProviderPreset, build_client
from swapai.backends.base import Capabilities, PermissionLevel
from swapai.core.errors import BackendConfigError
from swapai.net.http import make_client
from swapai.security.secrets import SecretProvider
from swapai.tools import default_tools
from swapai.tools.base import Approver, Tool

_EDIT_TOOLS = frozenset({"write_file", "run_command"})


def _preset(preset_name: str) -> ProviderPreset:
    try:
        return PRESETS[preset_name]
    except KeyError:
        known = ", ".join(sorted(PRESETS))
        raise BackendConfigError(
            f"unknown API provider preset {preset_name!r} (known: {known})",
            backend=preset_name,
        ) from None


def build_http_client_for(
    preset_name: str, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """Policy-enforcing client restricted to the preset's allowed hosts."""
    return make_client(_preset(preset_name).allowed_hosts, transport=transport)


def build_api_backend(
    preset_name: str,
    *,
    model: str | None,
    secret_provider: SecretProvider,
    http_client: httpx.AsyncClient,
    approver_getter: Callable[[], Approver | None],
    permission: PermissionLevel = PermissionLevel.ASK,
    tools: list[Tool] | None = None,
    name: str | None = None,
) -> ApiBackend:
    preset = _preset(preset_name)
    if not (model or preset.default_model):
        raise BackendConfigError(
            f"{preset_name}: no model configured; set backends.{preset_name}.model "
            "in the SwapAI config (this provider has no default model)",
            backend=preset_name,
        )
    client = build_client(preset, model, secret_provider, http_client)
    chosen = list(tools) if tools is not None else default_tools()
    caps = Capabilities(
        code_edit=any(t.spec.name in _EDIT_TOOLS for t in chosen),
        tool_calling=True,
        streaming=True,
    )
    env_var = preset.key_env_var

    def has_key() -> bool:
        return bool(secret_provider.get(env_var))

    return ApiBackend(
        name or preset_name,
        client,
        chosen,
        has_key,
        caps,
        approver_getter,
        permission=permission,
    )
