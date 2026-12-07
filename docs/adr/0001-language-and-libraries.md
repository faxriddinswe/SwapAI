# ADR-0001: Language and core libraries

Status: Proposed

## Context
SwapAI must run on Windows, macOS, and Linux, spawn subprocesses, stream HTTP, store config and secrets safely, and ship as a pip/pipx-installable tool. Python 3.11+ is the fixed language (tomllib, `asyncio.TaskGroup`, `ExceptionGroup`). The dev machine has uv 0.13 and Python 3.12/3.14.

No library below was installed or queried in Phase 1. Every version, API, and licence statement is UNVERIFIED and must be checked in Phase 2 against PyPI and `--help` output.

## Options and decision per concern

### CLI framework
- A. argparse: stdlib, no dependency, verbose subcommands, no built-in completion.
- B. typer (built on click): concise, type-hint based, completion. Extra dependencies (click, and rich or typing-extensions: UNVERIFIED which).
- C. click directly: stable, a middle path.

Decision (needs user confirmation, open decision 2): typer, with the command layer kept thin (all logic in `core/`) so swapping to argparse is cheap.

### Data models and config validation
- A. dataclasses plus manual validation. B. pydantic v2. C. attrs + cattrs.

Decision: pydantic v2 for config, `limits.yaml`, and message models, because untrusted YAML and TOML must be validated with clear errors. Pydantic is used at the edges. Core hot paths use plain dataclasses or `TypedDict`. UNVERIFIED: pydantic v2 passes mypy strict with the mypy plugin on our code.

### HTTP
- A. httpx: sync and async, streaming (`client.stream`), timeouts, HTTP/2 optional. B. aiohttp. C. requests (no async, weaker streaming). D. urllib (stdlib, painful).

Decision: httpx. Streaming of SSE for API backends is done with a small in-house parser (to avoid an extra dependency). UNVERIFIED: each provider's streaming format.

### Directories
- platformdirs for user config/data/log dirs (`user_config_dir`, `user_data_dir`, `user_log_dir`). Function names are from memory: UNVERIFIED, check in Phase 2.
- Location map (to confirm): Linux `~/.config/swapai`, macOS `~/Library/Application Support/swapai`, Windows `%APPDATA%\swapai` or `%LOCALAPPDATA%` (UNVERIFIED: exact paths per platformdirs version).

### Secrets
- Environment variable, then OS keychain via keyring. No plaintext file fallback. See ADR-0005.

### Config file format
- TOML read by `tomllib` (stdlib). Writing TOML needs a library (tomli-w or tomlkit: UNVERIFIED which). `limits.yaml` needs PyYAML or ruamel.yaml (UNVERIFIED which). Use `yaml.safe_load` only. Prefer safe loading, never arbitrary object construction.

### Other
- SQLite via stdlib `sqlite3` (ADR-0002).
- Packaging: `pyproject.toml`, hatchling or setuptools (UNVERIFIED which, Phase 2). Dev tooling: uv, ruff, mypy, pytest, pytest-cov, pytest-asyncio (or anyio).
- Concurrency: asyncio for streaming and cancellation. Blocking `sqlite3` calls go through a small thread-executor wrapper.

## Consequences
- Dependency set is small and widely used, but every one is a supply-chain surface. Pin with a lock file (`uv.lock`) and run an audit step in CI (tool choice UNVERIFIED).
- Pydantic and typer add install weight and import time. Measure against NFR-08 in Phase 2.
- Verification checklist for Phase 2: versions and licences on PyPI, Python 3.11 to 3.14 wheel availability on all three OSes, mypy strict compatibility.
