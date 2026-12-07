# ADR-0004: Limit detection

Status: Proposed

## Context
Failover depends on recognizing "usage limit reached" and, ideally, when it resets. Phase 0 did not observe any provider's limit output (Claude, Codex, Gemini: UNVERIFIED). One thing was observed: a Codex "model not supported with ChatGPT account" failure arrives as JSONL `error`/`turn.failed` events and is a config problem, not a limit. A naive "any error means limit" or any keyword guess would produce false failovers, or hide real errors.

Requirement: rules live in data (`limits.yaml`), never hardcoded guesses, and every rule has provenance.

## Options
- A. Hardcode regexes per backend in Python. Rejected: unverifiable, needs a release for each CLI wording change.
- B. Data-driven rules in `limits.yaml`, shipped with the package and overridable by a user file. Chosen.
- C. Ask the model/CLI for status before each run (probe). Costs quota. Used only as an opt-in tool (`doctor --probe`), not on the hot path.
- D. Learn automatically from failures. Risky. Only record observations for the user to review (`limit_observations`).

## Decision
B for detection, C for verification, D for collection only.

### Schema sketch
```yaml
schema: 1
backends:
  claude-code:
    cli_version_range: ">=2.1,<3"          # semantics UNVERIFIED, define in Phase 2
    rules:
      - id: claude-limit-1
        verified: false                      # no real sample observed yet
        observed: null                       # {date, cli_version, sample_file}
        match:
          any:
            - exit_code: [..]                # list of ints
            - stream: stderr|stdout|json_field
              regex: "..."                   # compiled with re.IGNORECASE as configured
              json_path: "$.terminal_reason" # for structured output
        classify: limit | auth | transient | config
        reset:
          source: regex_group | json_path | header | none
          pattern: "..."
          tz: local|utc|from_text
  groq:
    rules:
      - id: groq-429
        verified: false
        match: { http_status: [429], headers_present: ["retry-after"] }
        classify: limit
        reset: { source: header, name: retry-after, unit: seconds }
defaults:
  cooldown_seconds_if_no_reset: 3600        # placeholder, tune in Phase 2
  unverified_rules_enabled: false            # unverified rules only log, never trigger failover
```
Header names, status codes, and bodies above are placeholders showing structure only. Standard HTTP 429 and `Retry-After` semantics are protocol-level, but each provider's actual headers are UNVERIFIED.

### Evaluation order
1. Structured signals first (JSON fields, HTTP status, headers), then exit code, then regex on text.
2. First matching rule wins. Rules are ordered by specificity. `classify: config` and `auth` rules come before `limit` so a config error never looks like a limit.
3. No rule matched and a non-zero exit -> `BackendError` (not a limit). The raw (redacted) output is stored in `limit_observations` and the user is told "unrecognized failure".
4. With `unverified_rules_enabled: false`, a match from an unverified rule is shown to the user as "possible limit" and asks whether to fail over (and records the decision to help promote the rule). This is the safe default.

### Probe flow (`doctor --probe`, opt-in)
1. Warn that a probe consumes a small amount of quota.
2. Send a minimal prompt through the real backend path.
3. Report: binary/auth/trust state, latency, parsed usage, and which rules (if any) matched.
4. `swapai limits record`: after a real limit event, offer to save the redacted sample (output, exit code, CLI version) to a local file the user can attach to an issue, which is how rules become `verified: true`.

### Test strategy
Fake CLIs replay captured samples (golden files) against the rules. A rule cannot be marked `verified: true` without a sample file in the repo (CI check).

## Consequences
- v1 has no unattended CLI failover until real limit samples are captured and rules are marked verified. Until then failover from a CLI backend is ask-first. In `swapai run` without a TTY, an unverified-rule match fails with a distinct exit code instead of switching. If the only remaining candidates are API backends, which cannot write or run commands without approval (ADR-0008), a non-TTY `swapai run` that needs writes fails with a clear exit code.
- API backends rely on HTTP 429 plus headers, which is more standard, but provider-specific behavior is UNVERIFIED (Gemini 429: UNVERIFIED).
- Rule files need schema validation (pydantic) and versioning.

## Phase 3 implementation notes (router consumption side)
- Candidate order: user priority (lower first), then for edit tasks CLI backends with `code_edit`, then fewest recent failures, then name. An explicit priority always beats the task-type preference (FR-22).
- A backend's `retry_after` above `backoff_cap_seconds` is not waited for in place: the failure is recorded and the router moves to the next backend.
- The handoff hook runs under a 30 s timeout; a hook error or timeout never blocks failover.
- A `TransientError` with `output_started=True` is never retried in place (the streamed text would print twice): the failure is recorded, the router moves to the next backend and emits a `restart` event before it starts, so the UI can discard the partial output.
- Cooldown reasons stored are fixed short labels, never raw backend output. Router events and `last_error` text pass through the redactor.
