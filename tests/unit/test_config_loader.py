from pathlib import Path

import pytest

from swapai.backends.base import PermissionLevel
from swapai.config.loader import (
    ConfigLoadError,
    default_config_path,
    default_config_toml,
    display_name,
    load_config,
    unknown_backend_names,
)
from swapai.config.models import SwapAIConfig


def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    assert load_config(tmp_path / "nope.toml") == SwapAIConfig()


def test_default_path() -> None:
    assert default_config_path().name == "config.toml"
    assert default_config_path().parent.name == "swapai"


def test_valid_config(tmp_path: Path) -> None:
    p = write(
        tmp_path,
        "[router]\nmax_transient_retries = 4\n[backends.gemini]\npriority = 5\n"
        'permission = "read-only"\n',
    )
    cfg = load_config(p)
    assert cfg.router.max_transient_retries == 4
    assert cfg.backends["gemini"].priority == 5
    assert cfg.backends["gemini"].permission is PermissionLevel.READ_ONLY


def test_default_example_loads_to_defaults(tmp_path: Path) -> None:
    assert load_config(write(tmp_path, default_config_toml())) == SwapAIConfig()


def test_unknown_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigLoadError) as ei:
        load_config(write(tmp_path, "bogus = 1\n"))
    assert "bogus" in str(ei.value)
    assert "not permitted" in str(ei.value)


def test_unknown_nested_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigLoadError, match=r"router\.nope"):
        load_config(write(tmp_path, "[router]\nnope = 1\n"))


def test_wrong_type_does_not_echo_value(tmp_path: Path) -> None:
    secret = "sk-" + "Z" * 30
    with pytest.raises(ConfigLoadError) as ei:
        load_config(write(tmp_path, f'[router]\nmax_transient_retries = "{secret}"\n'))
    assert "router.max_transient_retries" in str(ei.value)
    assert secret not in str(ei.value)


def test_bad_enum(tmp_path: Path) -> None:
    with pytest.raises(ConfigLoadError, match=r"backends\.x\.permission"):
        load_config(write(tmp_path, '[backends.x]\npermission = "bypass"\n'))


def test_bad_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigLoadError, match="not valid TOML"):
        load_config(write(tmp_path, "[router\n"))


def test_bad_toml_no_secret_echo(tmp_path: Path) -> None:
    secret = "sk-" + "Y" * 30
    with pytest.raises(ConfigLoadError) as ei:
        load_config(write(tmp_path, f"key = {secret}\n"))
    assert secret not in str(ei.value)


def test_non_utf8(tmp_path: Path) -> None:
    p = tmp_path / "config.toml"
    p.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigLoadError, match="cannot read"):
        load_config(p)


def test_directory_path(tmp_path: Path) -> None:
    with pytest.raises(ConfigLoadError, match="cannot read"):
        load_config(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        "[router]\ncooldown_seconds_if_no_reset = inf\n",
        "[router]\nbackoff_base_seconds = nan\n",
        "[router]\nbackoff_base_seconds = 10.0\nbackoff_cap_seconds = 5.0\n",
        "schema_version = 2\n",
    ],
)
def test_model_constraints(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigLoadError):
        load_config(write(tmp_path, text))


def test_unknown_backend_names(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "[backends.zed]\n[backends.gemini]\n[backends.amp]\n"))
    assert unknown_backend_names(cfg, ["gemini"]) == ["amp", "zed"]
    assert unknown_backend_names(cfg, iter(["gemini", "zed", "amp"])) == []


def test_display_name_redacts_and_truncates() -> None:
    key = "sk-" + "a" * 30
    assert key not in display_name(key)
    assert display_name("gemini") == "gemini"
    assert len(display_name("x" * 100)) == 40
