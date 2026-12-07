"""Project and user directory layout (FR-50, FR-51, security.md section 13)."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import platformdirs

from swapai.core.errors import SwapAIError

APP_NAME = "swapai"
GITIGNORE_ENTRY = ".swapai/"
_IGNORE_FORMS = frozenset({".swapai", ".swapai/", "/.swapai", "/.swapai/"})


class PathSecurityError(SwapAIError):
    """A storage path is unsafe (symlink escape, wrong owner)."""


@dataclass(frozen=True)
class UserDirs:
    config_dir: Path
    data_dir: Path


def user_dirs() -> UserDirs:
    return UserDirs(
        config_dir=platformdirs.user_config_path(APP_NAME),
        data_dir=platformdirs.user_data_path(APP_NAME),
    )


class ProjectPaths:
    """Locations under ``<root>/.swapai``. Contents are untrusted (ADR-0002)."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.swapai_dir = self.root / ".swapai"

    @property
    def db_path(self) -> Path:
        return self.swapai_dir / "swapai.db"

    @property
    def handoff_path(self) -> Path:
        return self.swapai_dir / "HANDOFF.md"

    @property
    def logs_dir(self) -> Path:
        return self.swapai_dir / "logs"

    def ensure(self) -> None:
        """Create ``.swapai`` safely and make sure it is gitignored."""
        self._safe_mkdir(self.swapai_dir)
        self._safe_mkdir(self.logs_dir)
        if self.db_path.is_symlink():
            raise PathSecurityError(".swapai/swapai.db is a symlink; refusing to use it.")
        self._ensure_gitignore()

    def _safe_mkdir(self, d: Path) -> None:
        """Create a private directory, refusing symlinks and foreign owners (lstat based)."""
        self._check_dir(d)
        with contextlib.suppress(FileExistsError):
            os.mkdir(d, 0o700)
        self._check_dir(d)  # re-check after creation to narrow the TOCTOU window
        if os.name == "posix":
            d.chmod(0o700)

    @staticmethod
    def _check_dir(d: Path) -> None:
        try:
            st = d.lstat()
        except FileNotFoundError:
            return
        name = d.name
        if stat.S_ISLNK(st.st_mode):
            raise PathSecurityError(f"{name} is a symlink; refusing to use it.")
        if not stat.S_ISDIR(st.st_mode):
            raise PathSecurityError(f"{name} exists but is not a directory.")
        if sys.platform != "win32" and st.st_uid != os.getuid():
            raise PathSecurityError(f"{name} is not owned by the current user.")

    def _ensure_gitignore(self) -> None:
        gi = self.root / ".gitignore"
        if gi.is_symlink() and not gi.resolve().is_relative_to(self.root):
            raise PathSecurityError(".gitignore is a symlink pointing outside the project.")
        if gi.is_dir():
            raise PathSecurityError(".gitignore is a directory; remove it or add .swapai/ by hand.")
        target = gi.resolve()
        data = target.read_bytes() if target.exists() else b""
        text = data.decode("utf-8", errors="surrogateescape")
        if any(line.strip().lstrip("\ufeff") in _IGNORE_FORMS for line in text.splitlines()):
            return
        eol = "\r\n" if "\r\n" in text else "\n"
        if text and not text.endswith(("\n", "\r")):
            text += eol
        text += GITIGNORE_ENTRY + eol
        _atomic_write(target, text.encode("utf-8", errors="surrogateescape"))


def _atomic_write(target: Path, payload: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".gitignore.")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        if target.exists():
            shutil.copymode(target, tmp)
        else:
            tmp.chmod(0o644)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def is_private(path: Path) -> bool:
    """True if ``path`` has no group/other permission bits (POSIX only)."""
    return not (path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))
