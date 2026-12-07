from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from swapai.tools.pathguard import ToolPathError, inspect_path, open_for_read, resolve_inside

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    (r / "a.txt").write_text("hi")
    return r


@pytest.mark.parametrize(
    "bad", ["", "   ", "../x", "a/../../x", "/etc/passwd", "x\x00y", "a" * 5000]
)
def test_rejects(root: Path, bad: str) -> None:
    with pytest.raises(ToolPathError) as ei:
        resolve_inside(root, bad)
    assert len(str(ei.value)) < 80


def test_non_string_rejected(root: Path) -> None:
    with pytest.raises(ToolPathError):
        resolve_inside(root, 5)  # type: ignore[arg-type]


def test_ok_paths(root: Path) -> None:
    assert resolve_inside(root, "a.txt") == (root / "a.txt").resolve()
    if sys.platform == "win32":
        # Drive letters and ':' are refused on purpose (alternate data streams): use relative paths.
        with pytest.raises(ToolPathError):
            resolve_inside(root, str(root / "a.txt"))
    else:
        assert resolve_inside(root, str(root / "a.txt")) == (root / "a.txt").resolve()
    assert resolve_inside(root, "sub/../a.txt") == (root / "a.txt").resolve()
    assert resolve_inside(root, "new/dir/f.txt").name == "f.txt"
    assert inspect_path(root, ".").rel == "."


def test_prefix_sibling_not_inside(root: Path) -> None:
    evil = root.parent / "proj-evil"
    evil.mkdir()
    with pytest.raises(ToolPathError):
        resolve_inside(root, str(evil / "x"))


@posix_only
def test_symlinks(root: Path, tmp_path: Path) -> None:
    out_dir = tmp_path / "outside"
    out_dir.mkdir()
    (out_dir / "f").write_text("secret")
    (root / "dlink").symlink_to(out_dir)
    (root / "flink").symlink_to(out_dir / "f")
    (root / "ok").symlink_to(root / "a.txt")
    for p in ("dlink/f", "flink", "dlink/new"):
        with pytest.raises(ToolPathError):
            resolve_inside(root, p)
    assert resolve_inside(root, "ok") == (root / "a.txt").resolve()
    (root / "loop").symlink_to(root / "loop")
    with pytest.raises(ToolPathError):
        resolve_inside(root, "loop")


@pytest.mark.parametrize(
    ("name", "sensitive"),
    [(".env", True), (".env.local", True), ("k.pem", True), ("x.key", True), ("id_rsa", True),
     ("id_rsa.pub", True), (".npmrc", True), (".pypirc", True), (".netrc", True),
     (".git/config", True), ("a.tfvars", True), ("t.tfstate", True), (".vault-token", True),
     (".bash_history", True), ("kubeconfig", True), ("secrets.yaml", True),
     ("h/.config/gh/hosts.yml", True), (".config/gcloud/x", True),
     (".pgpass", True), (".git-credentials", True), (".envrc", True),
     (".htpasswd", True), ("credentials.json", True), ("a.p12", True), ("a.pfx", True),
     ("a.jks", True), ("a.keystore", True), ("token.json", True),
     ("service-account-x.json", True), (".ssh/known", True), ("d/.aws/c", True),
     (".gnupg/k", True), (".docker/c", True), (".kube/c", True), ("a.txt", False), ("env", False)],
)  # fmt: skip
def test_sensitive(root: Path, name: str, sensitive: bool) -> None:
    assert inspect_path(root, name).sensitive is sensitive


def test_protected(root: Path) -> None:
    assert inspect_path(root, ".git/HEAD").protected
    assert inspect_path(root, ".swapai/x/y").protected
    assert inspect_path(root, "sub/.GIT/x").protected
    assert not inspect_path(root, "src/x").protected


@posix_only
def test_symlink_to_protected_detected(root: Path) -> None:
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("x")
    (root / "innocent").symlink_to(root / ".git" / "config")
    info = inspect_path(root, "innocent")
    assert info.protected
    assert info.sensitive


@posix_only
def test_open_for_read_rejects_non_regular_and_swap(root: Path, tmp_path: Path) -> None:
    info = inspect_path(root, "a.txt")
    os.close(open_for_read(info, root))
    if sys.platform == "win32":
        pytest.skip("no fifo")
    os.mkfifo(root / "fifo")
    with pytest.raises(ToolPathError):
        open_for_read(inspect_path(root, "fifo"), root)
    (root / "gone").write_text("x")
    swapped = inspect_path(root, "gone")
    (root / "gone").unlink()
    (root / "gone").symlink_to(root / "a.txt")
    with pytest.raises(ToolPathError):
        open_for_read(swapped, root)
    with pytest.raises(ToolPathError):
        open_for_read(inspect_path(root, "missing"), root)


def test_windows_checks(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import swapai.tools.pathguard as pg

    monkeypatch.setattr(sys, "platform", "win32")
    for bad in (
        "\\\\server\\share",
        "C:foo",
        "a.txt:stream",
        "//x/y",
        "CON",
        "dir/nul.txt",
        "trail. ",
    ):
        with pytest.raises(ToolPathError):
            pg._check_windows(bad)
    pg._check_windows("sub/ok.txt")


def test_exec_bearing(root: Path) -> None:
    assert inspect_path(root, "Makefile").exec_bearing
    assert inspect_path(root, ".github/workflows/x.yml").exec_bearing
    assert not inspect_path(root, ".github/CODEOWNERS").exec_bearing
    assert not inspect_path(root, "src/app.py").exec_bearing
