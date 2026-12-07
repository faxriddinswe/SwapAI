from __future__ import annotations

import pytest

from swapai.security.redact import get_default_redactor
from swapai.security.secrets import EnvSecretProvider, SecretProvider, get_secret_provider


def test_env_provider_reads_and_registers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWAPAI_T_KEY", "zz-super-secret-value-123")
    p = get_secret_provider()
    assert isinstance(p, SecretProvider)
    assert p.get("SWAPAI_T_KEY") == "zz-super-secret-value-123"
    assert "zz-super-secret-value-123" not in get_default_redactor().redact(
        "leak zz-super-secret-value-123"
    )


def test_missing_and_empty_are_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWAPAI_T_NOPE", raising=False)
    monkeypatch.setenv("SWAPAI_T_EMPTY", "")
    p = EnvSecretProvider()
    assert p.get("SWAPAI_T_NOPE") is None
    assert p.get("SWAPAI_T_EMPTY") is None


def test_repr_has_no_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWAPAI_T_KEY2", "another-secret-value-456")
    p = EnvSecretProvider()
    p.get("SWAPAI_T_KEY2")
    assert "another-secret" not in repr(p)
