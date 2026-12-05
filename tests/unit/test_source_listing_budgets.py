"""Source listings past Git's byte or time budget refuse with the budget named."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from source_listing_budget import BUDGETS, assert_budget_refusal, force_listing_overrun
from test_physical_authority import _owner

from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.workspace import authority, isolated


@pytest.mark.parametrize("budget", BUDGETS)
def test_shared_admission_names_the_listing_budget(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    force_listing_overrun(monkeypatch, budget)
    with pytest.raises(LlmCoordError) as refused:
        authority.check_shared_admission(root)
    assert_budget_refusal(
        refused.value, budget, "shared session admission", ErrorCode.REPOSITORY_UNSAFE
    )


@pytest.mark.parametrize("budget", BUDGETS)
def test_isolated_admission_names_the_listing_budget(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    force_listing_overrun(monkeypatch, budget)
    with pytest.raises(LlmCoordError) as refused:
        isolated.capture_source(root, tmp_path / "candidates", max_paths=2)
    assert_budget_refusal(
        refused.value, budget, "isolated source capture", ErrorCode.REPOSITORY_UNSAFE
    )


@pytest.mark.parametrize("budget", BUDGETS)
def test_clean_handoff_budget_refusal_is_retryable(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    owner = _owner(tmp_path, root, "handoff")
    try:
        with owner.pin(root):
            pass
        with owner.store.connection() as connection:
            epoch_before = connection.execute(
                "SELECT workspace_epoch FROM workspaces"
            ).fetchone()[0]
            events_before = connection.execute(
                "SELECT count(*) FROM checkout_events"
            ).fetchone()[0]
        owner.release_idle(force=True)
        with monkeypatch.context() as patch:
            calls = force_listing_overrun(patch, budget)
            with pytest.raises(LlmCoordError) as refused, owner.pin(root):
                pytest.fail("a handoff past the listing budget was admitted")
        assert calls
        # Startup recovery retries this code instead of parking work.
        assert_budget_refusal(
            refused.value,
            budget,
            "clean handoff",
            ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED,
        )
        assert not owner.is_owned(root)
        with owner.store.connection() as connection:
            assert (
                connection.execute("SELECT workspace_epoch FROM workspaces").fetchone()[
                    0
                ]
                == epoch_before
            )
            assert (
                connection.execute("SELECT count(*) FROM checkout_events").fetchone()[0]
                == events_before
            )
        # The next acquisition retries once the listing fits again.
        with owner.pin(root):
            assert owner.is_owned(root)
    finally:
        owner.close()


@pytest.mark.parametrize("budget", BUDGETS)
def test_cutover_preview_names_the_listing_budget(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    from llm_cli.workspace.regime import CutoverManager

    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    owner = _owner(tmp_path, root, "cutover")
    try:
        force_listing_overrun(monkeypatch, budget)
        with pytest.raises(LlmCoordError) as refused:
            CutoverManager(owner.store, owner).preview(root)
        assert refused.value.code is ErrorCode.CUTOVER_BLOCKED
        assert refused.value.message.startswith(
            "cutover could not list source paths: Git exceeded its "
            + ("16 MiB byte budget" if budget == "bytes" else "30-second time budget")
        )
    finally:
        owner.close()
