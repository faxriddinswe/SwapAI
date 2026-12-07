from __future__ import annotations

import pytest

from swapai.backends.base import Backend
from swapai.backends.registry import BackendRegistry
from tests.fakes.fake_backend import FakeBackend


def test_register_get_names_all() -> None:
    r = BackendRegistry()
    b, a = FakeBackend("b"), FakeBackend("a")
    r.register(b)
    r.register(a)
    assert r.names() == ["a", "b"]
    assert r.get("a") is a
    assert r.all() == [a, b]
    assert isinstance(r.get("a"), Backend)


def test_duplicate_rejected() -> None:
    r = BackendRegistry()
    r.register(FakeBackend("a"))
    with pytest.raises(ValueError, match="already registered"):
        r.register(FakeBackend("a"))


def test_non_backend_rejected_and_unknown() -> None:
    r = BackendRegistry()
    with pytest.raises(TypeError):
        r.register(object())  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        r.get("nope")
