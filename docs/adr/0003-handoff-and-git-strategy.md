# ADR-0003: Handoff and git strategy

Status: Accepted by the user (D2): hidden refs under `refs/swapai/`, no commits on the user's branch. Implementation details below are UNVERIFIED until a Phase 2 spike.

## Context
Before every backend switch SwapAI must (a) preserve work in progress so the next backend can continue and the user can roll back, (b) not pollute the user's git history, branch, or index, and (c) update `.swapai/HANDOFF.md` and prompt the next backend to read it. The outgoing backend may be at its limit, so SwapAI makes the checkpoint itself with plain git commands.

Git plumbing commands named here (`read-tree`, `write-tree`, `commit-tree`, `update-ref`, `git stash create`) are from general knowledge and must be checked against git 2.53.0 `--help` in Phase 2 (UNVERIFIED). Windows git behavior is UNVERIFIED.

## Options considered
- A. Dedicated branch: changes the user's checkout, collides with staged work. Rejected.
- B. Hidden refs under `refs/swapai/<session>/<n>`: invisible in log/branch/status, no checkout or index change. Chosen.
- C. Worktree per backend: CLIs lose untracked artifacts and trust state, merge-back is complex. Rejected.
- D. Copy of the tree or a patch under `.swapai/`: rejected for non-git projects (see below), because copying a tree risks capturing secrets and large files.
- E. WIP commits on the user's branch: rejected.

## Decision: hidden-ref snapshot

### Snapshot content rules
1. Uses a temporary index file (`GIT_INDEX_FILE` pointing into `.swapai/tmp/`), seeded with `git read-tree HEAD`, then working-tree changes added to it. The user's real index is never touched.
2. Respects `.gitignore`, `.git/info/exclude`, and the global excludes file. Ignored files are never snapshotted.
3. Additionally applies the SwapAI sensitive-path deny list, even to files git would include: `.env*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `credentials*`, `*.p12`, `*.pfx`, `.npmrc`, `.pypirc`, `.netrc`, `secrets.*`, plus user additions in config. Denied paths are listed (names only) in the warning and omitted from the snapshot.
4. File-size cap (default 5 MiB per file) and file-count cap (default 5000 changed files). Exceeding a cap skips the file(s) and shows a warning; if the total cap is exceeded the checkpoint is skipped with a warning and HANDOFF.md says so. Defaults are placeholders to tune.
5. Untracked files are included only if not ignored and not denied.

### Git execution hardening (untrusted repos)
- Every git call is an argv list with a scrubbed environment: unset inherited `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, and other `GIT_*` variables, then set only what SwapAI needs.
- Pass `-c core.fsmonitor=false` (a repo-configured fsmonitor is an arbitrary-command vector). Also disable hooks (`core.hooksPath` pointed to an empty dir) and avoid clean/smudge/textconv filters and external diff drivers. Exact config keys for filters: UNVERIFIED, verify in Phase 2.
- Prefer plumbing over porcelain. Never run `git` commands that execute repo-configured programs while the folder is untrusted (see ADR-0008 single trust gate). In an untrusted repo, SwapAI reads state only with the hardened flags or skips the checkpoint.

### Special repository states
- Unborn repo (no commits): there is no HEAD to seed from. Seed the temp index empty, create a root snapshot commit with no parent, and store it under `refs/swapai/`. UNVERIFIED mechanics.
- Detached HEAD: snapshot parent is the detached commit. HANDOFF.md records "detached HEAD at <sha>". Refs under `refs/swapai/` keep the commit reachable.
- Merge, rebase, cherry-pick, or bisect in progress: warn, take the snapshot only if safe, and do not auto-continue unattended.
- Submodules: not snapshotted (recorded as gitlinks). Warn.

### Non-git projects
No file copy of the tree. The checkpoint is skipped with a warning, and the handoff consists of HANDOFF.md only. Rollback is unavailable and documented as such.

### Rollback (`/rollback`)
Non-destructive: first create a safety snapshot of the current state (a new ref), then show a diff summary of what will change, require explicit confirmation, then restore the selected snapshot's files. Files not in the snapshot are not deleted without a second explicit confirmation. Untouched denied/ignored files are never overwritten.

### Pruning
`swapai gc` prunes `refs/swapai/*` older than a retention period (default to be set in Phase 2), after listing what will be removed and asking for confirmation.

### HANDOFF.md
- Path: `<project>/.swapai/HANDOFF.md`, gitignored. Not committed unless the user copies it.
- It is an untrusted instruction channel: the next backend reads and may act on it, and it may contain text derived from model output or repository content. So it is generated from structured data (goal, done, remaining, decisions, how to run/test, git summary), with each field length-capped and control/escape characters stripped, not from free-form model text. Free-form model summaries, if ever included, go in a clearly delimited "unverified notes" section that the prompt tells the next backend to treat as data.
- The prompt to the next backend is a fixed template; the task text itself is also delivered through a structured file (`.swapai/TASK.md`, same rules).
- Interactive REPL: the user sees the handoff summary and can edit or veto before the switch. Non-interactive `swapai run`: there is no pre-handoff review. Auto-failover is allowed only when the handoff is fully structured (as above) and the next backend's permission level is not higher than the previous one. Otherwise the run asks (if a TTY exists) or fails with a distinct exit code.
- A CLI child with write access can edit files under `.swapai/`. All such files are treated as advisory and untrusted. Authoritative state is in the SQLite DBs (ADR-0002), and HANDOFF.md is regenerated from them before each use rather than trusted as read back.

## Consequences
- Tests need a temp-repo fixture: dirty, staged, untracked, ignored, denied-path, over-cap, submodule, detached HEAD, unborn, in-progress rebase, hostile `.git/config` (fsmonitor, hooks, filters).
- Users must be told how to list and delete `refs/swapai/*`.
- Sensitive-path deny list is heuristic and cannot guarantee no secret is in a snapshot. Snapshots live in the user's own `.git` and are never pushed by default (default refspecs do not include `refs/swapai/`: UNVERIFIED).
