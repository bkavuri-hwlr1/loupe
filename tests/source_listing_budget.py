"""Force the real source listing past one of its Git budgets in tests."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.workspace import isolated

LISTING = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
BUDGETS = ("bytes", "time")


def force_listing_overrun(monkeypatch: pytest.MonkeyPatch, budget: str) -> list[str]:
    """Run the real source listing with one budget exhausted.

    Other passive Git commands keep their ordinary budgets. Returns the
    checkouts whose listings were forced, in order.
    """
    real = isolated._bounded_git
    calls: list[str] = []

    def bounded(
        root: Path,
        arguments: Sequence[str],
        *,
        deadline: float,
        limit: int,
        **options: Any,
    ) -> tuple[int, bytes]:
        if tuple(arguments) == LISTING:
            calls.append(str(root))
            if budget == "bytes":
                limit = 1
            else:
                deadline = time.monotonic()
        return real(root, arguments, deadline=deadline, limit=limit, **options)

    monkeypatch.setattr(isolated, "_bounded_git", bounded)
    return calls


def assert_budget_refusal(
    error: LlmCoordError, budget: str, operation: str, code: ErrorCode
) -> None:
    """The refusal names the operation, the budget and its configured limit."""
    assert error.code is code, error
    details = error.details or {}
    assert details.get("budget") == budget, details
    assert "source_paths" not in details
    if budget == "bytes":
        assert details["limit_bytes"] == 16 * 1024 * 1024
        assert "limit_seconds" not in details
        assert "16 MiB byte budget" in error.message
    else:
        assert details["limit_seconds"] == 30
        assert "limit_bytes" not in details
        assert "30-second time budget" in error.message
    assert error.message.startswith(operation + " could not list source paths"), (
        error.message
    )
