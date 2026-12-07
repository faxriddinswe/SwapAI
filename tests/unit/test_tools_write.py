from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from swapai.backends.base import PermissionLevel
from swapai.tools import ToolContext
from swapai.tools.base import ApprovalRequest
from swapai.tools.write import WriteFileTool, match_line_endings

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX semantics")


class Recorder:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.requests: list[ApprovalRequest] = []

    async def __call__(self, req: ApprovalRequest) -> bool:
        self.requests.append(req)
        return self.answer


def make(
    tmp_path: Path, perm: PermissionLevel = PermissionLevel.EDIT_RESTRICTED, **kw: object
) -> ToolContext:
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    return ToolContext(root, perm, **kw)  # type: ignore[arg-type]


async def test_write_new_and_overwrite(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    r = await WriteFileTool().run({"path": "a.txt", "content": "hi\n"}, ctx)
    assert not r.is_error and (ctx.root / "a.txt").read_text() == "hi\n"
    await WriteFileTool().run({"path": "a.txt", "content": "bye\n"}, ctx)
    assert (ctx.root / "a.txt").read_text() == "bye\n"
    assert [p.name for p in ctx.root.iterdir()] == ["a.txt"]  # no temp leftovers


async def test_crlf_and_lf_preserved(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    (ctx.root / "w.txt").write_bytes(b"a\r\nb\r\n")
    await WriteFileTool().run({"path": "w.txt", "content": "x\ny\nz\n"}, ctx)
    assert (ctx.root / "w.txt").read_bytes() == b"x\r\ny\r\nz\r\n"
    (ctx.root / "u.txt").write_bytes(b"a\nb\n")
    await WriteFileTool().run({"path": "u.txt", "content": "x\r\ny\r\n"}, ctx)
    assert (ctx.root / "u.txt").read_bytes() == b"x\ny\n"
    assert match_line_endings("single", "a\r\nb") == "a\r\nb"


@posix_only
async def test_mode_preserved(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    f = ctx.root / "run.py"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    await WriteFileTool().run({"path": "run.py", "content": "#!/bin/sh\necho\n"}, ctx)
    assert stat.S_IMODE(f.stat().st_mode) == 0o755


async def test_create_dirs(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    assert (await WriteFileTool().run({"path": "d/e/f.txt", "content": "x"}, ctx)).is_error
    assert not (ctx.root / "d").exists()
    r = await WriteFileTool().run({"path": "d/e/f.txt", "content": "x", "create_dirs": True}, ctx)
    assert not r.is_error and (ctx.root / "d/e/f.txt").read_text() == "x"


@pytest.mark.parametrize(
    "path", [".git/hooks/pre-commit", ".swapai/x.db", "sub/.git/config", ".env", "k.pem", "id_rsa"]
)
async def test_protected_targets_denied(tmp_path: Path, path: str) -> None:
    ctx = make(tmp_path)
    r = await WriteFileTool().run({"path": path, "content": "x", "create_dirs": True}, ctx)
    assert r.is_error and not (ctx.root / path).exists()


@pytest.mark.parametrize("path", ["../x", "/etc/swapai_x", "a/../../x", "", "n\x00", "p" * 3000])
async def test_traversal_denied(tmp_path: Path, path: str) -> None:
    ctx = make(tmp_path)
    assert (await WriteFileTool().run({"path": path, "content": "x"}, ctx)).is_error
    assert not (tmp_path / "x").exists()


@posix_only
async def test_symlink_writes(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("orig")
    (ctx.root / "flink").symlink_to(outside / "f")
    (ctx.root / "dlink").symlink_to(outside)
    for p in ("flink", "dlink/new", "dlink/f"):
        assert (await WriteFileTool().run({"path": p, "content": "pwn"}, ctx)).is_error
    assert (outside / "f").read_text() == "orig" and not (outside / "new").exists()
    (ctx.root / "real.txt").write_text("a")
    (ctx.root / "inlink").symlink_to(ctx.root / "real.txt")
    assert not (await WriteFileTool().run({"path": "inlink", "content": "b"}, ctx)).is_error
    assert (ctx.root / "real.txt").read_text() == "b"
    (ctx.root / ".git").mkdir()
    (ctx.root / "gl").symlink_to(ctx.root / ".git" / "HEAD")
    assert (await WriteFileTool().run({"path": "gl", "content": "x"}, ctx)).is_error


@posix_only
async def test_hardlink_and_special(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    (ctx.root / "a.txt").write_text("x")
    os.link(ctx.root / "a.txt", ctx.root / "b.txt")
    r = await WriteFileTool().run({"path": "b.txt", "content": "y"}, ctx)
    assert r.is_error and "hard links" in r.text
    (ctx.root / "dir").mkdir()
    assert (await WriteFileTool().run({"path": "dir", "content": "y"}, ctx)).is_error


async def test_validation(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    t = WriteFileTool()
    assert (await t.run({"path": "a.txt"}, ctx)).is_error
    assert (await t.run({"path": "a.txt", "content": 5}, ctx)).is_error
    assert (await t.run({"path": "a.txt", "content": "x", "create_dirs": "y"}, ctx)).is_error
    assert (await t.run({"path": "a.txt", "content": "a\x00b"}, ctx)).is_error
    assert (await t.run({"path": "a.txt", "content": "x" * (1024 * 1024 + 1)}, ctx)).is_error
    big = "é" * 600_000  # < 1 MiB chars but > 1 MiB bytes
    assert (await t.run({"path": "a.txt", "content": big}, ctx)).is_error


async def test_read_only_refuses(tmp_path: Path) -> None:
    ctx = make(tmp_path, PermissionLevel.READ_ONLY, allow_edits=True, approver=Recorder(True))
    assert (await WriteFileTool().run({"path": "a.txt", "content": "x"}, ctx)).is_error
    assert not (ctx.root / "a.txt").exists()


async def test_ask_flows(tmp_path: Path) -> None:
    yes, no = Recorder(True), Recorder(False)
    ctx = make(tmp_path, PermissionLevel.ASK, approver=yes)
    (ctx.root / "f.txt").write_text("old\n")
    r = await WriteFileTool().run({"path": "f.txt", "content": "new\n"}, ctx)
    assert not r.is_error and (ctx.root / "f.txt").read_text() == "new\n"
    assert "-old" in yes.requests[0].detail and "+new" in yes.requests[0].detail
    ctx.approver = no
    assert (await WriteFileTool().run({"path": "f.txt", "content": "z\n"}, ctx)).is_error
    assert (ctx.root / "f.txt").read_text() == "new\n"
    ctx.approver = None
    assert (await WriteFileTool().run({"path": "f.txt", "content": "z\n"}, ctx)).is_error
    assert (ctx.root / "f.txt").read_text() == "new\n"


async def test_allow_edits_and_edit_restricted_skip_prompt(tmp_path: Path) -> None:
    no = Recorder(False)
    ctx = make(tmp_path, PermissionLevel.ASK, approver=no, allow_edits=True)
    assert not (await WriteFileTool().run({"path": "f.txt", "content": "1"}, ctx)).is_error
    ctx2 = make(tmp_path, PermissionLevel.EDIT_RESTRICTED, approver=no)
    assert not (await WriteFileTool().run({"path": "g.txt", "content": "1"}, ctx2)).is_error
    assert no.requests == []


async def test_smuggled_args_cannot_approve(tmp_path: Path) -> None:
    ctx = make(tmp_path, PermissionLevel.ASK)
    args = {"path": "f.txt", "content": "x", "allow_edits": True, "approved": True,
            "permission": "edit-restricted"}  # fmt: skip
    assert (await WriteFileTool().run(args, ctx)).is_error
    assert not (ctx.root / "f.txt").exists()
    assert ctx.allow_edits is False and ctx.permission is PermissionLevel.ASK


async def test_atomic_failure_cleans_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make(tmp_path)

    def boom(*a: object, **k: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    r = await WriteFileTool().run({"path": "f.txt", "content": "x"}, ctx)
    assert r.is_error and list(ctx.root.iterdir()) == []


async def test_existing_too_large(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    (ctx.root / "big.txt").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    assert (await WriteFileTool().run({"path": "big.txt", "content": "y"}, ctx)).is_error


EXEC_PATHS = [
    ".envrc", ".gitattributes", ".gitmodules", ".pre-commit-config.yaml", ".husky/pre-commit",
    ".vscode/tasks.json", ".vscode/settings.json", "Makefile", "package.json", "pyproject.toml",
    "setup.py", "tox.ini", "noxfile.py", "sub/conftest.py", ".github/workflows/ci.yml",
]  # fmt: skip


@pytest.mark.parametrize("path", EXEC_PATHS)
@pytest.mark.parametrize("perm", [PermissionLevel.EDIT_RESTRICTED, PermissionLevel.ASK])
async def test_exec_bearing_always_prompts(
    tmp_path: Path, path: str, perm: PermissionLevel
) -> None:
    rec = Recorder(False)
    ctx = make(tmp_path, perm, approver=rec, allow_edits=True)
    args = {"path": path, "content": "x\n", "create_dirs": True}
    assert (await WriteFileTool().run(args, ctx)).is_error  # denied by user
    assert not (ctx.root / path).exists()
    assert len(rec.requests) == 1
    assert "executes on next command/commit" in rec.requests[0].summary
    ctx.approver = None
    assert (await WriteFileTool().run(args, ctx)).is_error  # no approver -> denied
    ctx.approver = Recorder(True)
    assert not (await WriteFileTool().run(args, ctx)).is_error
    assert (ctx.root / path).read_text() == "x\n"


async def test_git_hooks_still_refused(tmp_path: Path) -> None:
    ctx = make(tmp_path, approver=Recorder(True))
    assert (
        await WriteFileTool().run({"path": ".git/hooks/pre-commit", "content": "x"}, ctx)
    ).is_error


@pytest.mark.parametrize("path", [".pgpass", ".git-credentials", ".htpasswd", "credentials.json",
                                  "a.p12", "a.pfx", "a.jks", "a.keystore", "token.json",
                                  "service-account-1.json", ".ssh/x", ".aws/x", ".gnupg/x",
                                  ".docker/x", ".kube/x"])  # fmt: skip
async def test_new_sensitive_writes_refused(tmp_path: Path, path: str) -> None:
    ctx = make(tmp_path, approver=Recorder(True))
    r = await WriteFileTool().run({"path": path, "content": "x", "create_dirs": True}, ctx)
    assert r.is_error and not (ctx.root / path).exists()


async def test_large_diff_refused_when_prompting(tmp_path: Path) -> None:
    big = "line\n" * 5000
    rec = Recorder(True)
    ctx = make(tmp_path, PermissionLevel.ASK, approver=rec)
    r = await WriteFileTool().run({"path": "big.txt", "content": big}, ctx)
    assert r.is_error and "too large" in r.text and rec.requests == []
    ctx.permission = PermissionLevel.EDIT_RESTRICTED  # no prompt shown: allowed
    assert not (await WriteFileTool().run({"path": "big.txt", "content": big}, ctx)).is_error
    r = await WriteFileTool().run({"path": "Makefile", "content": big}, ctx)  # prompts: refused
    assert r.is_error and rec.requests == []


def test_spec_mutating() -> None:
    assert WriteFileTool.spec.mutating is True


MORE_EXEC = [
    "venv/lib/python3/site-packages/x.py", ".venv/bin/tool.py", "x.pth", "sitecustomize.py",
    "usercustomize.py", "setup.cfg", "pytest.ini", ".pylintrc", "mypy.ini", ".coveragerc",
    "vite.config.js", "a.config.ts", "b.config.cjs", "c.config.mjs", "gulpfile.js",
    ".pnpmfile.cjs", ".yarnrc.yml", ".npmrc", "justfile", "Taskfile.yml", "Rakefile",
    "build.rs", "Cargo.toml", ".cargo/config.toml", "build.gradle", "pom.xml",
    "CMakeLists.txt", ".mise.toml", ".tool-versions", ".devcontainer/devcontainer.json",
    ".vscode/launch.json", ".githooks/pre-push", "Dockerfile", "docker-compose.yml",
    "compose.prod.yaml",
]  # fmt: skip


@pytest.mark.parametrize("path", MORE_EXEC)
async def test_more_exec_bearing_prompt_even_relaxed(tmp_path: Path, path: str) -> None:
    rec = Recorder(False)
    ctx = make(tmp_path, PermissionLevel.EDIT_RESTRICTED, approver=rec, allow_edits=True)
    r = await WriteFileTool().run({"path": path, "content": "x\n", "create_dirs": True}, ctx)
    assert r.is_error and len(rec.requests) == 1, path


@pytest.mark.parametrize("path", ["run.sh", "noext", "a.exe", "x.PY.bak"])
async def test_non_source_extension_prompts_in_edit_restricted(tmp_path: Path, path: str) -> None:
    rec = Recorder(False)
    ctx = make(tmp_path, PermissionLevel.EDIT_RESTRICTED, approver=rec)
    assert (await WriteFileTool().run({"path": path, "content": "x"}, ctx)).is_error
    assert len(rec.requests) == 1 and not (ctx.root / path).exists()
    ctx.approver = None
    assert (await WriteFileTool().run({"path": path, "content": "x"}, ctx)).is_error


@pytest.mark.parametrize("path", ["a.py", "README.MD", "src/x.ts", "d/e.rs", "t.yaml"])
async def test_ordinary_extension_no_prompt(tmp_path: Path, path: str) -> None:
    rec = Recorder(False)
    ctx = make(tmp_path, PermissionLevel.EDIT_RESTRICTED, approver=rec)
    r = await WriteFileTool().run({"path": path, "content": "x", "create_dirs": True}, ctx)
    assert not r.is_error and rec.requests == []


async def test_lone_surrogate_content_is_error(tmp_path: Path) -> None:
    ctx = make(tmp_path)
    r = await WriteFileTool().run({"path": "a.txt", "content": "bad\ud800"}, ctx)
    assert r.is_error and not (ctx.root / "a.txt").exists()
