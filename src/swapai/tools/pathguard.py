"""Path confinement for file tools (security.md section 7).

Tool arguments are hostile model output. ``inspect_path`` resolves a user path against the
project root, rejects anything that leaves it (``..``, absolute paths, symlinks, Windows
prefixes) and classifies the result (sensitive / protected).

UNVERIFIED on Windows: junction handling, 8.3 short names, ``\\\\?\\`` normalisation and
case-insensitivity were designed from documentation only. Colons (ADS), UNC/device prefixes
and drive-relative paths are rejected lexically, which does not depend on those behaviours.

Residual: hard links and bind mounts cannot be detected by path checks; races between the
check and the use are narrowed (``O_NOFOLLOW`` + fstat/stat comparison), not eliminated.
"""

from __future__ import annotations

import itertools
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_PATH_CHARS = 1024
PROTECTED_DIRS = frozenset({".git", ".swapai"})
_SENSITIVE_EXACT = frozenset(
    {
        ".npmrc",
        ".vault-token",
        ".bash_history",
        "kubeconfig",
        ".pypirc",
        ".netrc",
        ".pgpass",
        ".git-credentials",
        ".envrc",
        ".htpasswd",
        "token.json",
    }
)
_SENSITIVE_SUFFIX = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".tfvars", ".tfstate")
_SENSITIVE_PREFIX = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials", "secrets.")
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".docker", ".kube"})
# Files that run code on the next command/commit: writes always need explicit approval.
_EXEC_NAMES = frozenset(
    {".envrc", ".gitattributes", ".gitmodules", ".pre-commit-config.yaml", "makefile",
     "gnumakefile", "package.json", "pyproject.toml", "setup.py", "tox.ini", "noxfile.py",
     "conftest.py", "sitecustomize.py", "usercustomize.py", "setup.cfg", "pytest.ini",
     ".pylintrc", "mypy.ini", ".coveragerc", "gulpfile.js", ".pnpmfile.cjs", ".yarnrc.yml",
     ".npmrc", "justfile", "taskfile.yml", "rakefile", "build.rs", "cargo.toml", "pom.xml",
     "cmakelists.txt", ".mise.toml", ".tool-versions"}
)  # fmt: skip
_EXEC_PREFIX = ("dockerfile", "docker-compose", "build.gradle")
_EXEC_SUFFIX = (".pth", ".config.js", ".config.ts", ".config.cjs", ".config.mjs")
_EXEC_DIRS = frozenset(
    {".venv", "venv", "virtualenv", "site-packages", ".devcontainer", ".githooks", ".husky"}
)
_COMPOSE = re.compile(r"^compose.*\.y[a-z]*ml$")
# EDIT_RESTRICTED writes to anything else (unknown/no extension, scripts, ...) also prompt.
ORDINARY_EXTENSIONS = frozenset(
    {".py", ".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml", ".html", ".css", ".js",
     ".ts", ".tsx", ".jsx", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb",
     ".php"}
)  # fmt: skip
_RESERVED_WIN = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)


class ToolPathError(ValueError):
    """A tool path argument was rejected. Messages are short and never echo the input."""


@dataclass(frozen=True)
class PathInfo:
    resolved: Path  # fully resolved, inside the real root
    rel: str  # posix-style path relative to the root ("." for the root)
    sensitive: bool  # matches the credential deny list (reads need explicit approval)
    protected: bool  # inside .git/ or .swapai/ (never writable)
    exec_bearing: bool = False  # writes execute later (Makefile, workflows...): always approve


def real_root(root: Path) -> Path:
    return Path(os.path.realpath(root))


def _norm(p: Path) -> str:
    return os.path.normcase(str(p))


def _inside(path: Path, root: Path) -> bool:
    if sys.platform == "win32":
        return Path(_norm(path)).is_relative_to(Path(_norm(root)))
    return path.is_relative_to(root)


def _check_windows(user_path: str) -> None:
    if user_path.startswith(("\\\\", "//")):
        raise ToolPathError("UNC and device paths are not allowed")
    if ":" in user_path:
        raise ToolPathError("drive letters and ':' are not allowed")
    for part in re.split(r"[\\/]", user_path):
        if part and (
            _RESERVED_WIN.match(part) or (part != part.rstrip(" .") and part not in (".", ".."))
        ):
            raise ToolPathError("reserved or malformed name")


def is_sensitive_parts(parts: tuple[str, ...]) -> bool:
    if not parts:
        return False
    name = parts[-1].lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if name in _SENSITIVE_EXACT or name.endswith(_SENSITIVE_SUFFIX):
        return True
    if name.startswith(_SENSITIVE_PREFIX):
        return True
    if name.startswith("service-account") and name.endswith(".json"):
        return True
    if any(p.lower() in _SENSITIVE_DIRS for p in parts):
        return True
    low = [p.lower() for p in parts]
    if any(a == ".config" and b in {"gh", "gcloud"} for a, b in itertools.pairwise(low)):
        return True
    return name == "config" and len(parts) >= 2 and parts[-2].lower() == ".git"


def is_protected_parts(parts: tuple[str, ...]) -> bool:
    return any(p.lower() in PROTECTED_DIRS for p in parts)


def is_exec_bearing_parts(parts: tuple[str, ...]) -> bool:
    low = tuple(p.lower() for p in parts)
    if not low:
        return False
    name = low[-1]
    if name in _EXEC_NAMES or name.startswith(_EXEC_PREFIX) or name.endswith(_EXEC_SUFFIX):
        return True
    if _COMPOSE.match(name) or _EXEC_DIRS.intersection(low[:-1]):
        return True
    if (
        len(low) >= 2
        and low[-2] == ".vscode"
        and name in {"tasks.json", "settings.json", "launch.json"}
    ):
        return True
    pairs = list(itertools.pairwise(low))
    if (".cargo", "config.toml") in pairs:
        return True
    return (".github", "workflows") in pairs[:-1] or (".git", "hooks") in pairs[:-1]


def is_ordinary_source(rel: str) -> bool:
    return os.path.splitext(rel)[1].lower() in ORDINARY_EXTENSIONS


def relative_parts(root: Path, path: Path) -> tuple[str, ...]:
    try:
        return path.relative_to(root).parts
    except ValueError:
        return ()


def resolve_inside(root: Path, user_path: str) -> Path:
    """Resolve ``user_path`` against ``root``; raise ``ToolPathError`` unless it stays inside."""
    return _inspect(root, user_path).resolved


def inspect_path(root: Path, user_path: str) -> PathInfo:
    return _inspect(root, user_path)


def _inspect(root: Path, user_path: str) -> PathInfo:
    if not isinstance(user_path, str) or not user_path.strip():
        raise ToolPathError("empty path")
    if len(user_path) > MAX_PATH_CHARS:
        raise ToolPathError("path too long")
    if "\x00" in user_path:
        raise ToolPathError("NUL byte in path")
    if sys.platform == "win32":
        _check_windows(user_path)
    base = real_root(root)
    raw = Path(user_path)
    candidate = raw if raw.is_absolute() else base / raw
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        raise ToolPathError("path cannot be resolved") from None
    if not _inside(resolved, base):
        raise ToolPathError("path is outside the project root")
    lexical = Path(os.path.normpath(candidate))
    lex_parts = relative_parts(base, lexical) if _inside(lexical, base) else ()
    parts = relative_parts(base, resolved)
    rel = "/".join(parts) if parts else "."
    return PathInfo(
        resolved=resolved,
        rel=rel,
        sensitive=is_sensitive_parts(parts) or is_sensitive_parts(lex_parts),
        protected=is_protected_parts(parts) or is_protected_parts(lex_parts),
        exec_bearing=is_exec_bearing_parts(parts) or is_exec_bearing_parts(lex_parts),
    )


def open_for_read(info: PathInfo, root: Path) -> int:
    """Open a resolved regular file read-only and re-verify it; returns an fd (caller closes)."""
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY", "O_CLOEXEC"):
        flags |= getattr(os, name, 0)
    try:
        fd = os.open(info.resolved, flags)
    except OSError:
        raise ToolPathError("cannot open file") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ToolPathError("not a regular file")
        again = Path(info.resolved).resolve(strict=False)
        if not _inside(again, real_root(root)) or not os.path.samestat(st, os.stat(again)):
            raise ToolPathError("path changed during access")
    except BaseException:
        os.close(fd)
        raise
    return fd
