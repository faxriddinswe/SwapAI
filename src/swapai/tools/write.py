"""write_file: atomic, path-guarded, approval-gated (FR-15, security.md sections 7 and 11.0).

Approval decision comes only from ``ctx`` (permission, allow_edits, approver); tool arguments
are never consulted for it. Writes prompt when: ASK without allow_edits; the file is
execution-bearing; or (relaxed modes) the extension is not an ordinary source/doc one
(``ORDINARY_EXTENSIONS`` in pathguard: py md txt rst json yaml yml toml html css js ts tsx jsx
rs go java c h cpp hpp cs rb php; shell scripts are deliberately NOT included).
Existing line endings (CRLF vs LF) and file mode are preserved.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from swapai.backends.base import PermissionLevel
from swapai.tools._util import ArgError, err, finish, get_bool, get_str
from swapai.tools.approval import describe_write, is_truncated, request_approval
from swapai.tools.base import ToolContext, ToolResult, ToolSpec
from swapai.tools.pathguard import (
    MAX_PATH_CHARS,
    ToolPathError,
    inspect_path,
    is_ordinary_source,
    real_root,
)

MAX_WRITE_BYTES = 1024 * 1024
MAX_OLD_BYTES = 2 * 1024 * 1024  # larger existing files get no diff
DEFAULT_MODE = 0o644


def match_line_endings(old: str, new: str) -> str:
    """Convert ``new`` to the dominant line ending of ``old`` (no change if ``old`` has none)."""
    crlf = old.count("\r\n")
    lf = old.count("\n") - crlf
    if crlf == 0 and lf == 0:
        return new
    unified = new.replace("\r\n", "\n")
    return unified.replace("\n", "\r\n") if crlf > lf else unified


def _atomic_write(target: Path, payload: bytes, mode: int) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".swapai-tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


class WriteFileTool:
    spec = ToolSpec(
        "write_file",
        "Create or overwrite a text file inside the project. May require user approval.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "maxLength": MAX_PATH_CHARS},
                "content": {"type": "string", "maxLength": MAX_WRITE_BYTES},
                "create_dirs": {"type": "boolean"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        mutating=True,
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.permission is PermissionLevel.READ_ONLY:
            return err("writes are disabled (read-only permission level)")
        try:
            path = get_str(args, "path", max_len=MAX_PATH_CHARS) or ""
            content = get_str(args, "content", max_len=MAX_WRITE_BYTES) or ""
            create_dirs = get_bool(args, "create_dirs")
            info = inspect_path(ctx.root, path)
        except (ArgError, ToolPathError) as e:
            return err(str(e))
        if "\x00" in content:
            return err("content contains NUL bytes")
        if info.protected:
            return err("writing to .git/ or .swapai/ is not allowed")
        if info.sensitive and not info.exec_bearing:
            return err("writing to a sensitive path is not allowed")
        target = info.resolved
        old: str | None = None
        mode = DEFAULT_MODE
        try:
            st = target.lstat()
        except FileNotFoundError:
            st = None
        except OSError:
            return err("cannot access target")
        if st is not None:
            if not stat.S_ISREG(st.st_mode):
                return err("target is not a regular file")
            if st.st_nlink > 1:
                return err("target has multiple hard links; refusing")
            mode = stat.S_IMODE(st.st_mode)
            if st.st_size <= MAX_OLD_BYTES:
                old = target.read_bytes().decode("utf-8", errors="replace")
                content = match_line_endings(old, content)
            else:
                return err("existing file too large to overwrite safely")
        elif not target.parent.is_dir() and not create_dirs:
            return err("parent directory does not exist (set create_dirs)")
        try:
            payload = content.encode("utf-8")
        except UnicodeEncodeError:
            return err("content is not valid unicode (lone surrogate)")
        if len(payload) > MAX_WRITE_BYTES:
            return err(f"content exceeds {MAX_WRITE_BYTES} bytes")
        # Execution-bearing files always prompt (even with allow_edits / EDIT_RESTRICTED).
        prompting = ctx.permission is PermissionLevel.ASK and not ctx.allow_edits
        # Relaxed modes still prompt for anything but ordinary source/doc extensions.
        needs_approval = info.exec_bearing or prompting or not is_ordinary_source(info.rel)
        if needs_approval:
            req = describe_write(info.rel, old, content, executes=info.exec_bearing)
            if is_truncated(req):
                return err("diff too large to show in full for approval; split the write")
            if not await request_approval(ctx, req):
                return err("write not approved")
        try:
            if st is None and create_dirs:
                target.parent.mkdir(parents=True, exist_ok=True)
            # Re-verify right before use to narrow the TOCTOU window.
            again = inspect_path(ctx.root, path)
            if (
                again.resolved != target
                or again.protected
                or (again.sensitive and not again.exec_bearing)
            ):
                return err("path changed during write")
            if not target.parent.resolve().is_relative_to(real_root(ctx.root)):
                return err("path is outside the project root")
            _atomic_write(target, payload, mode)
        except ToolPathError as e:
            return err(str(e))
        except OSError:
            return err("write failed")
        return finish(
            f"wrote {len(payload)} bytes ({len(content.splitlines())} lines) to {info.rel}"
        )
