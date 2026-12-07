"""Secret lookup (ADR-0005, security.md section 6).

Order is environment variable, then OS keychain. The keychain step is Phase 7 and is
NOT implemented: see ``KEYCHAIN EXTENSION POINT`` below. No plaintext file fallback
exists. Every secret handed out is registered with the default redactor. Values are
never logged and never appear in ``repr``.
"""

from __future__ import annotations

import os
from typing import Protocol, runtime_checkable

from swapai.security.redact import get_default_redactor


@runtime_checkable
class SecretProvider(Protocol):
    def get(self, name: str) -> str | None: ...


class EnvSecretProvider:
    """Reads secrets from ``os.environ`` (empty values count as missing)."""

    def get(self, name: str) -> str | None:
        value = os.environ.get(name)
        if not value:
            return None
        get_default_redactor().register_secret(value)
        return value

    def __repr__(self) -> str:
        return "EnvSecretProvider()"


# KEYCHAIN EXTENSION POINT (Phase 7): a provider that tries EnvSecretProvider first and
# then the OS keychain (keyring) should be returned from get_secret_provider(). It must
# also register values with the default redactor. Deliberately not imported here.


def get_secret_provider() -> SecretProvider:
    """Default provider (environment only until Phase 7)."""
    return EnvSecretProvider()
