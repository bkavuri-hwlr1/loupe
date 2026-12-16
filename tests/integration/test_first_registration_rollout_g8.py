"""G8 integration suite: ADR 0011 rollout, downgrade/rollback matrix, and 50k scale."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest
from test_shared_agent_execution import ScriptedProvider, _call, _finish, _tools

from llm_cli.cli.app import build_parser, dispatch
from llm_cli.config.models import DEFAULT_ISOLATED_SOURCE_MAX_PATHS, Settings
from llm_cli.daemon.service import DaemonService
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.paths import AppPaths
from llm_cli.protocol.client import DaemonClient
from llm_cli.protocol.envelopes import Request
from llm_cli.providers.base import ModelTurn, ToolCallResult
from llm_cli.workspace import authority
from llm_cli.workspace.authority import (
    MARKER_VERSION_CUTOVER,
    MARKER_VERSION_FIRST_REGISTRATION,
    MARKER_VERSION_LEGACY,
    PhysicalCheckout,
)
from llm_cli.workspace.installation import private_read


def _request(method: str, profile: str = "alpha", **params: Any) -> Request:
    return Request.create(
        request_id=f"req-{profile}-{method}",
        method=method,
        params=params,
        profile_id=profile,
    )


def _paths(tmp_path: Path, profile: str) -> AppPaths:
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
    profile: str = "alpha",
    authority_root: Path | None = None,
    claim_free_first_registration: bool = False,
    boot_id: str | None = None,
    first_registration_fault: Callable[[str], None] | None = None,
) -> DaemonService:
    paths = _paths(tmp_path, profile)
    service = DaemonService(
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
    if first_registration_fault is not None:
        service.physical_authority._first_registration_fault = first_registration_fault
    return service


async def _wait_for_task(
    service: DaemonService,
    task_id: str,
    *,
    profile: str = "alpha",
    timeout: float = 60.0,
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
        view = await service.handle(_request("task.show", profile, task_id=task_id))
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


def _physical_key(repo: Path) -> str:
    physical = PhysicalCheckout.inspect(repo)
    try:
        return physical.key
    finally:
        physical.close()


async def _open_session(
    service: DaemonService,
    repo: Path,
    *,
    profile: str,
    session_id: str,
    secret: str,
    workspace: str = "shared",
    mode: str = "auto",
) -> dict[str, Any]:
    opened = await service.handle(
        _request(
            "session.open",
            profile,
            path=str(repo),
            session_id=session_id,
            workspace=workspace,
            mode=mode,
            resume_token_hash=hashlib.sha256(secret.encode()).hexdigest(),
        )
    )
    await service.handle(
        _request(
            "session.ack",
            profile,
            session_id=session_id,
            resume_secret=secret,
            sequence=opened["bootstrap_sequence"],
        )
    )
    return {"session_id": session_id, "resume_secret": secret}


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


class _InjectedCrash(RuntimeError):
    """Simulated crash at a first-registration persistence boundary."""


def test_upgrade_downgrade_rollback_and_reupgrade_matrix(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ADR 0011 rollout, downgrade, rollback release, and re-upgrade."""
    authority_root = tmp_path / "physical-authority" / "v1"
    legacy_repo = repository_factory(tmp_path / "legacy", {"legacy.py": "V = 1\n"})
    cutover_repo = repository_factory(tmp_path / "cutover", {"cutover.py": "V = 1\n"})
    v3_repo = repository_factory(
        tmp_path / "first_reg",
        {
            "shared.py": "S = 1\n",
            "iso.py": "I = 1\n",
            "oneshot.py": "O = 0\n",
            "peer.py": "P = 0\n",
        },
    )
    missing_repo = repository_factory(tmp_path / "missing", {"missing.py": "M = 1\n"})
    raced_repo = repository_factory(tmp_path / "raced", {"raced.py": "R = 1\n"})
    crashed_repo = repository_factory(tmp_path / "crashed", {"crash.py": "C = 1\n"})
    brand_new_after_rollback = repository_factory(
        tmp_path / "post_rollback", {"new.py": "N = 1\n"}
    )

    creds_legacy = {"session_id": "sess-legacy", "resume_secret": "sec-legacy"}
    creds_cutover = {"session_id": "sess-cutover", "resume_secret": "sec-cutover"}
    creds_v3_shared = {"session_id": "sess-v3-shared", "resume_secret": "sec-v3-s"}
    creds_v3_iso = {"session_id": "sess-v3-iso", "resume_secret": "sec-v3-i"}

    async def phase_setup_and_upgrade() -> tuple[str, Path]:
        # 1. Pre-switch setup (claim_free_first_registration = False):
        #    (a) used legacy checkout with session history + held proposal,
        #    (b) converted cutover (v2) checkout,
        #    (d) bound checkout whose marker will go missing.
        alpha = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=False,
        )
        alpha.initialize()
        provider: list[ScriptedProvider] = [
            _edit_provider("legacy.py", "V = 2\n", summary="legacy done")
        ]
        alpha.providers.register("scripted", lambda _m, **_kw: provider[0])
        try:
            for repo in (legacy_repo, cutover_repo, missing_repo):
                await alpha.handle(_request("repo.add", path=str(repo)))

            # (a) Used legacy checkout: one completed task + one held proposal.
            await _open_session(
                alpha,
                legacy_repo,
                profile="alpha",
                session_id=creds_legacy["session_id"],
                secret=creds_legacy["resume_secret"],
                workspace="shared",
                mode="auto",
            )
            await alpha.handle(
                _request(
                    "task.run",
                    path=str(legacy_repo),
                    title="Legacy completed task",
                    scopes=["legacy.py"],
                    task_id="legacy-done",
                    **creds_legacy,
                )
            )
            assert (await _wait_for_task(alpha, "legacy-done"))["state"] == "completed"
            assert (legacy_repo / "legacy.py").read_text() == "V = 2\n"

            await alpha.handle(
                _request("session.set_mode", **creds_legacy, mode="normal")
            )
            provider[0] = _edit_provider(
                "legacy.py", "V = 3\n", summary="legacy held proposal"
            )
            await alpha.handle(
                _request(
                    "task.run",
                    path=str(legacy_repo),
                    title="Legacy held task",
                    scopes=["legacy.py"],
                    task_id="legacy-held",
                    **creds_legacy,
                )
            )
            assert (await _wait_for_task(alpha, "legacy-held"))[
                "state"
            ] == "awaiting_review"

            # (b) Cutover (v2) checkout.
            plan = await alpha.handle(
                _request("workspace.cutover.plan", path=str(cutover_repo))
            )
            assert plan["ready"] is True
            await alpha.handle(
                _request(
                    "workspace.cutover.apply",
                    path=str(cutover_repo),
                    checkpoint=plan["checkpoint"],
                    intent_id="g8-cutover-intent",
                    dispositions={},
                )
            )
            await _open_session(
                alpha,
                cutover_repo,
                profile="alpha",
                session_id=creds_cutover["session_id"],
                secret=creds_cutover["resume_secret"],
                workspace="shared",
                mode="auto",
            )
            provider[0] = _edit_provider("cutover.py", "V = 2\n", summary="cutover ok")
            await alpha.handle(
                _request(
                    "task.run",
                    path=str(cutover_repo),
                    title="Cutover task",
                    scopes=["cutover.py"],
                    task_id="cutover-1",
                    **creds_cutover,
                )
            )
            assert (await _wait_for_task(alpha, "cutover-1"))["state"] == "completed"

            # (d) Pin missing_repo once so binding exists, then remove its marker.
            with alpha.physical_authority.pin(missing_repo):
                pass
            alpha.physical_authority.release_idle(force=True)
            missing_key = _physical_key(missing_repo)
            (authority_root / "checkouts" / missing_key / "marker.json").unlink()
        finally:
            await alpha.drain()
            alpha.close()

        # 2. Enable claim_free_first_registration = True (upgrade to G7+):
        #    - Verify (a), (b), (d) retain their exact classifications/behaviors.
        #    - Initialize (c) genuinely new v3 checkout with shared + isolated sessions.
        alpha_on = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        alpha_on.initialize()
        provider2: list[ScriptedProvider] = [
            _edit_provider("shared.py", "S = 2\n", summary="v3 shared")
        ]
        alpha_on.providers.register("scripted", lambda _m, **_kw: provider2[0])
        try:
            # (d) Missing bound marker MUST fail closed even with switch ON.
            with pytest.raises(LlmCoordError) as miss_err:
                alpha_on.physical_authority.acquire(missing_repo)
            assert miss_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
            miss_status = await alpha_on.handle(
                _request("workspace.status", path=str(missing_repo))
            )
            assert miss_status["authority"]["state"] == "foreign_recovery"
            assert miss_status["authority"]["error"] == str(
                ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
            )

            # (c) Genuinely new checkout initializes in v3 first_registration.
            await alpha_on.handle(_request("repo.add", path=str(v3_repo)))
            v3_status = await alpha_on.handle(
                _request("workspace.status", path=str(v3_repo))
            )
            assert v3_status["regime"] == "workspace"
            assert v3_status["regime_origin"] == "first_registration"
            first_reg_id = cast(str, v3_status["first_registration_id"])
            assert first_reg_id.startswith("first_reg_")

            await _open_session(
                alpha_on,
                v3_repo,
                profile="alpha",
                session_id=creds_v3_shared["session_id"],
                secret=creds_v3_shared["resume_secret"],
                workspace="shared",
                mode="auto",
            )
            await alpha_on.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="v3 shared initial",
                    scopes=["shared.py"],
                    task_id="v3-shared-1",
                    **creds_v3_shared,
                )
            )
            assert (await _wait_for_task(alpha_on, "v3-shared-1"))[
                "state"
            ] == "completed"
            assert (v3_repo / "shared.py").read_text() == "S = 2\n"

            await _open_session(
                alpha_on,
                v3_repo,
                profile="alpha",
                session_id=creds_v3_iso["session_id"],
                secret=creds_v3_iso["resume_secret"],
                workspace="isolated",
                mode="auto",
            )
            provider2[0] = _edit_provider("iso.py", "I = 2\n", summary="v3 iso")
            await alpha_on.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="v3 iso initial",
                    scopes=["iso.py"],
                    task_id="v3-iso-1",
                    **creds_v3_iso,
                )
            )
            assert (await _wait_for_task(alpha_on, "v3-iso-1"))["state"] == "completed"
            assert (v3_repo / "iso.py").read_text() == "I = 2\n"
            iso_sess = alpha_on.store.get_session(creds_v3_iso["session_id"])
            assert iso_sess is not None and iso_sess.workspace_id is not None
            iso_ws = alpha_on.store.get_workspace(iso_sess.workspace_id)
            assert iso_ws is not None
            iso_tree = Path(iso_ws.canonical_path)
            assert iso_tree.exists()
            return first_reg_id, iso_tree
        finally:
            await alpha_on.drain()
            alpha_on.close()

    first_reg_id, iso_tree = asyncio.run(phase_setup_and_upgrade())

    # (e) Two-profile first-registration race + crash-boundary replay check.
    def race_worker(profile: str) -> tuple[str, str, str]:
        svc = _service(
            tmp_path,
            profile=profile,
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        svc.initialize()
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    with svc.physical_authority.pin(raced_repo):
                        reg = svc.physical_authority.regime(raced_repo)
                        result = (
                            str(reg["regime"]),
                            str(reg["regime_origin"]),
                            str(reg["first_registration_id"]),
                        )
                    svc.physical_authority.release_idle(force=True)
                    return result
                except LlmCoordError as exc:
                    if exc.code is ErrorCode.CHECKOUT_OWNED_BY_OTHER_PROFILE:
                        time.sleep(0.02)
                        continue
                    raise
            raise AssertionError("race timed out")
        finally:
            svc.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(race_worker, "race-a")
        f_b = pool.submit(race_worker, "race-b")
        res_a, res_b = f_a.result(timeout=35), f_b.result(timeout=35)
    assert res_a == res_b
    assert res_a[0] == "workspace" and res_a[1] == "first_registration"
    assert res_a[2].startswith("first_reg_")

    # Crash at persistence boundary (dirty marker saved), verify foreign refusal
    # and clean replay on restart.
    def fault_at_dirty(stage: str) -> None:
        if stage == "first_reg_dirty_marker_saved":
            raise _InjectedCrash("crash at dirty marker")

    crashed_svc = _service(
        tmp_path,
        profile="crash-owner",
        authority_root=authority_root,
        claim_free_first_registration=True,
        first_registration_fault=fault_at_dirty,
    )
    crashed_svc.initialize()
    try:
        with pytest.raises(_InjectedCrash):
            crashed_svc.physical_authority.acquire(crashed_repo)
    finally:
        crashed_svc.close()

    crash_key = _physical_key(crashed_repo)
    crash_journal = private_read(
        authority_root / "checkouts" / crash_key / "first-registration.json"
    )
    assert crash_journal is not None
    expected_crash_id = crash_journal["first_registration_id"]

    foreign_svc = _service(
        tmp_path,
        profile="crash-foreign",
        authority_root=authority_root,
        claim_free_first_registration=False,
    )
    foreign_svc.initialize()
    try:
        with pytest.raises(LlmCoordError) as f_err:
            foreign_svc.physical_authority.acquire(crashed_repo)
        assert f_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
    finally:
        foreign_svc.close()

    replayed_svc = _service(
        tmp_path,
        profile="crash-owner",
        authority_root=authority_root,
        claim_free_first_registration=False,
    )
    replayed_svc.initialize()
    try:
        with replayed_svc.physical_authority.pin(crashed_repo):
            crashed_reg = replayed_svc.physical_authority.regime(crashed_repo)
            assert crashed_reg["regime"] == "workspace"
            assert crashed_reg["regime_origin"] == "first_registration"
            assert crashed_reg["first_registration_id"] == expected_crash_id
        replayed_svc.physical_authority.release_idle(force=True)
    finally:
        replayed_svc.close()

    # 3. Simulate pre-0.1.0a6 (v1/v2-only reader) downgrade against the v3 checkout:
    #    refuses managed writes cleanly without deleting/corrupting v3 marker,
    #    SQLite ledger, or private isolated worktree.
    v3_key = _physical_key(v3_repo)
    v3_marker_path = authority_root / "checkouts" / v3_key / "marker.json"
    v3_journal_path = authority_root / "checkouts" / v3_key / "first-registration.json"
    v3_prov_path = authority_root / "provenance" / f"{v3_key}.json"
    v3_marker_before = v3_marker_path.read_bytes()
    v3_journal_before = v3_journal_path.read_bytes()
    v3_prov_before = v3_prov_path.read_bytes()
    assert iso_tree.exists() and (iso_tree / "iso.py").read_text() == "I = 2\n"

    real_parse = authority.parse_authority_marker
    real_origin = authority.marker_origin

    def pre_010a6_parse(raw: dict[str, Any]) -> authority.AuthorityMarker:
        if (
            isinstance(raw, dict)
            and raw.get("version") == MARKER_VERSION_FIRST_REGISTRATION
        ):
            raise authority.recovery_error("authority marker version is unsupported")
        return real_parse(raw)

    def pre_010a6_origin(marker: dict[str, Any] | None) -> authority.RegimeOrigin:
        if (
            marker is not None
            and marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION
        ):
            raise authority.recovery_error("authority marker version is unsupported")
        return real_origin(marker)

    async def phase_downgrade() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(authority, "parse_authority_marker", pre_010a6_parse)
            patch.setattr(authority, "marker_origin", pre_010a6_origin)
            downgraded = _service(
                tmp_path,
                profile="alpha",
                authority_root=authority_root,
                claim_free_first_registration=False,
            )
            downgraded.initialize()
            downgraded.providers.register(
                "scripted",
                lambda _m, **_kw: _edit_provider("shared.py", "BROKEN\n"),
            )
            try:
                # Managed access/writes to v3 checkout refuse cleanly.
                with pytest.raises(LlmCoordError) as acq_err:
                    downgraded.physical_authority.acquire(v3_repo)
                assert (
                    acq_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
                )

                with pytest.raises(LlmCoordError) as open_err:
                    await downgraded.handle(
                        _request(
                            "session.open",
                            path=str(v3_repo),
                            session_id="sess-blocked",
                            workspace="shared",
                            resume_token_hash=hashlib.sha256(b"blocked").hexdigest(),
                        )
                    )
                assert (
                    open_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
                )

                with pytest.raises(LlmCoordError) as run_err:
                    await downgraded.handle(
                        _request(
                            "task.run",
                            path=str(v3_repo),
                            title="Blocked downgrade task",
                            scopes=["shared.py"],
                            task_id="downgrade-blocked",
                            **creds_v3_shared,
                        )
                    )
                assert (
                    run_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
                )

                # v1 (legacy) and v2 (cutover) checkouts remain valid to v1/v2 reader.
                with downgraded.physical_authority.pin(legacy_repo):
                    assert (
                        downgraded.physical_authority.regime(legacy_repo)["regime"]
                        == "legacy"
                    )
                with downgraded.physical_authority.pin(cutover_repo):
                    assert (
                        downgraded.physical_authority.regime(cutover_repo)["regime"]
                        == "workspace"
                    )
            finally:
                await downgraded.drain()
                downgraded.close()

    asyncio.run(phase_downgrade())

    # Marker, journal, provenance, SQLite ledger, and private isolated worktree
    # are all byte-identical / intact after the refused downgrade interval.
    assert v3_marker_path.read_bytes() == v3_marker_before
    assert v3_journal_path.read_bytes() == v3_journal_before
    assert v3_prov_path.read_bytes() == v3_prov_before
    assert (v3_repo / "shared.py").read_text() == "S = 2\n"
    assert iso_tree.exists() and (iso_tree / "iso.py").read_text() == "I = 2\n"

    # 4. Re-upgrade immediately restores full operation across all checkouts.
    async def phase_reupgrade() -> None:
        upgraded = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        upgraded.initialize()
        provider: list[ScriptedProvider] = [
            _edit_provider("shared.py", "S = 3\n", summary="reupgrade shared")
        ]
        upgraded.providers.register("scripted", lambda _m, **_kw: provider[0])
        try:
            await upgraded.handle(_request("session.resume", **creds_v3_shared))
            await upgraded.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="Reupgraded shared task",
                    scopes=["shared.py"],
                    task_id="v3-reupgrade-shared",
                    **creds_v3_shared,
                )
            )
            assert (await _wait_for_task(upgraded, "v3-reupgrade-shared"))[
                "state"
            ] == "completed"
            assert (v3_repo / "shared.py").read_text() == "S = 3\n"

            await upgraded.handle(_request("session.resume", **creds_v3_iso))
            provider[0] = _edit_provider(
                "iso.py", "I = 3\n", summary="reupgrade isolated"
            )
            await upgraded.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="Reupgraded isolated task",
                    scopes=["iso.py"],
                    task_id="v3-reupgrade-iso",
                    **creds_v3_iso,
                )
            )
            assert (await _wait_for_task(upgraded, "v3-reupgrade-iso"))[
                "state"
            ] == "completed"
            assert (v3_repo / "iso.py").read_text() == "I = 3\n"

            # Legacy checkout retained its held proposal and applies it cleanly.
            await upgraded.handle(_request("session.resume", **creds_legacy))
            applied = await upgraded.handle(
                _request("task.apply", task_id="legacy-held")
            )
            assert applied["state"] == "published"
            assert (legacy_repo / "legacy.py").read_text() == "V = 3\n"

            # Cutover checkout operates cleanly.
            await upgraded.handle(_request("session.resume", **creds_cutover))
            provider[0] = _edit_provider(
                "cutover.py", "V = 3\n", summary="reupgrade cutover"
            )
            await upgraded.handle(
                _request(
                    "task.run",
                    path=str(cutover_repo),
                    title="Reupgraded cutover task",
                    scopes=["cutover.py"],
                    task_id="cutover-reupgrade",
                    **creds_cutover,
                )
            )
            assert (await _wait_for_task(upgraded, "cutover-reupgrade"))[
                "state"
            ] == "completed"
            assert (cutover_repo / "cutover.py").read_text() == "V = 3\n"
        finally:
            await upgraded.drain()
            upgraded.close()

    asyncio.run(phase_reupgrade())

    # 5. 0.1.0a6 rollback-release (workspace_claim_free_first_registration=False):
    #    - existing v3 checkout operates end-to-end (shared, isolated, one-shot,
    #      status/cutover status, cross-profile handoff, restart, authority prune)
    #    - brand-new checkout starts in legacy (v1).
    async def phase_rollback_release() -> None:
        rollback = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=False,
        )
        assert rollback.settings.workspace_claim_free_first_registration is False
        rollback.initialize()
        provider: list[ScriptedProvider] = [
            _edit_provider("shared.py", "S = 4\n", summary="rollback shared")
        ]
        rollback.providers.register("scripted", lambda _m, **_kw: provider[0])
        try:
            # 5a. Shared session edits + publication (auto) and normal apply/undo.
            await rollback.handle(_request("session.resume", **creds_v3_shared))
            await rollback.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="Rollback shared edit",
                    scopes=["shared.py"],
                    task_id="v3-rollback-shared",
                    **creds_v3_shared,
                )
            )
            assert (await _wait_for_task(rollback, "v3-rollback-shared"))[
                "state"
            ] == "completed"
            assert (v3_repo / "shared.py").read_text() == "S = 4\n"

            await rollback.handle(
                _request("session.set_mode", **creds_v3_shared, mode="normal")
            )
            provider[0] = _edit_provider(
                "shared.py", "S = 5\n", summary="rollback held"
            )
            await rollback.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="Rollback normal edit",
                    scopes=["shared.py"],
                    task_id="v3-rollback-held",
                    **creds_v3_shared,
                )
            )
            assert (await _wait_for_task(rollback, "v3-rollback-held"))[
                "state"
            ] == "awaiting_review"
            applied_rb = await rollback.handle(
                _request("task.apply", task_id="v3-rollback-held")
            )
            assert applied_rb["state"] == "published"
            assert (v3_repo / "shared.py").read_text() == "S = 5\n"
            undone_rb = await rollback.handle(
                _request("task.undo", task_id="v3-rollback-held")
            )
            assert undone_rb["state"] == "published"
            assert (v3_repo / "shared.py").read_text() == "S = 4\n"
            await rollback.handle(
                _request("session.set_mode", **creds_v3_shared, mode="auto")
            )

            # 5b. Isolated session sync + publication.
            await rollback.handle(_request("session.resume", **creds_v3_iso))
            provider[0] = _edit_provider("iso.py", "I = 4\n", summary="rollback iso")
            await rollback.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="Rollback iso edit",
                    scopes=["iso.py"],
                    task_id="v3-rollback-iso",
                    **creds_v3_iso,
                )
            )
            assert (await _wait_for_task(rollback, "v3-rollback-iso"))[
                "state"
            ] == "completed"
            assert (v3_repo / "iso.py").read_text() == "I = 4\n"

            # 5c. Sessionless one-shot loupe run on v3 checkout under rollback.
            provider[0] = _edit_provider(
                "oneshot.py", "O = 1\n", summary="rollback oneshot"
            )
            oneshot = await rollback.handle(
                _request(
                    "task.run",
                    path=str(v3_repo),
                    title="Rollback oneshot",
                    scopes=["oneshot.py"],
                    task_id="v3-rollback-oneshot",
                )
            )
            assert oneshot["claim"] is None
            assert oneshot["execution_contract"] == "workspace_v1"
            oneshot_settled = await _wait_for_task(rollback, "v3-rollback-oneshot")
            assert oneshot_settled["state"] == "completed"
            await rollback.drain()
            assert (v3_repo / "oneshot.py").read_text() == "O = 1\n"
            assert oneshot_settled["session_id"].startswith("oneshot_")
            oneshot_sess = await rollback.handle(
                _request("session.show", session_id=oneshot_settled["session_id"])
            )
            assert oneshot_sess["session"]["state"] == "closed"
            claims_v3 = await rollback.handle(_request("claim.list", path=str(v3_repo)))
            assert claims_v3 == []

            # 5d. workspace status & cutover status report workspace/first_registration.
            ws_status = await rollback.handle(
                _request("workspace.status", path=str(v3_repo))
            )
            assert ws_status["regime"] == "workspace"
            assert ws_status["regime_origin"] == "first_registration"
            assert ws_status["first_registration_id"] == first_reg_id

            # 5e. Cross-profile clean handoff under rollback (beta also default False).
            rollback.physical_authority.release_idle(force=True)
            beta = _service(
                tmp_path,
                profile="beta",
                authority_root=authority_root,
                claim_free_first_registration=False,
            )
            beta.initialize()
            beta.providers.register(
                "scripted",
                lambda _m, **_kw: _edit_provider("peer.py", "P = 1\n", summary="peer"),
            )
            try:
                await beta.handle(
                    _request("repo.add", profile="beta", path=str(v3_repo))
                )
                creds_beta = await _open_session(
                    beta,
                    v3_repo,
                    profile="beta",
                    session_id="sess-beta-v3",
                    secret="sec-beta-v3",
                    workspace="shared",
                    mode="auto",
                )
                await beta.handle(
                    _request(
                        "task.run",
                        profile="beta",
                        path=str(v3_repo),
                        title="Beta edit on v3",
                        scopes=["peer.py"],
                        task_id="v3-beta-1",
                        **creds_beta,
                    )
                )
                assert (await _wait_for_task(beta, "v3-beta-1", profile="beta"))[
                    "state"
                ] == "completed"
                assert (v3_repo / "peer.py").read_text() == "P = 1\n"
                assert (
                    await beta.handle(
                        _request("claim.list", profile="beta", path=str(v3_repo))
                    )
                    == []
                )
                await beta.handle(
                    _request("session.close", profile="beta", **creds_beta)
                )
                beta.physical_authority.release_idle(force=True)
            finally:
                await beta.drain()
                beta.close()

            with rollback.physical_authority.pin(v3_repo):
                with rollback.store.connection() as conn:
                    handoffs = [
                        json.loads(r[0])
                        for r in conn.execute(
                            "SELECT e.payload_json FROM checkout_events e "
                            "JOIN checkouts c USING(checkout_id) "
                            "WHERE c.canonical_path=? "
                            "AND e.event_type='checkout.authority_handoff'",
                            (str(v3_repo),),
                        ).fetchall()
                    ]
                assert any(
                    h.get("history_gap") and h.get("previous_profile") == "beta"
                    for h in handoffs
                ), handoffs

            # 5g. Brand-new physical checkout opened under rollback starts legacy.
            await rollback.handle(
                _request("repo.add", path=str(brand_new_after_rollback))
            )
            new_status = await rollback.handle(
                _request("workspace.status", path=str(brand_new_after_rollback))
            )
            assert new_status["regime"] == "legacy"
            assert new_status["regime_origin"] == "legacy"
            assert new_status["authority"]["execution_contract"] == "claim_backed_v1"
            reserved = await rollback.handle(
                _request(
                    "task.run",
                    path=str(brand_new_after_rollback),
                    title="Post-rollback new checkout stays legacy",
                    scopes=["new.py"],
                    claim_only=True,
                )
            )
            assert reserved["claim"] is not None
            new_marker = private_read(
                authority_root
                / "checkouts"
                / _physical_key(brand_new_after_rollback)
                / "marker.json"
            )
            assert (
                new_marker is not None
                and new_marker["version"] == MARKER_VERSION_LEGACY
            )
        finally:
            await rollback.drain()
            rollback.close()

    asyncio.run(phase_rollback_release())

    # 5f. Daemon restart under rollback + CLI status/cutover status + authority prune.
    rollback_restarted = _service(
        tmp_path,
        profile="alpha",
        authority_root=authority_root,
        claim_free_first_registration=False,
    )
    rollback_restarted.initialize()
    rollback_restarted.providers.register(
        "scripted",
        lambda _m, **_kw: _edit_provider("shared.py", "S = 6\n", summary="restarted"),
    )
    loop = asyncio.new_event_loop()
    try:
        client = _SyncServiceClient(rollback_restarted, loop)
        parser = build_parser()

        ws_cli = dispatch(
            parser.parse_args(["--json", "workspace", "status", str(v3_repo)]),
            cast(DaemonClient, client),
        )
        assert ws_cli["regime"] == "workspace"
        assert ws_cli["regime_origin"] == "first_registration"
        assert ws_cli["first_registration_id"] == first_reg_id

        cutover_cli = dispatch(
            parser.parse_args(
                ["--json", "workspace", "cutover", "status", str(v3_repo)]
            ),
            cast(DaemonClient, client),
        )
        assert cutover_cli["regime"] == "workspace"
        assert cutover_cli["regime_origin"] == "first_registration"
        assert cutover_cli["first_registration_id"] == first_reg_id

        client.call("session.resume", creds_v3_shared)
        client.call(
            "task.run",
            {
                "path": str(v3_repo),
                "title": "Restarted rollback task",
                "scopes": ["shared.py"],
                "task_id": "v3-rollback-restart",
                **creds_v3_shared,
            },
        )
        settled = loop.run_until_complete(
            _wait_for_task(rollback_restarted, "v3-rollback-restart")
        )
        assert settled["state"] == "completed"
        assert (v3_repo / "shared.py").read_text() == "S = 6\n"
        rollback_restarted.physical_authority.release_idle(force=True)
    finally:
        loop.run_until_complete(rollback_restarted.drain())
        rollback_restarted.close()
        loop.close()

    # Authority prune from an unrelated profile keeps the v3 tombstone intact.
    gamma = _service(
        tmp_path,
        profile="gamma",
        authority_root=authority_root,
        claim_free_first_registration=False,
    )
    gamma.initialize()
    prune_loop = asyncio.new_event_loop()
    try:
        gamma_client = _SyncServiceClient(gamma, prune_loop)
        prune_parser = build_parser()
        pruned = dispatch(
            prune_parser.parse_args(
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
            cast(DaemonClient, gamma_client),
        )
        v3_records = [
            r for r in pruned["records"] if r["physical_key"] == _physical_key(v3_repo)
        ]
        assert len(v3_records) == 1
        assert v3_records[0]["reason"] == "regime_tombstone"
        assert v3_records[0]["removed"] is False
    finally:
        prune_loop.run_until_complete(gamma.drain())
        gamma.close()
        prune_loop.close()

    final_v3_marker = private_read(v3_marker_path)
    assert (
        final_v3_marker is not None
        and final_v3_marker["version"] == MARKER_VERSION_FIRST_REGISTRATION
        and final_v3_marker["state"] == "clean"
        and final_v3_marker["first_registration_id"] == first_reg_id
    )
    cutover_marker = private_read(
        authority_root / "checkouts" / _physical_key(cutover_repo) / "marker.json"
    )
    assert (
        cutover_marker is not None
        and cutover_marker["version"] == MARKER_VERSION_CUTOVER
    )


@pytest.mark.admission_scale
@pytest.mark.parametrize("mode", ["shared", "isolated"])
def test_50k_first_registration_session_and_offline_drift_handoff(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
    mode: str,
) -> None:
    """50k-path first_registration checkout handles drift, restart, & handoff."""
    count = DEFAULT_ISOLATED_SOURCE_MAX_PATHS
    root = repository_factory(
        tmp_path, {f"src/{n // 1000:03}/{n:05}.py": "pass\n" for n in range(count)}
    )
    authority_root = tmp_path / "physical-authority" / "v1"
    credentials = {"session_id": "handoff-50k", "resume_secret": "handoff-50k-secret"}
    observed = ("src/000/00000.py", "src/000/00001.py", "new.py")

    async def run() -> None:
        service = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        service.providers.register(
            "scripted",
            lambda _m, **_kw: ScriptedProvider("handoff", [_finish()]),
        )
        service.initialize()
        try:
            await service.handle(_request("repo.add", path=str(root)))
            ws_status = await service.handle(
                _request("workspace.status", path=str(root))
            )
            assert ws_status["regime"] == "workspace"
            assert ws_status["regime_origin"] == "first_registration"
            first_reg_id = ws_status["first_registration_id"]
            assert isinstance(first_reg_id, str) and first_reg_id

            marker = private_read(
                authority_root / "checkouts" / _physical_key(root) / "marker.json"
            )
            assert (
                marker is not None
                and marker["version"] == MARKER_VERSION_FIRST_REGISTRATION
            )

            await _open_session(
                service,
                root,
                profile="alpha",
                session_id=credentials["session_id"],
                secret=credentials["resume_secret"],
                workspace=mode,
                mode="auto",
            )

            # 1. Initial task under first_registration (zero legacy claims).
            initial = await service.handle(
                _request(
                    "task.run",
                    path=str(root),
                    title="50k initial",
                    scopes=["src/000/00000.py"],
                    task_id="initial",
                    **credentials,
                )
            )
            assert initial["claim"] is None
            assert initial["execution_contract"] == "workspace_v1"
            assert (await _wait_for_task(service, "initial", timeout=180))[
                "state"
            ] == "completed"
            assert await service.handle(_request("claim.list", path=str(root))) == []

            # 2. Record observations in shared mode, release idle cleanly, apply
            #    offline drift (edit, delete, add) while unowned, then reacquire.
            if mode == "shared":
                for rel in observed:
                    await service.handle(
                        _request(
                            "workspace.read_file", **credentials, relative_path=rel
                        )
                    )
            service.physical_authority.release_idle(force=True)
            assert not service.physical_authority.is_owned(root)
            released_marker = private_read(
                authority_root / "checkouts" / _physical_key(root) / "marker.json"
            )
            assert (
                released_marker is not None
                and released_marker["version"] == MARKER_VERSION_FIRST_REGISTRATION
                and released_marker["state"] == "clean"
            )

            (root / observed[0]).write_text("changed\n")
            (root / observed[1]).unlink()
            if mode == "shared":
                (root / observed[2]).write_text("created\n")
                with (
                    service.physical_authority.pin(root),
                    service.store.connection() as db,
                ):
                    seen = {
                        row[0]
                        for row in db.execute(
                            "SELECT json_extract(payload_json, '$.path') "
                            "FROM checkout_events "
                            "WHERE event_type='workspace.external_changed'"
                        )
                    }
                assert seen == set(observed)

            idle_task = await service.handle(
                _request(
                    "task.run",
                    path=str(root),
                    title="50k after drift",
                    scopes=["src/000/00000.py"],
                    task_id="idle",
                    **credentials,
                )
            )
            assert idle_task["claim"] is None
            idle_settled = await _wait_for_task(service, "idle", timeout=180)
            assert idle_settled["state"] == "completed", [
                (e.event_type, e.payload)
                for e in service.store.list_task_events("idle")[-5:]
            ]
            if mode == "isolated":
                iso_sess = service.store.get_session(credentials["session_id"])
                assert iso_sess is not None and iso_sess.workspace_id is not None
                iso_ws = service.store.get_workspace(iso_sess.workspace_id)
                assert iso_ws is not None
                iso_root = Path(iso_ws.canonical_path)
                assert (iso_root / observed[0]).read_text() == "changed\n"
                assert not (iso_root / observed[1]).exists()
        finally:
            await service.drain()
            service.close()

        # 3. Restart daemon, resume session, run task, then close session cleanly.
        restarted = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        restarted.providers.register(
            "scripted",
            lambda _m, **_kw: ScriptedProvider("handoff", [_finish()]),
        )
        restarted.initialize()
        try:
            resumed = await restarted.handle(_request("session.resume", **credentials))
            assert resumed["session"]["session_id"] == credentials["session_id"]
            await restarted.handle(
                _request(
                    "task.run",
                    path=str(root),
                    title="50k after restart",
                    scopes=["src/000/00000.py"],
                    task_id="restart",
                    **credentials,
                )
            )
            assert (await _wait_for_task(restarted, "restart", timeout=180))[
                "state"
            ] == "completed"
            await restarted.handle(_request("session.close", **credentials))
            restarted.physical_authority.release_idle(force=True)
        finally:
            await restarted.drain()
            restarted.close()

        # 4. Add observed[2] (for isolated) and commit offline drift
        #    (49,999 original + 1 added = 50,000 paths) so the second profile's
        #    session admission runs right at the 50k limit, then hand off to
        #    beta, run a task, and hand back.
        if mode == "isolated":
            (root / observed[2]).write_text("created\n")
        git_run(root, "add", "-A")
        git_run(root, "commit", "-qm", "reconcile offline drift")
        beta = _service(
            tmp_path,
            profile="beta",
            authority_root=authority_root,
            claim_free_first_registration=False,
        )
        beta.providers.register(
            "scripted",
            lambda _m, **_kw: ScriptedProvider("handoff", [_finish()]),
        )
        beta.initialize()
        try:
            await beta.handle(_request("repo.add", profile="beta", path=str(root)))
            beta_status = await beta.handle(
                _request("workspace.status", profile="beta", path=str(root))
            )
            assert beta_status["regime"] == "workspace"
            assert beta_status["regime_origin"] == "first_registration"
            assert beta_status["first_registration_id"] == first_reg_id

            creds_beta = await _open_session(
                beta,
                root,
                profile="beta",
                session_id="handoff-50k-beta",
                secret="handoff-50k-beta-secret",
                workspace=mode,
                mode="auto",
            )
            beta_task = await beta.handle(
                _request(
                    "task.run",
                    profile="beta",
                    path=str(root),
                    title="50k beta handoff",
                    scopes=["src/000/00000.py"],
                    task_id="beta-handoff",
                    **creds_beta,
                )
            )
            assert beta_task["claim"] is None
            assert beta_task["execution_contract"] == "workspace_v1"
            assert (
                await _wait_for_task(beta, "beta-handoff", profile="beta", timeout=180)
            )["state"] == "completed"
            beta_claims = await beta.handle(
                _request("claim.list", profile="beta", path=str(root))
            )
            assert beta_claims == []
            await beta.handle(_request("session.close", profile="beta", **creds_beta))
            beta.physical_authority.release_idle(force=True)
        finally:
            await beta.drain()
            beta.close()

        # 5. Reacquire on alpha at 50k paths and run final task.
        alpha_final = _service(
            tmp_path,
            profile="alpha",
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        alpha_final.providers.register(
            "scripted",
            lambda _m, **_kw: ScriptedProvider("handoff", [_finish()]),
        )
        alpha_final.initialize()
        try:
            creds_final = await _open_session(
                alpha_final,
                root,
                profile="alpha",
                session_id="handoff-50k-final",
                secret="handoff-50k-final-secret",
                workspace=mode,
                mode="auto",
            )
            await alpha_final.handle(
                _request(
                    "task.run",
                    path=str(root),
                    title="50k after peer handoff",
                    scopes=["src/000/00000.py"],
                    task_id="after-handoff",
                    **creds_final,
                )
            )
            settled_final = await _wait_for_task(
                alpha_final, "after-handoff", timeout=180
            )
            assert settled_final["state"] == "completed", [
                (e.event_type, e.payload)
                for e in alpha_final.store.list_task_events("after-handoff")[-6:]
            ]
            final_status = await alpha_final.handle(
                _request("workspace.status", path=str(root))
            )
            assert final_status["first_registration_id"] == first_reg_id
            assert (
                await alpha_final.handle(_request("claim.list", path=str(root))) == []
            )
        finally:
            await alpha_final.drain()
            alpha_final.close()

    asyncio.run(run())
