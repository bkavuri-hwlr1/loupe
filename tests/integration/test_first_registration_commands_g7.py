"""G7 integration tests: ADR 0011 command table, upgrade safety, and isolated fix."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from test_release_upgrade import FIXTURE, _restore_profile
from test_shared_agent_execution import ScriptedProvider, _call, _finish, _tools

from llm_cli.cli.app import build_parser, dispatch
from llm_cli.config.models import Settings
from llm_cli.daemon.service import DaemonService
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.paths import AppPaths
from llm_cli.protocol.client import DaemonClient
from llm_cli.protocol.envelopes import Request
from llm_cli.providers.base import ModelTurn, ToolCallResult
from llm_cli.workspace.authority import (
    MARKER_VERSION_FIRST_REGISTRATION,
    MARKER_VERSION_LEGACY,
)
from llm_cli.workspace.installation import private_read


def _request(method: str, profile: str = "test", **params: Any) -> Request:
    return Request.create(
        request_id=f"req-{profile}-{method}",
        method=method,
        params=params,
        profile_id=profile,
    )


def _paths(tmp_path: Path, profile: str = "test") -> AppPaths:
    return AppPaths.resolve(
        profile,
        environ={
            "LLM_COORD_CONFIG_HOME": str(tmp_path / "config"),
            "LLM_COORD_DATA_HOME": str(tmp_path / "data"),
            "LLM_COORD_STATE_HOME": str(tmp_path / "state"),
            "LLM_COORD_RUNTIME_DIR": str(tmp_path / "run"),
        },
        home=tmp_path,
    )


def _service(
    tmp_path: Path,
    *,
    profile: str = "test",
    authority_root: Path | None = None,
    claim_free_first_registration: bool = True,
    boot_id: str | None = None,
) -> DaemonService:
    paths = _paths(tmp_path, profile)
    return DaemonService(
        paths,
        Settings(
            profile_id=profile,
            agent_provider="scripted",
            agent_model="workspace-model",
            agent_commands="off",
            workspace_claim_free_first_registration=claim_free_first_registration,
        ),
        asyncio.Event(),
        boot_id=boot_id or f"boot-{profile}",
        authority_root=authority_root or (tmp_path / "physical-authority" / "v1"),
    )


async def _wait_for_task(
    service: DaemonService, task_id: str, *, timeout: float = 15.0
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    terminal = {
        "completed",
        "failed",
        "cancelled",
        "awaiting_review",
        "operator_attention",
    }
    while loop.time() < deadline:
        view = await service.handle(_request("task.show", task_id=task_id))
        if view["state"] in terminal:
            return cast(dict[str, Any], view)
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} did not settle in time")


def _edit_provider(
    path: str, content: str, summary: str = "edited"
) -> ScriptedProvider:
    def after_read(results: Sequence[ToolCallResult]) -> ModelTurn:
        assert all(not r.is_error for r in results), results
        return _tools(_call("write_file", path=path, content=content))

    def after_write(results: Sequence[ToolCallResult]) -> ModelTurn:
        assert all(not r.is_error for r in results), results
        return _finish(summary)

    return ScriptedProvider(
        "workspace-model",
        [_tools(_call("read_file", path=path)), after_read, after_write],
    )


class _SyncServiceClient:
    """Thin sync adapter from CLI dispatch() to an in-process DaemonService."""

    def __init__(self, service: DaemonService, loop: asyncio.AbstractEventLoop) -> None:
        self.service = service
        self.loop = loop
        self.paths = service.paths

    def call(
        self, method: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> Any:
        return self.loop.run_until_complete(
            self.service.handle(
                _request(
                    method, profile=self.service.paths.profile_id, **(params or {})
                )
            )
        )


def test_row1_shared_and_isolated_sessions_resume_switch_and_advisory_intents(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    """ADR 0011 Row 1 + regression test for isolated session on workspace checkout."""
    repo = repository_factory(tmp_path / "repo", {"app.py": "VALUE = 1\n"})

    async def scenario() -> None:
        service = _service(tmp_path, claim_free_first_registration=True)
        service.initialize()
        active_provider: list[ScriptedProvider] = [
            _edit_provider("app.py", "VALUE = 2\n")
        ]
        service.providers.register("scripted", lambda _m, **_kw: active_provider[0])
        try:
            await service.handle(_request("repo.add", path=str(repo)))

            # 1a. Shared session open, resume, coding prompt with declared scope
            # -> durable workspace execution + advisory intent, zero legacy claims.
            secret_a = "secret-shared"
            creds_a = {"session_id": "sess-shared", "resume_secret": secret_a}
            opened = await service.handle(
                _request(
                    "session.open",
                    path=str(repo),
                    session_id=creds_a["session_id"],
                    workspace="shared",
                    resume_token_hash=hashlib.sha256(secret_a.encode()).hexdigest(),
                )
            )
            await service.handle(
                _request(
                    "session.ack", **creds_a, sequence=opened["bootstrap_sequence"]
                )
            )
            resumed = await service.handle(_request("session.resume", **creds_a))
            assert resumed["session"]["session_id"] == "sess-shared"

            launched = await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Update VALUE in shared session",
                    scopes=["app.py"],
                    task_id="shared-task-1",
                    **creds_a,
                )
            )
            assert launched["claim"] is None
            assert launched["execution_contract"] == "workspace_v1"
            settled = await _wait_for_task(service, "shared-task-1")
            assert settled["state"] == "completed"
            assert (repo / "app.py").read_text() == "VALUE = 2\n"

            # Declared scope became an advisory intent.
            intents = await service.handle(_request("session.intents", **creds_a))
            assert any(
                item["session_id"] == "sess-shared" and "app.py" in item["paths"]
                for item in intents
            )
            assert await service.handle(_request("claim.list", path=str(repo))) == []

            # 1b. Switch shared -> isolated and run a task in isolated mode on the
            # workspace-regime checkout (regression for detached-HEAD inspect bug).
            prepared = await service.handle(
                _request(
                    "workspace.switch_mode",
                    **creds_a,
                    switch_intent_id="switch-g7-iso",
                    workspace="isolated",
                )
            )
            confirmed = await service.handle(
                _request(
                    "workspace.confirm_switch",
                    **creds_a,
                    switch_intent_id=prepared["switch_intent_id"],
                    sequence=prepared["bootstrap_sequence"],
                )
            )
            assert confirmed["session"]["workspace_mode"] == "isolated"
            gen = confirmed["session"]["workspace_binding_generation"]

            active_provider[0] = _edit_provider("app.py", "VALUE = 3\n")
            iso_launched = await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Update VALUE in switched isolated session",
                    scopes=["app.py"],
                    task_id="iso-switched-task",
                    workspace_binding_generation=gen,
                    **creds_a,
                )
            )
            assert iso_launched["claim"] is None
            assert iso_launched["execution_contract"] == "workspace_v1"
            iso_settled = await _wait_for_task(service, "iso-switched-task")
            assert iso_settled["state"] == "completed"
            assert (repo / "app.py").read_text() == "VALUE = 3\n"
            await service.handle(_request("session.close", **creds_a))

            # 1c. Fresh isolated session opened directly on first-registration checkout.
            active_provider[0] = _edit_provider("app.py", "VALUE = 4\n")
            secret_b = "secret-iso"
            creds_b = {"session_id": "sess-iso", "resume_secret": secret_b}
            opened_iso = await service.handle(
                _request(
                    "session.open",
                    path=str(repo),
                    session_id=creds_b["session_id"],
                    workspace="isolated",
                    resume_token_hash=hashlib.sha256(secret_b.encode()).hexdigest(),
                )
            )
            await service.handle(
                _request(
                    "session.ack", **creds_b, sequence=opened_iso["bootstrap_sequence"]
                )
            )
            direct_iso = await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Direct isolated task",
                    scopes=["app.py"],
                    task_id="iso-direct-task",
                    **creds_b,
                )
            )
            assert direct_iso["claim"] is None
            assert direct_iso["execution_contract"] == "workspace_v1"
            assert (await _wait_for_task(service, "iso-direct-task"))["state"] == (
                "completed"
            )
            assert (repo / "app.py").read_text() == "VALUE = 4\n"
            assert await service.handle(_request("claim.list", path=str(repo))) == []
            await service.handle(_request("session.close", **creds_b))
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())


def test_row2_sessionless_run_oneshot_lifecycle(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    """ADR 0011 Row 2: sessionless loupe run one-shot session lifecycle."""
    repo = repository_factory(tmp_path / "repo", {"docs/a.md": "base\n"})

    async def scenario() -> None:
        service = _service(tmp_path, claim_free_first_registration=True)
        service.initialize()
        active_provider: list[ScriptedProvider] = [
            _edit_provider("docs/a.md", "updated\n")
        ]
        service.providers.register("scripted", lambda _m, **_kw: active_provider[0])
        try:
            await service.handle(_request("repo.add", path=str(repo)))
            started = await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Sessionless edit",
                    scopes=["docs/a.md"],
                    task_id="oneshot-1",
                )
            )
            assert started["claim"] is None
            assert started["execution_contract"] == "workspace_v1"
            settled = await _wait_for_task(service, "oneshot-1")
            assert settled["state"] == "completed"
            await service.drain()
            assert (repo / "docs/a.md").read_text() == "updated\n"

            # One-shot session retained history and closed on settlement.
            session_id = settled["session_id"]
            assert session_id is not None and session_id.startswith("oneshot_")
            sess_info = await service.handle(
                _request("session.show", session_id=session_id)
            )
            assert sess_info["session"]["state"] == "closed"

            # Retrying the same task ID uses its existing attempt idempotently.
            replayed = await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Sessionless edit",
                    scopes=["docs/a.md"],
                    task_id="oneshot-1",
                )
            )
            assert replayed["task"]["task_id"] == "oneshot-1"
            assert replayed["task"]["attempt"] == 1
            assert replayed["task"]["session_id"] == session_id
            assert replayed["execution"] == "published"

            # When publication needs recovery (operator_attention), the one-shot
            # session stays available (not closed).
            checkout = service.store.get_checkout(
                service.store.get_session(session_id).checkout_id  # type: ignore[union-attr]
            )
            assert checkout is not None
            recovery_session = service._one_shot_session(checkout, {})
            recovery_task = service.store.create_task(
                repository_id=checkout.repository_id,
                task_id="oneshot-recovery",
                title="Needs recovery",
                coordination_mode=service.settings.coordination_mode,
                session_id=recovery_session.session_id,
                workspace_execution=True,
            )
            recovery_launch = service.store.save_execution_launch(
                task_id=recovery_task.task_id,
                attempt=recovery_task.attempt,
                driver="coding_agent",
                instructions="Needs recovery",
                interactive=False,
                parameters={"one_shot_session": True},
            )
            reg = service.physical_authority.regime(repo)
            rec_exec = service.store.create_workspace_execution(
                task_id=recovery_task.task_id,
                attempt=recovery_task.attempt,
                session_id=recovery_session.session_id,
                workspace_id=recovery_session.workspace_id or "",
                scopes=(),
                physical_key=str(reg["physical_key"]),
                regime_generation=int(reg["generation"]),
                driver="coding_agent",
                worktree_path=str(repo.resolve()),
                base_oid="a" * 40,
                boot_id=service.boot_id,
            )
            with service.store.connection() as conn:
                conn.execute(
                    "UPDATE workspace_executions SET state='operator_attention' "
                    "WHERE execution_id=?",
                    (rec_exec.execution_id,),
                )
                conn.commit()
            service._close_one_shot_if_settled(recovery_task, recovery_launch)
            sess2 = await service.handle(
                _request("session.show", session_id=recovery_session.session_id)
            )
            assert sess2["session"]["state"] == "active"
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())


def test_rows3_and_4_legacy_contracts_refuse_before_creating_anything(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    """ADR 0011 Rows 3 & 4: claim-only, exclusive, fixture-write, legacy drivers."""
    repo = repository_factory(tmp_path / "repo", {"docs/a.md": "base\n"})

    async def scenario() -> None:
        service = _service(tmp_path, claim_free_first_registration=True)
        service.initialize()
        try:
            await service.handle(_request("repo.add", path=str(repo)))

            def counts() -> tuple[int, int, int]:
                with service.store.connection() as conn:
                    return (
                        int(conn.execute("SELECT count(*) FROM tasks").fetchone()[0]),
                        int(conn.execute("SELECT count(*) FROM claims").fetchone()[0]),
                        int(
                            conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
                        ),
                    )

            assert counts() == (0, 0, 0)

            # Row 3a: --claim-only refuses before creating any task, claim, or session.
            with pytest.raises(LlmCoordError) as claim_only_err:
                await service.handle(
                    _request(
                        "task.run",
                        path=str(repo),
                        title="Claim only reserve",
                        scopes=["docs/a.md"],
                        claim_only=True,
                    )
                )
            assert claim_only_err.value.code is ErrorCode.EXECUTION_CONTRACT_UNSUPPORTED
            assert counts() == (0, 0, 0)

            # Row 3b: exclusive reservation refuses and never becomes advisory.
            for extra in ({"exclusive": True}, {"scheduling_mode": "exclusive"}):
                with pytest.raises(LlmCoordError) as excl_err:
                    await service.handle(
                        _request(
                            "task.run",
                            path=str(repo),
                            title="Exclusive reserve",
                            scopes=["docs/a.md"],
                            **extra,
                        )
                    )
                assert excl_err.value.code is ErrorCode.EXECUTION_CONTRACT_UNSUPPORTED
                assert counts() == (0, 0, 0)

            # Row 4a: --fixture-write refuses before creating any task/session/claim.
            with pytest.raises(LlmCoordError) as fix_err:
                await service.handle(
                    _request(
                        "task.run",
                        path=str(repo),
                        title="Fixture write",
                        scopes=["docs/a.md"],
                        fixture_writes=["docs/a.md=legacy\n"],
                    )
                )
            assert fix_err.value.code is ErrorCode.EXECUTION_CONTRACT_UNSUPPORTED
            assert counts() == (0, 0, 0)

            # Row 4b: non-shared-capable driver refuses before creating anything.
            from llm_cli.agent.driver import DriverCapabilities
            from llm_cli.agent.registry import DriverRegistration

            orig_reg = service.drivers._registrations["coding_agent"]
            service.drivers._registrations["coding_agent"] = DriverRegistration(
                capabilities=DriverCapabilities(
                    shared_workspace=False,
                    resumable=False,
                    enforces_scope=False,
                ),
                factory=orig_reg.factory,
            )
            try:
                with pytest.raises(LlmCoordError) as drv_err:
                    await service.handle(
                        _request(
                            "task.run",
                            path=str(repo),
                            title="Legacy driver task",
                            scopes=["docs/a.md"],
                        )
                    )
                assert drv_err.value.code is ErrorCode.EXECUTION_CONTRACT_UNSUPPORTED
                assert counts() == (0, 0, 0)
            finally:
                service.drivers._registrations["coding_agent"] = orig_reg
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())


def test_rows5_and_6_claim_commands_inspection_status_and_reconcile(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    """ADR 0011 Rows 5 & 6: legacy claim syntax, reconcile skip, status origin."""
    repo = repository_factory(tmp_path / "repo", {"app.py": "VALUE = 1\n"})

    # Legacy CLI syntax for claim renew / release / reconcile remains parseable.
    parser = build_parser()
    assert parser.parse_args(["claim", "reconcile"]).claim_command == "reconcile"
    assert (
        parser.parse_args(
            ["claim", "release", "claim-x", "--reason", "done"]
        ).claim_command
        == "release"
    )
    assert (
        parser.parse_args(
            ["claim", "renew", "claim-x", "--task", "t1", "--fence", "1"]
        ).claim_command
        == "renew"
    )

    async def scenario() -> None:
        service = _service(tmp_path, claim_free_first_registration=True)
        service.initialize()
        try:
            await service.handle(_request("repo.add", path=str(repo)))

            # Row 5: ID-based claim mutations require a compatible legacy record.
            with pytest.raises(LlmCoordError) as rel_err:
                await service.handle(
                    _request("claim.release", claim_id="claim_nonexistent", reason="x")
                )
            assert rel_err.value.code is ErrorCode.CLAIM_STALE

            with pytest.raises(LlmCoordError) as ren_err:
                await service.handle(
                    _request(
                        "claim.renew",
                        task_id="task_x",
                        claim_id="claim_nonexistent",
                        fencing_token=1,
                        attempt=1,
                    )
                )
            assert ren_err.value.code is ErrorCode.CLAIM_STALE

            # Reconciliation skips workspace checkouts and grants no waiter.
            reconciled = await service.handle(_request("claim.reconcile"))
            assert list(reconciled["expired_claim_ids"]) == []
            assert list(reconciled["activated"]) == []

            # Row 6: inspection stays available, new workspace has no claims,
            # and workspace status reports first_registration origin.
            assert await service.handle(_request("claim.list", path=str(repo))) == []
            with pytest.raises(LlmCoordError) as show_err:
                await service.handle(_request("claim.show", claim_id="claim_none"))
            assert show_err.value.code is ErrorCode.CLAIM_STALE

            ws_status = await service.handle(
                _request("workspace.status", path=str(repo))
            )
            assert ws_status["regime"] == "workspace"
            assert ws_status["regime_origin"] == "first_registration"
            assert isinstance(ws_status["first_registration_id"], str)
            assert ws_status["authority"]["regime"] == "workspace"
            assert ws_status["authority"]["regime_origin"] == "first_registration"
            assert (
                ws_status["authority"]["first_registration_id"]
                == ws_status["first_registration_id"]
            )
            assert ws_status["authority"]["execution_contract"] == "workspace_v1"
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())


def test_row7_task_apply_undo_retry_and_recovery_without_legacy_refs(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
    git_run: Callable[..., str],
) -> None:
    """ADR 0011 Row 7: workspace apply/undo/retry/recover, no legacy refs."""
    repo = repository_factory(tmp_path / "repo", {"app.py": "VALUE = 1\n"})

    async def scenario() -> None:
        service = _service(tmp_path, claim_free_first_registration=True)
        service.initialize()
        service.providers.register(
            "scripted",
            lambda _m, **_kw: _edit_provider("app.py", "VALUE = 42\n"),
        )
        try:
            await service.handle(_request("repo.add", path=str(repo)))
            secret = "row7-secret"
            creds = {"session_id": "sess-row7", "resume_secret": secret}
            opened = await service.handle(
                _request(
                    "session.open",
                    path=str(repo),
                    session_id=creds["session_id"],
                    workspace="shared",
                    mode="normal",
                    resume_token_hash=hashlib.sha256(secret.encode()).hexdigest(),
                )
            )
            await service.handle(
                _request("session.ack", **creds, sequence=opened["bootstrap_sequence"])
            )
            await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Propose change",
                    scopes=["app.py"],
                    task_id="row7-task",
                    mode="normal",
                    **creds,
                )
            )
            settled = await _wait_for_task(service, "row7-task")
            assert settled["state"] == "awaiting_review"
            diff = await service.handle(_request("task.diff", task_id="row7-task"))
            assert "VALUE = 42" in str(diff)

            # Apply and undo use workspace bases and validation.
            applied = await service.handle(_request("task.apply", task_id="row7-task"))
            assert applied["state"] == "published"
            assert (repo / "app.py").read_text() == "VALUE = 42\n"

            undone = await service.handle(_request("task.undo", task_id="row7-task"))
            assert undone["state"] == "published"
            assert undone["source_task_id"] == "row7-task"
            assert (repo / "app.py").read_text() == "VALUE = 1\n"
            shown = await service.handle(_request("task.show", task_id="row7-task"))
            assert shown["workflow_status"] == "undone"

            # Conversation task retry refuses cleanly by retained contract.
            with pytest.raises(LlmCoordError) as retry_err:
                await service.handle(_request("task.retry", task_id="row7-task"))
            assert retry_err.value.code is ErrorCode.TASK_NOT_MUTABLE

            # Recovery stays available and succeeds cleanly.
            recovered = await service.handle(_request("task.recover"))
            assert recovered["blocking_task_ids"] == []

            # No legacy Git task ref was manufactured.
            refs = git_run(repo, "for-each-ref", "refs/llm-coord/tasks")
            assert refs.strip() == ""
            await service.handle(_request("session.close", **creds))
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())


def test_rows8_9_10_cutover_commands_and_authority_prune_on_first_registration(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    """ADR 0011 Rows 8, 9 & 10: cutover commands and authority prune."""
    repo = repository_factory(tmp_path / "repo", {"app.py": "VALUE = 1\n"})
    authority_root = tmp_path / "physical-authority" / "v1"
    service = _service(
        tmp_path,
        profile="alpha",
        authority_root=authority_root,
        claim_free_first_registration=True,
    )
    service.initialize()
    loop = asyncio.new_event_loop()
    try:
        client = _SyncServiceClient(service, loop)
        client.call("repo.add", {"path": str(repo)})
        parser = build_parser()

        # Row 8: plan/status/export report already-workspace + first_registration
        # origin, empty legacy inventory, and no pending conversion.
        plan_json = dispatch(
            parser.parse_args(["--json", "workspace", "cutover", "plan", str(repo)]),
            cast(DaemonClient, client),
        )
        assert plan_json["regime"] == "workspace"
        assert plan_json["regime_origin"] == "first_registration"
        assert plan_json["already_initialized"] is True
        assert plan_json["pending_conversion"] is False
        assert plan_json["ready"] is False
        assert plan_json["claims"] == []
        assert plan_json["dispositions"] == []
        first_reg_id = plan_json["first_registration_id"]
        assert isinstance(first_reg_id, str)

        plan_text = dispatch(
            parser.parse_args(["workspace", "cutover", "plan", str(repo)]),
            cast(DaemonClient, client),
        )
        assert "Origin: first_registration" in plan_text
        assert "already initialized in workspace regime" in plan_text

        cutover_status = dispatch(
            parser.parse_args(["--json", "workspace", "cutover", "status", str(repo)]),
            cast(DaemonClient, client),
        )
        assert cutover_status["regime"] == "workspace"
        assert cutover_status["regime_origin"] == "first_registration"
        assert cutover_status["first_registration_id"] == first_reg_id
        assert cutover_status["already_initialized"] is True
        assert cutover_status["pending_conversion"] is False
        assert cutover_status["current_intent"] is None

        export_file = tmp_path / "export.json"
        exported = dispatch(
            parser.parse_args(
                [
                    "--json",
                    "workspace",
                    "cutover",
                    "export",
                    str(repo),
                    "--out",
                    str(export_file),
                ]
            ),
            cast(DaemonClient, client),
        )
        assert exported["metadata_only"] is True
        import json

        envelope = json.loads(export_file.read_text())
        assert envelope["regime"] == "workspace"
        assert envelope["regime_origin"] == "first_registration"
        assert envelope["already_initialized"] is True
        assert envelope["pending_conversion"] is False
        assert envelope["claims"] == []
        assert envelope["publication_refs"] == []

        # Row 9: apply / resume / recovery refuse cleanly without creating any
        # fictitious migration intent.
        for argv in (
            [
                "workspace",
                "cutover",
                "apply",
                str(repo),
                "--checkpoint",
                "a" * 64,
            ],
            [
                "workspace",
                "cutover",
                "resume",
                str(repo),
                "--intent",
                "cutover_fake",
                "--checkpoint",
                "a" * 64,
            ],
            [
                "workspace",
                "cutover",
                "recovery",
                str(repo),
                "--intent",
                "cutover_fake",
                "--checkpoint",
                "a" * 64,
            ],
        ):
            with pytest.raises(LlmCoordError) as err:
                dispatch(parser.parse_args(argv), cast(DaemonClient, client))
            assert err.value.code is ErrorCode.CUTOVER_BLOCKED
            assert "first registration" in err.value.message
            assert err.value.details is not None
            assert err.value.details["already_initialized"] is True

        with service.store.connection() as conn:
            assert (
                conn.execute("SELECT count(*) FROM cutover_intents").fetchone()[0] == 0
            )
            assert (
                conn.execute("SELECT count(*) FROM cutover_dispositions").fetchone()[0]
                == 0
            )

        # Row 10: workspace authority prune preserves regime decision across idle
        # release, restart, profile changes, and path renames.
        service.physical_authority.release_idle(force=True)
        service.close()

        moved = tmp_path / "repo-renamed"
        repo.rename(moved)

        peer = _service(
            tmp_path,
            profile="beta",
            authority_root=authority_root,
            claim_free_first_registration=False,
        )
        peer.initialize()
        try:
            peer_client = _SyncServiceClient(peer, loop)
            pruned = dispatch(
                parser.parse_args(
                    [
                        "--json",
                        "workspace",
                        "authority",
                        "prune",
                        "--apply",
                        "--include-unrecorded",
                        "--include-other-profiles",
                    ]
                ),
                cast(DaemonClient, peer_client),
            )
            assert len(pruned["records"]) == 1
            assert pruned["records"][0]["reason"] == "regime_tombstone"
            assert pruned["records"][0]["removed"] is False

            # After rename and profile switch, regime decision is preserved!
            peer_client.call("repo.add", {"path": str(moved)})
            peer_status = peer_client.call("workspace.status", {"path": str(moved)})
            assert peer_status["regime"] == "workspace"
            assert peer_status["regime_origin"] == "first_registration"
            assert peer_status["first_registration_id"] == first_reg_id
        finally:
            peer.close()
    finally:
        loop.close()


def test_pre_authority_upgrade_stays_legacy_while_clean_clone_gets_workspace(
    tmp_path: Path, git_run: Callable[..., str]
) -> None:
    """ADR 0011 safety test end-to-end through DaemonService with switch ON."""
    git_run(
        tmp_path, "clone", "--quiet", str(FIXTURE / "repository.bundle"), "repository"
    )
    old_repo = tmp_path / "repository"
    git_run(
        old_repo,
        "remote",
        "set-url",
        "origin",
        "https://example.invalid/loupe-upgrade.git",
    )
    git_run(
        tmp_path, "clone", "--quiet", str(FIXTURE / "repository.bundle"), "clean_clone"
    )
    clean_clone = tmp_path / "clean_clone"
    git_run(
        clean_clone,
        "remote",
        "set-url",
        "origin",
        "https://example.invalid/loupe-upgrade.git",
    )

    old_paths = _paths(tmp_path, "legacy-a2")
    _restore_profile(old_paths, tmp_path)

    async def scenario() -> None:
        service = _service(
            tmp_path,
            profile="empty-g7",
            claim_free_first_registration=True,
        )
        service.initialize()
        try:
            # Presenting the old pre-authority checkout first to an empty profile
            # with switch ON MUST keep it legacy (v1).
            await service.handle(
                _request("repo.add", profile="empty-g7", path=str(old_repo))
            )
            old_status = await service.handle(
                _request("workspace.status", profile="empty-g7", path=str(old_repo))
            )
            assert old_status["regime"] == "legacy"
            assert old_status["regime_origin"] == "legacy"

            # Separate clean clone with its own identity starts in workspace (v3).
            await service.handle(
                _request("repo.add", profile="empty-g7", path=str(clean_clone))
            )
            new_status = await service.handle(
                _request("workspace.status", profile="empty-g7", path=str(clean_clone))
            )
            assert new_status["regime"] == "workspace"
            assert new_status["regime_origin"] == "first_registration"
            assert isinstance(new_status["first_registration_id"], str)

            markers = {
                m["version"]
                for p in service.physical_authority.root.rglob("marker.json")
                if (m := private_read(p)) is not None
            }
            assert markers == {MARKER_VERSION_LEGACY, MARKER_VERSION_FIRST_REGISTRATION}
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())


def test_switch_off_service_preserves_legacy_behavior_and_writes_no_v3_markers(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    """With the G7 switch off, daemon flows stay legacy and never write v3 markers."""
    repo = repository_factory(tmp_path / "repo", {"app.py": "VALUE = 1\n"})

    async def scenario() -> None:
        service = _service(tmp_path, claim_free_first_registration=False)
        service.initialize()
        try:
            await service.handle(_request("repo.add", path=str(repo)))
            reserved = await service.handle(
                _request(
                    "task.run",
                    path=str(repo),
                    title="Legacy claim works when switch off",
                    scopes=["app.py"],
                    claim_only=True,
                )
            )
            assert reserved["claim"] is not None
            ws_status = await service.handle(
                _request("workspace.status", path=str(repo))
            )
            assert ws_status["regime"] == "legacy"
            assert ws_status["regime_origin"] == "legacy"
            markers = [
                private_read(p)
                for p in service.physical_authority.root.rglob("marker.json")
            ]
            assert markers and all(
                m is not None and m["version"] == MARKER_VERSION_LEGACY for m in markers
            )
            assert not list(
                service.physical_authority.root.rglob("first-registration.json")
            )
        finally:
            await service.drain()
            service.close()

    asyncio.run(scenario())
