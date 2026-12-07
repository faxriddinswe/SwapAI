"""Provider presets for OpenAI-compatible API backends (FR-13).

VERIFIED (real calls, 2026-12-07, docs/known-limitations.md 2.1):
  gemini-api: chat endpoint path, Bearer auth, non-stream/stream/tool-call shapes,
    array-shaped errors, 404 for retired models, 400 INVALID_ARGUMENT for bad keys.
  groq: base URL; keyless request gives 401 invalid_api_key.
  openrouter: base URL; GET /models is public.
UNVERIFIED: every 429 shape and Retry-After for all three; Groq/OpenRouter success,
  streaming and tool-call shapes (OpenAI-compatible assumed); streamed tool-call
  fragments for any provider; whether Gemini thought signatures must be echoed back.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from swapai.backends.api.openai_compat import OpenAICompatClient
from swapai.core.errors import BackendConfigError
from swapai.security.secrets import SecretProvider


@dataclass(frozen=True)
class ProviderPreset:
    name: str
    base_url: str
    default_model: str | None
    key_env_var: str
    allowed_hosts: frozenset[str]
    verified: bool  # True only if the success path was verified with a real call


PRESETS: dict[str, ProviderPreset] = {
    "gemini-api": ProviderPreset(
        name="gemini-api",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        default_model="gemini-3.5-flash-lite",
        key_env_var="GEMINI_API_KEY",
        allowed_hosts=frozenset({"generativelanguage.googleapis.com"}),
        verified=True,
    ),
    "groq": ProviderPreset(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        default_model=None,
        key_env_var="GROQ_API_KEY",
        allowed_hosts=frozenset({"api.groq.com"}),
        verified=False,
    ),
    "openrouter": ProviderPreset(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        default_model=None,
        key_env_var="OPENROUTER_API_KEY",
        allowed_hosts=frozenset({"openrouter.ai"}),
        verified=False,
    ),
}


def build_client(
    preset: ProviderPreset,
    model: str | None,
    secret_provider: SecretProvider,
    http_client: httpx.AsyncClient,
) -> OpenAICompatClient:
    """Create the chat client. ``model`` overrides the preset default."""
    chosen = model or preset.default_model
    if not chosen:
        raise BackendConfigError(
            f"{preset.name}: no model configured (this provider has no default model)",
            backend=preset.name,
        )

    def getter() -> str | None:
        return secret_provider.get(preset.key_env_var)

    return OpenAICompatClient(
        base_url=preset.base_url,
        model=chosen,
        api_key_getter=getter,
        backend_name=preset.name,
        client=http_client,
        key_env_var=preset.key_env_var,
    )


__all__ = ["PRESETS", "ProviderPreset", "build_client"]
