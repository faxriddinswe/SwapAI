import os
import stat
from pathlib import Path

import pytest

from swapai.core.paths import PathSecurityError, ProjectPaths, is_private, user_dirs


def test_layout(tmp_path: Path) -> None:
    p = ProjectPaths(tmp_path)
    root = tmp_path.resolve()
    assert p.swapai_dir == root / ".swapai"
    assert p.db_path == root / ".swapai" / "swapai.db"
    assert p.handoff_path == root / ".swapai" / "HANDOFF.md"
    assert p.logs_dir == root / ".swapai" / "logs"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_ensure_creates_private_dir(tmp_path: Path) -> None:
    p = ProjectPaths(tmp_path)
    p.ensure()
    assert stat.S_IMODE(p.swapai_dir.stat().st_mode) == 0o700
    assert is_private(p.swapai_dir)
    assert p.logs_dir.is_dir()


def test_gitignore_created_and_idempotent(tmp_path: Path) -> None:
    p = ProjectPaths(tmp_path)
    p.ensure()
    p.ensure()
    assert (tmp_path / ".gitignore").read_text() == ".swapai/\n"


def test_gitignore_append_preserves_lf(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b"node_modules/\n*.pyc")
    ProjectPaths(tmp_path).ensure()
    assert (tmp_path / ".gitignore").read_bytes() == b"node_modules/\n*.pyc\n.swapai/\n"


def test_gitignore_crlf_preserved(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b"a\r\nb\r\n")
    p = ProjectPaths(tmp_path)
    p.ensure()
    p.ensure()
    assert (tmp_path / ".gitignore").read_bytes() == b"a\r\nb\r\n.swapai/\r\n"


def test_gitignore_crlf_no_trailing_newline(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b"a\r\nb")
    ProjectPaths(tmp_path).ensure()
    assert (tmp_path / ".gitignore").read_bytes() == b"a\r\nb\r\n.swapai/\r\n"


@pytest.mark.parametrize("existing", [".swapai", ".swapai/", "/.swapai/", "  .swapai/  "])
def test_gitignore_existing_entry_untouched(tmp_path: Path, existing: str) -> None:
    content = f"x\n{existing}\ny\n".encode()
    (tmp_path / ".gitignore").write_bytes(content)
    ProjectPaths(tmp_path).ensure()
    assert (tmp_path / ".gitignore").read_bytes() == content


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_symlink_escape_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".swapai").symlink_to(outside)
    with pytest.raises(PathSecurityError):
        ProjectPaths(project).ensure()


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_symlink_inside_root_also_refused(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / ".swapai").symlink_to(tmp_path / "real")
    with pytest.raises(PathSecurityError):
        ProjectPaths(tmp_path).ensure()


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_symlinked_logs_and_db_refused(tmp_path: Path) -> None:
    p = ProjectPaths(tmp_path)
    p.ensure()
    p.logs_dir.rmdir()
    (tmp_path / "elsewhere").mkdir()
    p.logs_dir.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(PathSecurityError):
        p.ensure()
    p.logs_dir.unlink()
    p.db_path.symlink_to(tmp_path / "x.db")
    with pytest.raises(PathSecurityError, match="symlink"):
        p.ensure()


def test_gitignore_is_directory(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").mkdir()
    with pytest.raises(PathSecurityError, match="directory"):
        ProjectPaths(tmp_path).ensure()


def test_gitignore_bom_first_line(tmp_path: Path) -> None:
    content = b"\xef\xbb\xbf.swapai/\nother\n"
    (tmp_path / ".gitignore").write_bytes(content)
    ProjectPaths(tmp_path).ensure()
    assert (tmp_path / ".gitignore").read_bytes() == content


def test_gitignore_atomic_no_temp_left_and_mode_kept(tmp_path: Path) -> None:
    gi = tmp_path / ".gitignore"
    gi.write_text("a\n")
    if os.name == "posix":
        gi.chmod(0o640)
    ProjectPaths(tmp_path).ensure()
    assert gi.read_text() == "a\n.swapai/\n"
    assert [f.name for f in tmp_path.iterdir() if f.name.startswith(".gitignore.")] == []
    if os.name == "posix":
        assert stat.S_IMODE(gi.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_gitignore_symlink_escape_refused(tmp_path: Path) -> None:
    outside = tmp_path / "o.txt"
    outside.write_text("")
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".gitignore").symlink_to(outside)
    with pytest.raises(PathSecurityError):
        ProjectPaths(project).ensure()
    assert outside.read_text() == ""


def test_swapai_is_file_refused(tmp_path: Path) -> None:
    (tmp_path / ".swapai").write_text("x")
    with pytest.raises(PathSecurityError):
        ProjectPaths(tmp_path).ensure()


def test_user_dirs() -> None:
    d = user_dirs()
    assert d.config_dir.name == "swapai"
    assert d.data_dir.name == "swapai"
