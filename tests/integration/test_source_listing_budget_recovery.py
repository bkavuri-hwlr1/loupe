"""Daemon flows refuse a source listing past Git's budget without losing work.

A listing over its byte or time budget is a refusal that names the budget. At
admission it is ``REPOSITORY_UNSAFE``; at a handoff it keeps the ownership
code, so startup recovery skips the checkout and retries at the next
acquisition instead of parking shared work or quarantining isolated work.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from source_listing_budget import BUDGETS, assert_budget_refusal, force_listing_overrun
from test_shared_agent_execution import (
    ScriptedProvider,
    _call,
    _finish,
    _open_session,
    _register,
    _request,
    _start,
    _tools,
)

from llm_cli.agent.harness import CodingAgentHarness
from llm_cli.config.models import Settings
from llm_cli.daemon.service import DaemonService
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.paths import AppPaths
from llm_cli.providers.base import ModelTurn, ToolCallResult
from llm_cli.storage.control import ControlStore


def _paths(tmp_path: Path) -> AppPaths:
    return AppPaths.resolve(
        "test",
        environ={
            "LLM_COORD_CONFIG_HOME": str(tmp_path / "config"),
            "LLM_COORD_DATA_HOME": str(tmp_path / "data"),
            "LLM_COORD_STATE_HOME": str(tmp_path / "state"),
            "LLM_COORD_RUNTIME_DIR": str(tmp_path / "run"),
        },
        home=tmp_path,
    )


def _service(tmp_path: Path, provider: ScriptedProvider, boot_id: str) -> DaemonService:
    """A daemon for the profile in ``tmp_path``; each boot ID is a restart."""
    service = DaemonService(
        _paths(tmp_path),
        Settings(profile_id="test"),
        asyncio.Event(),
        boot_id=boot_id,
        authority_root=tmp_path / "physical-authority" / "v1",
    )
    _register(service, provider)
    service.initialize()
    return service


@pytest.mark.parametrize("budget", BUDGETS)
def test_shared_open_refuses_before_persisting_a_session(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    provider = ScriptedProvider("admission", [])
    service = _service(tmp_path, provider, "boot-admission")
    try:
        asyncio.run(service.handle(_request("repo.add", {"path": str(root)})))
        force_listing_overrun(monkeypatch, budget)
        with pytest.raises(LlmCoordError) as refused:
            asyncio.run(_open_session(service, root, provider))
        assert_budget_refusal(
            refused.value,
            budget,
            "shared session admission",
            ErrorCode.REPOSITORY_UNSAFE,
        )
        assert service.store.get_session("admission") is None
    finally:
        service.close()


@pytest.mark.parametrize("budget", BUDGETS)
def test_isolated_open_refuses_before_creating_a_workspace(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    provider = ScriptedProvider("isolated", [])
    service = _service(tmp_path, provider, "boot-admission")
    try:
        asyncio.run(service.handle(_request("repo.add", {"path": str(root)})))
        force_listing_overrun(monkeypatch, budget)
        with pytest.raises(LlmCoordError) as refused:
            asyncio.run(
                service.handle(
                    _request(
                        "session.open",
                        {
                            "path": str(root),
                            "session_id": "isolated",
                            "workspace": "isolated",
                            "resume_token_hash": "a" * 64,
                            "provider": provider.name,
                            "model": provider.model,
                        },
                    )
                )
            )
        assert_budget_refusal(
            refused.value,
            budget,
            "isolated source capture",
            ErrorCode.REPOSITORY_UNSAFE,
        )
        with service.store.connection() as connection:
            assert (
                connection.execute(
                    "SELECT count(*) FROM isolated_workspaces"
                ).fetchone()[0]
                == 0
            )
    finally:
        service.close()


@pytest.mark.parametrize("budget", BUDGETS)
def test_task_after_idle_release_refuses_the_handoff_and_later_runs(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    provider = ScriptedProvider("handoff", [_finish() for _ in range(2)])

    async def scenario() -> None:
        service = _service(tmp_path, provider, "boot-task")
        try:
            await service.handle(_request("repo.add", {"path": str(root)}))
            credentials = await _open_session(service, root, provider)
            first = await _start(service, root, credentials, "before", ("a.py",))
            await asyncio.wait_for(first, timeout=60)
            service.physical_authority.release_idle(force=True)
            assert not service.physical_authority.is_owned(root)
            with monkeypatch.context() as patch:
                calls = force_listing_overrun(patch, budget)
                with pytest.raises(LlmCoordError) as refused:
                    worker = await _start(
                        service, root, credentials, "refused", ("a.py",)
                    )
                    await asyncio.wait_for(worker, timeout=60)
            assert calls
            assert_budget_refusal(
                refused.value,
                budget,
                "clean handoff",
                ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED,
            )
            assert not service.physical_authority.is_owned(root)
            # Retrying after the listing fits again takes the checkout back.
            worker = await _start(service, root, credentials, "after", ("a.py",))
            await asyncio.wait_for(worker, timeout=60)
            task = service.store.get_task("after")
            assert task is not None and task.state == "completed"
        finally:
            service.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("budget", BUDGETS)
def test_startup_keeps_an_open_isolated_workspace_when_the_listing_overruns(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"a.py": "pass\n", "b.py": "pass\n"})
    provider = ScriptedProvider("startup", [_finish() for _ in range(2)])
    credentials = {"session_id": "startup", "resume_secret": "startup-test-secret"}

    async def open_and_run(service: DaemonService) -> str:
        await service.handle(_request("repo.add", {"path": str(root)}))
        opened = await service.handle(
            _request(
                "session.open",
                {
                    "path": str(root),
                    "session_id": "startup",
                    "workspace": "isolated",
                    "resume_token_hash": hashlib.sha256(
                        b"startup-test-secret"
                    ).hexdigest(),
                    "provider": provider.name,
                    "model": provider.model,
                },
            )
        )
        await service.handle(
            _request(
                "session.ack",
                {**credentials, "sequence": opened["bootstrap_sequence"]},
            )
        )
        worker = await _start(service, root, credentials, "before", ("a.py",))
        await asyncio.wait_for(worker, timeout=60)
        return str(opened["workspace"]["workspace_id"])

    service = _service(tmp_path, provider, "boot-open")
    try:
        workspace_id = asyncio.run(open_and_run(service))
        before = service.store.get_workspace(workspace_id)
    finally:
        service.close()
    assert before is not None
    private = Path(before.canonical_path)
    private_files = sorted(
        str(path.relative_to(private))
        for path in private.rglob("*")
        if ".git" not in path.relative_to(private).parts
    )

    with monkeypatch.context() as patch:
        calls = force_listing_overrun(patch, budget)
        # The daemon starts; the refused handoff waits for a later attempt.
        service = _service(tmp_path, provider, "boot-overrun")
        try:
            assert str(root) in calls, "startup recovery did not attempt the handoff"
            assert not service.physical_authority.is_owned(root)
            assert service.store.get_workspace(workspace_id) == before
            assert (
                sorted(
                    str(path.relative_to(private))
                    for path in private.rglob("*")
                    if ".git" not in path.relative_to(private).parts
                )
                == private_files
            )
        finally:
            service.close()

    async def resume_and_run(service: DaemonService) -> None:
        await service.handle(_request("session.resume", credentials))
        worker = await _start(service, root, credentials, "after", ("a.py",))
        await asyncio.wait_for(worker, timeout=60)
        task = service.store.get_task("after")
        assert task is not None and task.state == "completed"

    service = _service(tmp_path, provider, "boot-after")
    try:
        asyncio.run(resume_and_run(service))
    finally:
        service.close()


@pytest.mark.parametrize("budget", BUDGETS)
def test_startup_leaves_an_in_flight_shared_execution_for_a_later_attempt(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    budget: str,
) -> None:
    root = repository_factory(tmp_path, {"docs/guide.md": "base\n"})

    def interrupt(results: Sequence[ToolCallResult]) -> ModelTurn:
        assert all(not result.is_error for result in results)
        raise KeyboardInterrupt

    provider = ScriptedProvider(
        "in-flight",
        [
            _tools(
                _call("read_file", path="docs/guide.md"),
                _call("write_file", path="docs/guide.md", content="private edit\n"),
            ),
            interrupt,
        ],
    )

    async def interrupted() -> None:
        dead = _service(tmp_path, provider, "boot-dead")
        try:
            await dead.handle(_request("repo.add", {"path": str(root)}))
            credentials = await _open_session(dead, root, provider)
            registered = dead.store.list_repositories()[0]
            task = dead.store.create_task(
                repository_id=registered.repository_id,
                session_id=credentials["session_id"],
                task_id="in-flight",
                title="interrupted private edit",
            )
            claim = dead.coordinator.request_claim(task.task_id, ["docs/"])
            dead.store.save_execution_launch(
                task_id=task.task_id,
                attempt=task.attempt,
                driver="coding_agent",
                instructions=task.title,
                interactive=False,
                parameters={"provider": provider.name, "model": provider.model},
            )
            with pytest.raises(KeyboardInterrupt):
                dead._execute(
                    repository=registered,
                    task=task,
                    claim=claim,
                    driver=CodingAgentHarness(provider),
                    instructions=task.title,
                )
        finally:
            dead.close()

    asyncio.run(interrupted())
    unused = ScriptedProvider(provider.model, [])

    def interrupted_state() -> tuple[object, ...]:
        # Read without a daemon, so nothing recovers or takes ownership.
        store = ControlStore(_paths(tmp_path).control_db)
        execution = store.get_execution("in-flight", 1)
        task = store.get_task("in-flight")
        assert execution is not None and task is not None
        return (
            execution.state,
            execution.failure_code,
            execution.boot_id,
            task.state,
            task.current_claim_id,
        )

    interrupted = interrupted_state()
    assert interrupted[0] == "running"

    with monkeypatch.context() as patch:
        calls = force_listing_overrun(patch, budget)
        service = _service(tmp_path, unused, "boot-overrun")
        try:
            assert str(root) in calls, "startup recovery did not attempt the handoff"
            assert service.startup_recovery is not None
            # Skipped for a later attempt: reported, but neither parked nor settled.
            assert service.startup_recovery.summary == {"operator_attention": 1}
            assert not service.physical_authority.is_owned(root)
        finally:
            service.close()
    assert interrupted_state() == interrupted
    assert (root / "docs/guide.md").read_text() == "base\n"

    # The next acquisition takes the checkout back and resumes the execution.
    service = _service(tmp_path, unused, "boot-after")
    try:
        assert service.startup_recovery is not None
        assert service.startup_recovery.summary == {"resuming": 1}
        execution = service.store.get_execution("in-flight", 1)
        assert execution is not None and execution.state == "running"
        assert execution.failure_code is None
    finally:
        service.close()
