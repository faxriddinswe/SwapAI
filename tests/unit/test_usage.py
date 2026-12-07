from __future__ import annotations

import dataclasses

import pytest

from swapai.backends.base import Usage
from swapai.core.usage import UsageTracker


def test_record_accumulates() -> None:
    t = UsageTracker()
    t.record("a", Usage(1, 10, 5, False))
    t.record("a", Usage(1, 1, 2, True))
    t.record("b", Usage())
    rows = t.snapshot()
    assert [r.backend for r in rows] == ["a", "b"]
    a = rows[0]
    assert (a.requests, a.input_tokens, a.output_tokens, a.estimated) == (2, 11, 7, True)
    assert rows[1].requests == 1


def test_error_truncated_and_snapshot_immutable() -> None:
    t = UsageTracker()
    t.record_error("a", "boom\n" + "x" * 500)
    row = t.snapshot()[0]
    assert row.last_error is not None
    assert len(row.last_error) <= 200
    assert "\n" not in row.last_error
    with pytest.raises(dataclasses.FrozenInstanceError):
        row.requests = 5  # type: ignore[misc]
    t.record("a", Usage(1, 1, 1))
    assert t.snapshot()[0].last_error == row.last_error


def test_error_redacted() -> None:
    secret = "sk-ant-api03-" + "A1b2C3d4" * 5
    t = UsageTracker()
    t.record_error("a", f"failed with {secret}")
    assert secret not in (t.snapshot()[0].last_error or "")
