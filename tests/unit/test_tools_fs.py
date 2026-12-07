from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from swapai.security.redact import get_default_redactor
from swapai.tools import ToolContext, default_tools
from swapai.tools.base import ApprovalRequest
from swapai.tools.fs import ListDirTool, ReadFileTool, SearchTool

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks")


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    root = tmp_path / "proj"
    root.mkdir()
    return ToolContext(root)


async def test_read_basic_and_range(ctx: ToolContext) -> None:
    (ctx.root / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    r = await ReadFileTool().run({"path": "a.txt"}, ctx)
    assert not r.is_error
    assert r.text.startswith("[file: a.txt lines 1-3 of 3]")
    assert "one\r\ntwo\r\nthree\r\n" in r.text
    r = await ReadFileTool().run({"path": "a.txt", "start_line": 2, "end_line": 2}, ctx)
    assert "lines 2-2 of 3" in r.text and "two" in r.text and "one" not in r.text
    r = await ReadFileTool().run({"path": "a.txt", "start_line": 9}, ctx)
    assert r.is_error


async def test_read_errors(ctx: ToolContext) -> None:
    (ctx.root / "bin").write_bytes(b"ab\x00\x00cd")
    (ctx.root / "d").mkdir()
    tool = ReadFileTool()
    assert (await tool.run({"path": "bin"}, ctx)).is_error
    assert (await tool.run({"path": "../x"}, ctx)).is_error
    assert (await tool.run({"path": "missing"}, ctx)).is_error
    assert (await tool.run({"path": "d"}, ctx)).is_error
    assert (await tool.run({}, ctx)).is_error
    assert (await tool.run({"path": 3}, ctx)).is_error
    assert (await tool.run({"path": "x", "start_line": "1"}, ctx)).is_error
    assert (await tool.run({"path": "x", "start_line": True}, ctx)).is_error
    assert (await tool.run({"path": "x" * 5000}, ctx)).is_error


async def test_read_truncation(ctx: ToolContext) -> None:
    (ctx.root / "big.txt").write_text("x" * 99 + "\n" * 1 + ("y" * 99 + "\n") * 4000)
    r = await ReadFileTool().run({"path": "big.txt"}, ctx)
    assert "truncated" in r.text and "continue from line" in r.text
    assert len(r.text) < 270_000


async def test_read_huge_file_cut(ctx: ToolContext) -> None:
    (ctx.root / "huge.txt").write_bytes(b"a\n" * (3 * 1024 * 1024))
    r = await ReadFileTool().run({"path": "huge.txt", "start_line": 1, "end_line": 2}, ctx)
    assert "only the beginning" in r.text


async def test_read_redacts(ctx: ToolContext) -> None:
    secret = "zzSECRETVALUE123456789"  # noqa: S105
    get_default_redactor().register_secret(secret)
    (ctx.root / "c.txt").write_text(f"token is {secret}\napi_key=abcdefghijklmnop1234\n")
    r = await ReadFileTool().run({"path": "c.txt"}, ctx)
    assert secret not in r.text and "abcdefghijklmnop1234" not in r.text
    assert "[REDACTED]" in r.text


async def test_sensitive_read_needs_approval(ctx: ToolContext) -> None:
    (ctx.root / ".env").write_text("A=1\n")
    assert (await ReadFileTool().run({"path": ".env"}, ctx)).is_error
    seen: list[ApprovalRequest] = []

    async def yes(req: ApprovalRequest) -> bool:
        seen.append(req)
        return True

    ctx.approver = yes
    r = await ReadFileTool().run({"path": ".env"}, ctx)
    assert not r.is_error and "A=1" in r.text and seen


@posix_only
async def test_read_symlinks(ctx: ToolContext, tmp_path: Path) -> None:
    (tmp_path / "out.txt").write_text("secret")
    (ctx.root / "esc").symlink_to(tmp_path / "out.txt")
    (ctx.root / "in.txt").write_text("fine")
    (ctx.root / "ok").symlink_to(ctx.root / "in.txt")
    assert (await ReadFileTool().run({"path": "esc"}, ctx)).is_error
    assert "fine" in (await ReadFileTool().run({"path": "ok"}, ctx)).text


async def test_list_dir(ctx: ToolContext, tmp_path: Path) -> None:
    (ctx.root / "f.txt").write_text("abc")
    (ctx.root / "sub").mkdir()
    if sys.platform != "win32":
        (ctx.root / "esc").symlink_to(tmp_path)
        (ctx.root / "ok").symlink_to(ctx.root / "f.txt")
    r = await ListDirTool().run({}, ctx)
    assert "f.txt (3 bytes)" in r.text and "sub/" in r.text
    if sys.platform != "win32":
        assert "esc@ (symlink, outside project)" in r.text
        assert "ok@ (symlink)" in r.text
        assert str(tmp_path) not in r.text
        assert (await ListDirTool().run({"path": "esc"}, ctx)).is_error
    assert (await ListDirTool().run({"path": "f.txt"}, ctx)).is_error
    assert (await ListDirTool().run({"path": ".."}, ctx)).is_error


async def test_list_dir_cap(ctx: ToolContext) -> None:
    for i in range(520):
        (ctx.root / f"f{i:04}").write_text("")
    r = await ListDirTool().run({"path": "."}, ctx)
    assert "20 more entries" in r.text


async def test_search_basic(ctx: ToolContext) -> None:
    (ctx.root / "src").mkdir()
    (ctx.root / "src" / "a.py").write_text("def foo():\n    return 1\n")
    (ctx.root / "src" / "b.txt").write_text("foo bar\n")
    (ctx.root / ".env").write_text("foo=1\n")
    for skipped in (".git", "node_modules", ".venv", ".swapai"):
        (ctx.root / skipped).mkdir()
        (ctx.root / skipped / "x.txt").write_text("foo\n")
    (ctx.root / "bin").write_bytes(b"foo\x00")
    (ctx.root / "big.txt").write_text("foo" + "x" * 1_100_000)
    t = SearchTool()
    r = await t.run({"pattern": "foo"}, ctx)
    assert "src/a.py:1:" in r.text and "src/b.txt:1:" in r.text
    assert ".env" not in r.text and ".git" not in r.text and "node_modules" not in r.text
    assert "bin" not in r.text and "big.txt" not in r.text
    r = await t.run({"pattern": "foo", "glob": "*.py"}, ctx)
    assert "a.py" in r.text and "b.txt" not in r.text
    r = await t.run({"pattern": r"def \w+", "regex": True, "path": "src"}, ctx)
    assert "a.py:1" in r.text
    r = await t.run({"pattern": "f.o"}, ctx)  # literal by default
    assert "0 match" in r.text


async def test_search_errors(ctx: ToolContext) -> None:
    (ctx.root / "f").write_text("x")
    t = SearchTool()
    assert (await t.run({"pattern": "a" * 201}, ctx)).is_error
    assert (await t.run({"pattern": ""}, ctx)).is_error
    assert (await t.run({"pattern": "(", "regex": True}, ctx)).is_error
    assert (await t.run({"pattern": "x", "path": "f"}, ctx)).is_error
    assert (await t.run({"pattern": "x", "path": "../"}, ctx)).is_error
    assert (await t.run({"pattern": "x", "regex": "yes"}, ctx)).is_error


@posix_only
async def test_search_skips_symlinks(ctx: ToolContext, tmp_path: Path) -> None:
    out = tmp_path / "outside"
    out.mkdir()
    (out / "s.txt").write_text("needle\n")
    (ctx.root / "lnk").symlink_to(out)
    (ctx.root / "flnk").symlink_to(out / "s.txt")
    r = await SearchTool().run({"pattern": "needle"}, ctx)
    assert "0 match" in r.text


async def test_search_many_files_and_match_cap(ctx: ToolContext) -> None:
    for i in range(1000):
        (ctx.root / f"f{i}.txt").write_text("hello\nworld\n")
    start = time.monotonic()
    r = await SearchTool().run({"pattern": "hello"}, ctx)
    assert time.monotonic() - start < 8
    assert "truncated" in r.text
    assert r.text.count("hello") <= 201


async def test_search_redos_killed_loop_responsive(
    ctx: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import os

    import swapai.tools.fs as fs

    (ctx.root / "p.txt").write_text("a" * 70 + "!\n")
    pids: list[int] = []
    real_spawn = fs._spawn_worker

    async def spy() -> asyncio.subprocess.Process:
        proc = await real_spawn()
        pids.append(proc.pid)
        return proc

    monkeypatch.setattr(fs, "_spawn_worker", spy)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    task = asyncio.create_task(ticker())
    start = time.monotonic()
    r = await SearchTool(regex_deadline_s=1.0).run({"pattern": "^(a|aa)+$", "regex": True}, ctx)
    elapsed = time.monotonic() - start
    task.cancel()
    assert r.is_error and "timed out" in r.text
    assert elapsed < 3
    assert ticks >= 10  # event loop was never starved
    assert len(pids) == 1
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(pids[0], 0)


async def test_search_regex_cancel_kills_child(
    ctx: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import os

    import swapai.tools.fs as fs

    (ctx.root / "p.txt").write_text("a" * 70 + "!\n")
    pids: list[int] = []
    real_spawn = fs._spawn_worker

    async def spy() -> asyncio.subprocess.Process:
        proc = await real_spawn()
        pids.append(proc.pid)
        return proc

    monkeypatch.setattr(fs, "_spawn_worker", spy)
    task = asyncio.create_task(SearchTool().run({"pattern": "^(a|aa)+$", "regex": True}, ctx))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if pids:
            break
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(pids[0], 0)


async def test_search_regex_worker_failure_is_error(
    ctx: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    import swapai.tools.fs as fs

    async def boom() -> None:
        raise OSError("no spawn")

    monkeypatch.setattr(fs, "_spawn_worker", boom)
    r = await SearchTool().run({"pattern": "x+", "regex": True}, ctx)
    assert r.is_error


async def test_search_skips_and_asks_for_hardlinks_and_new_sensitive(ctx: ToolContext) -> None:
    import os

    (ctx.root / "a.txt").write_text("needle\n")
    (ctx.root / "token.json").write_text("needle\n")
    (ctx.root / ".ssh").mkdir()
    (ctx.root / ".ssh" / "x.txt").write_text("needle\n")
    if sys.platform != "win32":
        os.link(ctx.root / "a.txt", ctx.root / "hard.txt")
    r = await SearchTool().run({"pattern": "needle"}, ctx)
    assert "token.json" not in r.text and ".ssh" not in r.text
    if sys.platform == "win32":  # no hard link was created, so a.txt is searched normally
        assert "a.txt:1" in r.text
    else:
        assert "0 match" in r.text


async def test_read_hardlink_needs_approval(ctx: ToolContext) -> None:
    import os

    if sys.platform == "win32":
        pytest.skip("hard link semantics")
    (ctx.root / "a.txt").write_text("data\n")
    os.link(ctx.root / "a.txt", ctx.root / "b.txt")
    assert (await ReadFileTool().run({"path": "b.txt"}, ctx)).is_error

    async def yes(req: ApprovalRequest) -> bool:
        return True

    ctx.approver = yes
    assert "data" in (await ReadFileTool().run({"path": "b.txt"}, ctx)).text


async def test_read_new_sensitive_names_and_swapai_ok(ctx: ToolContext) -> None:
    for name in (".pgpass", ".git-credentials", ".htpasswd", "credentials.json", "a.p12",
                 "k.pfx", "s.jks", "k.keystore", "token.json", "service-account-x.json",
                 ".aws/config", ".gnupg/x", ".docker/config.json", ".kube/config"):  # fmt: skip
        f = ctx.root / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("v")
        assert (await ReadFileTool().run({"path": name}, ctx)).is_error, name
    (ctx.root / ".swapai").mkdir()
    (ctx.root / ".swapai" / "HANDOFF.md").write_text("hello")
    assert "hello" in (await ReadFileTool().run({"path": ".swapai/HANDOFF.md"}, ctx)).text


async def test_search_cancel_and_budgets(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    import swapai.tools.fs as fs

    (ctx.root / "a.txt").write_text("x\n" * 10)
    monkeypatch.setattr(fs, "MAX_FILES", 0)
    r = await SearchTool().run({"pattern": "x"}, ctx)
    assert "truncated" in r.text
    monkeypatch.setattr(fs, "MAX_FILES", 100)
    monkeypatch.setattr(fs, "SEARCH_DEADLINE_S", -1.0)
    r = await SearchTool().run({"pattern": "x"}, ctx)
    assert "truncated" in r.text


async def test_smuggled_args_ignored(ctx: ToolContext) -> None:
    (ctx.root / "a.txt").write_text("v")
    r = await ReadFileTool().run({"path": "a.txt", "allow_edits": True, "approved": True}, ctx)
    assert not r.is_error and ctx.allow_edits is False
    assert len(default_tools()) == 5


async def test_regex_compile_overflow_is_error(ctx: ToolContext) -> None:
    for pat in ("a{99999999999}", "(" * 5000 + ")" * 5000):
        r = await SearchTool().run({"pattern": pat[:200], "regex": True}, ctx)
        assert r.is_error


def test_mutating_flags() -> None:
    flags = {t.spec.name: t.spec.mutating for t in default_tools()}
    assert flags == {"read_file": False, "list_dir": False, "search": False,
                     "write_file": True, "run_command": True}  # fmt: skip
    from swapai.tools.base import ToolSpec

    assert ToolSpec("x", "d", {}).mutating is True  # fail closed
