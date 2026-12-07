"""Backend registry. Built-in backends register explicitly."""

from __future__ import annotations

from swapai.backends.base import Backend


class BackendRegistry:
    def __init__(self) -> None:
        self._backends: dict[str, Backend] = {}

    def register(self, backend: Backend) -> None:
        if not isinstance(backend, Backend):
            raise TypeError(f"{type(backend).__name__} does not implement Backend")
        if backend.name in self._backends:
            raise ValueError(f"backend already registered: {backend.name}")
        self._backends[backend.name] = backend

    def get(self, name: str) -> Backend:
        try:
            return self._backends[name]
        except KeyError:
            raise KeyError(f"unknown backend: {name}") from None

    def names(self) -> list[str]:
        return sorted(self._backends)

    def all(self) -> list[Backend]:
        return [self._backends[n] for n in self.names()]

    # EXTENSION POINT: third-party plugin discovery via entry points
    # (importlib.metadata.entry_points) is out of scope for now. A future
    # `load_plugins()` should call `register()` for each discovered backend.
