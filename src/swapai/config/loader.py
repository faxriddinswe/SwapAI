"""User config loading (NFR-09).

Only the USER config file is ever read (platformdirs config dir, or an explicit path
given by the caller). Project-level files are deliberately NOT read: a cloned repo
must not be able to relax security settings (ADR-0008, security.md).
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from pathlib import Path

import platformdirs
from pydantic import ValidationError

from swapai.config.models import SwapAIConfig
from swapai.core.errors import SwapAIError
from swapai.security.redact import get_default_redactor


class ConfigLoadError(SwapAIError):
    """The config file could not be read or is invalid. Message is user-facing."""


def default_config_path() -> Path:
    return platformdirs.user_config_path("swapai") / "config.toml"


def load_config(path: Path | None = None) -> SwapAIConfig:
    """Load and validate the user config. A missing file yields defaults."""
    cfg_path = path if path is not None else default_config_path()
    if not cfg_path.exists():
        return SwapAIConfig()
    try:
        raw = cfg_path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigLoadError(
            f"{cfg_path}: not valid TOML ({_safe(str(exc))}). Fix the syntax or delete the file."
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigLoadError(
            f"{cfg_path}: cannot read config ({type(exc).__name__}). "
            "Check that it is a readable UTF-8 file."
        ) from None
    try:
        return SwapAIConfig.model_validate(data)
    except ValidationError as exc:
        problems = []
        for err in exc.errors(include_input=False, include_url=False):
            key = ".".join(str(p) for p in err["loc"]) or "<root>"
            problems.append(f"key '{_safe(key)}': {_safe(err['msg'])}")
        raise ConfigLoadError(
            f"{cfg_path}: invalid config. " + "; ".join(problems) + ". "
            "Edit the file to fix these keys (see `default_config_toml()` for an example)."
        ) from None


def unknown_backend_names(config: SwapAIConfig, registry_names: Iterable[str]) -> list[str]:
    """Configured backend names that are not registered (sorted), so the UI can warn."""
    known = set(registry_names)
    return sorted(name for name in config.backends if name not in known)


def display_name(name: str, limit: int = 40) -> str:
    """Redacted, truncated form of a config-supplied name, safe to show in the UI."""
    safe = _safe(name)
    return safe if len(safe) <= limit else safe[: limit - 3] + "..."


def _safe(text: str) -> str:
    return get_default_redactor().redact(text)


def default_config_toml() -> str:
    """A commented example config; loading it yields the defaults."""
    return """\
# SwapAI user configuration. Only this user-level file is read; project files
# cannot change these settings.
schema_version = 1

# [router]
# cooldown_seconds_if_no_reset = 3600.0
# max_transient_retries = 2
# backoff_base_seconds = 1.0
# backoff_cap_seconds = 30.0
# failure_window_seconds = 3600.0

# One entry per provider. Lower priority number is tried first.
# permission is one of: "read-only", "ask", "edit-restricted".
# [backends.example]
# enabled = true
# priority = 100
# permission = "ask"
"""
