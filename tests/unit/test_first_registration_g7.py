"""G7 unit tests: claim-free first registration, crash replay, races, and conflicts."""

from __future__ import annotations

import multiprocessing as mp
import shutil
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from llm_cli.config.loader import load_settings
from llm_cli.config.models import Settings
from llm_cli.config.operations import effective_config, set_config_value
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.git.inspect import inspect_repository
from llm_cli.paths import AppPaths
from llm_cli.storage.control import ControlStore
from llm_cli.workspace.authority import (
    MARKER_VERSION_FIRST_REGISTRATION,
    MARKER_VERSION_LEGACY,
    PhysicalAuthority,
    PhysicalCheckout,
    build_first_registration_journal,
    build_first_registration_marker,
    parse_authority_marker,
    parse_first_registration_journal,
)
from llm_cli.workspace.installation import (
    private_directory,
    private_read,
    private_write,
)
from llm_cli.workspace.regime import CutoverManager

_CRASH_STAGES = (
    "first_reg_journal_saved",
    "first_reg_provenance_saved",
    "first_reg_dirty_marker_saved",
    "first_reg_db_committed",
    "first_reg_clean_marker_saved",
)


def _paths(tmp_path: Path, profile: str, *, data_root: Path | None = None) -> AppPaths:
    base = data_root if data_root is not None else tmp_path / "data"
    return AppPaths.resolve(
        profile,
        environ={
            "LLM_COORD_CONFIG_HOME": str(tmp_path / "config"),
            "LLM_COORD_DATA_HOME": str(base),
            "LLM_COORD_STATE_HOME": str(tmp_path / "state"),
            "LLM_COORD_RUNTIME_DIR": str(tmp_path / "run"),
        },
        home=tmp_path,
    )


def _authority(
    tmp_path: Path,
    profile: str,
    *,
    authority_root: Path | None = None,
    data_root: Path | None = None,
    register_repo: Path | None = None,
    claim_free_first_registration: bool = False,
    fault: Callable[[str], None] | None = None,
) -> PhysicalAuthority:
    paths = _paths(tmp_path, profile, data_root=data_root)
    paths.ensure()
    store = ControlStore(paths.control_db)
    store.initialize()
    if register_repo is not None:
        info = inspect_repository(register_repo, profile_id=profile)
        registered = store.register_repository(
            repo_key=info.repo_key,
            display_name=profile,
            git_common_dir=str(info.common_git_dir),
            main_worktree_path=str(info.main_worktree),
            target_ref=info.target_ref,
            profile_id=profile,
            remote_identity=info.normalized_remote,
        )
        checkout = store.ensure_checkout(
            repository=registered,
            canonical_path=str(register_repo.resolve()),
            git_common_dir=str(info.common_git_dir),
        )
        store.ensure_shared_workspace(checkout)
    auth = PhysicalAuthority(
        store,
        profile,
        f"boot-{profile}",
        paths.socket,
        root=authority_root or (tmp_path / "authority" / "v1"),
        claim_free_first_registration=claim_free_first_registration,
        first_registration_fault=fault,
    )
    store.authority = auth
    return auth


def _physical_info(repo: Path) -> tuple[str, dict[str, Any]]:
    physical = PhysicalCheckout.inspect(repo)
    try:
        return physical.key, dict(physical.binding)
    finally:
        physical.close()


class _InjectedCrash(RuntimeError):
    """Simulated abrupt process crash at one named persistence boundary."""


def _race_worker(
    tmp_dir: str,
    profile: str,
    repo_dir: str,
    authority_dir: str,
    barrier: Any,
    out_queue: Any,
) -> None:
    tmp_path = Path(tmp_dir)
    repo = Path(repo_dir)
    authority_root = Path(authority_dir)
    auth = _authority(
        tmp_path,
        profile,
        authority_root=authority_root,
        claim_free_first_registration=True,
    )
    try:
        barrier.wait(timeout=15)
        for _ in range(100):
            try:
                with auth.pin(repo):
                    reg = auth.regime(repo)
                    out_queue.put(
                        (
                            profile,
                            "ok",
                            reg["regime"],
                            reg["regime_origin"],
                            reg["first_registration_id"],
                        )
                    )
                auth.release_idle(force=True)
                return
            except LlmCoordError as exc:
                if exc.code is ErrorCode.CHECKOUT_OWNED_BY_OTHER_PROFILE:
                    continue
                out_queue.put((profile, "error", str(exc.code), exc.message))
                return
        out_queue.put((profile, "timeout", "", ""))
    finally:
        auth.close()


def test_switch_defaults_off_and_config_roundtrips(tmp_path: Path) -> None:
    defaults = Settings()
    assert defaults.workspace_claim_free_first_registration is False

    config_file = tmp_path / "config.toml"
    assert load_settings(config_file).workspace_claim_free_first_registration is False

    set_config_value(
        config_file,
        profile_id="default",
        key="workspace.claim_free_first_registration",
        value="true",
    )
    loaded = load_settings(config_file)
    assert loaded.workspace_claim_free_first_registration is True
    shown = {
        item["key"]: item
        for item in effective_config(
            config_file,
            loaded,
            {"workspace.claim_free_first_registration": "config file"},
        )["settings"]
    }
    assert shown["workspace.claim_free_first_registration"] == {
        "key": "workspace.claim_free_first_registration",
        "value": True,
        "source": "config file",
    }

    config_file.write_text('[workspace]\nclaim_free_first_registration = "yes"\n')
    with pytest.raises(LlmCoordError) as exc:
        load_settings(config_file)
    assert exc.value.code is ErrorCode.CONFIG_INVALID


def test_switch_off_keeps_exact_pre_g7_behavior(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path / "fresh", {"app.py": "VALUE = 1\n"})
    auth = _authority(tmp_path, "alpha", claim_free_first_registration=False)
    try:
        assert auth.classify_checkout(repo).classification == "new"
        with auth.pin(repo):
            reg = auth.regime(repo)
            st = auth.status(repo)
            assert reg["regime"] == "legacy"
            assert reg["regime_origin"] == "legacy"
            assert reg["first_registration_id"] is None
            assert st["regime"] == "legacy"
            assert st["regime_origin"] == "legacy"
            assert st["execution_contract"] == "claim_backed_v1"
        key, _ = _physical_info(repo)
        marker = private_read(auth.root / "checkouts" / key / "marker.json")
        assert marker is not None
        assert marker["version"] == MARKER_VERSION_LEGACY
        assert not (auth.root / "checkouts" / key / "first-registration.json").exists()
        with auth.store.connection() as conn:
            assert (
                conn.execute("SELECT count(*) FROM checkout_regimes").fetchone()[0] == 0
            )
    finally:
        auth.close()


def test_switch_on_initializes_verified_new_checkout_and_readonly_never_decides(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
) -> None:
    repo = repository_factory(tmp_path / "fresh", {"app.py": "VALUE = 1\n"})
    linked = tmp_path / "linked"
    git_run(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    auth = _authority(tmp_path, "alpha", claim_free_first_registration=True)
    try:
        # Read-only discovery/status/classification must never choose a regime.
        assert auth.classify_checkout(repo).classification == "new"
        assert auth.regime(repo)["regime"] == "legacy"
        assert auth.status(repo)["regime"] == "legacy"
        assert CutoverManager(auth.store, auth).status(repo)["regime"] == "legacy"
        assert not (auth.root / "checkouts").exists()

        # First editable acquisition selects workspace and writes v3 marker + journal.
        with auth.pin(repo):
            reg = auth.regime(repo)
            assert reg["regime"] == "workspace"
            assert reg["regime_origin"] == "first_registration"
            assert reg["generation"] == 1
            assert reg["intent_id"] is None
            assert reg["checkpoint"] is None
            first_reg_id = reg["first_registration_id"]
            assert isinstance(first_reg_id, str)
            assert first_reg_id.startswith("first_reg_")

        key, binding = _physical_info(repo)
        journal_raw = private_read(
            auth.root / "checkouts" / key / "first-registration.json"
        )
        assert journal_raw is not None
        parsed_journal = parse_first_registration_journal(
            journal_raw, expected_key=key, expected_binding=binding
        )
        assert parsed_journal["first_registration_id"] == first_reg_id

        marker = private_read(auth.root / "checkouts" / key / "marker.json")
        assert marker is not None
        parsed_marker = parse_authority_marker(marker)
        assert parsed_marker.version == MARKER_VERSION_FIRST_REGISTRATION
        assert parsed_marker.state == "clean"
        assert parsed_marker.regime == "workspace"
        assert parsed_marker.regime_origin == "first_registration"
        assert parsed_marker.first_registration_id == first_reg_id

        prov = auth.provenance(repo)
        assert prov is not None
        assert prov.regime == "workspace"
        assert prov.regime_origin == "first_registration"
        assert prov.marker_version == MARKER_VERSION_FIRST_REGISTRATION
        assert prov.first_registration_id == first_reg_id

        # Symlink alias and branch switch keep the exact same physical decision.
        alias = tmp_path / "fresh_alias"
        alias.symlink_to(repo, target_is_directory=True)
        git_run(repo, "checkout", "-q", "-b", "feature")
        assert auth.regime(alias)["first_registration_id"] == first_reg_id
        assert auth.classify_checkout(alias).classification == "old"

        # Linked worktree has its own physical key and its own first_registration_id.
        with auth.pin(linked):
            linked_reg = auth.regime(linked)
            assert linked_reg["regime"] == "workspace"
            assert linked_reg["regime_origin"] == "first_registration"
            assert linked_reg["first_registration_id"] != first_reg_id
    finally:
        auth.close()


@pytest.mark.parametrize("stage", _CRASH_STAGES)
def test_crash_at_each_persistence_boundary_replays_to_same_decision(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    stage: str,
) -> None:
    repo = repository_factory(tmp_path / "repo", {"app.py": "VALUE = 1\n"})
    key, _ = _physical_info(repo)

    def inject(hit: str) -> None:
        if hit == stage:
            raise _InjectedCrash(f"crash at {stage}")

    crashed = _authority(
        tmp_path,
        "alpha",
        claim_free_first_registration=True,
        fault=inject,
    )
    try:
        with pytest.raises(_InjectedCrash):
            crashed.acquire(repo)
    finally:
        crashed.close()

    journal = private_read(crashed.root / "checkouts" / key / "first-registration.json")
    assert journal is not None
    expected_id = journal["first_registration_id"]
    expected_decided_at = journal["decided_at"]

    # Before replay: a crash must NEVER expose legacy or allow a foreign takeover
    # while the journal / dirty marker is unfinished.
    peer = _authority(
        tmp_path,
        "beta",
        authority_root=crashed.root,
        claim_free_first_registration=False,
    )
    try:
        if stage != "first_reg_clean_marker_saved":
            # Foreign profile cannot acquire an unfinished first-registration.
            with pytest.raises(LlmCoordError) as foreign_err:
                peer.acquire(repo)
            assert (
                foreign_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
            )
            assert foreign_err.value.details is not None
            assert foreign_err.value.details["owner_profile"] == "alpha"
            assert foreign_err.value.details["journal_locator"] == expected_id
            # Status identifies foreign_recovery & first_registration origin.
            peer_status = peer.status(repo)
            assert peer_status["state"] == "foreign_recovery"
            assert peer_status["regime"] == "workspace"
            assert peer_status["regime_origin"] == "first_registration"
            assert peer_status["first_registration_id"] == expected_id
            # Legacy is never exposed during crash interruption.
            if stage in {"first_reg_journal_saved", "first_reg_provenance_saved"}:
                with pytest.raises(LlmCoordError) as reg_err:
                    peer.regime(repo)
                assert (
                    reg_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
                )
            else:
                assert peer.regime(repo)["regime"] == "workspace"

        # Same profile restarts (even with switch toggled OFF!) and replays to
        # the exact same first-registration decision.
        restarted = _authority(
            tmp_path,
            "alpha",
            authority_root=crashed.root,
            claim_free_first_registration=False,
        )
        try:
            with restarted.pin(repo):
                reg = restarted.regime(repo)
                assert reg["regime"] == "workspace"
                assert reg["regime_origin"] == "first_registration"
                assert reg["first_registration_id"] == expected_id
            restarted.release_idle(force=True)

            marker = private_read(restarted.root / "checkouts" / key / "marker.json")
            assert marker is not None
            assert marker["version"] == MARKER_VERSION_FIRST_REGISTRATION
            assert marker["state"] == "clean"
            assert marker["first_registration_id"] == expected_id
            assert marker["decided_at"] == expected_decided_at
            with restarted.store.connection() as conn:
                row = conn.execute(
                    "SELECT regime, regime_origin, first_registration_id "
                    "FROM checkout_regimes WHERE physical_key=?",
                    (key,),
                ).fetchone()
                assert row is not None
                assert row["regime"] == "workspace"
                assert row["regime_origin"] == "first_registration"
                assert row["first_registration_id"] == expected_id
        finally:
            restarted.close()

        # After clean replay, peer (even with switch OFF!) adopts cleanly and
        # reconstructs its own local checkout_regimes row.
        with peer.pin(repo):
            peer_reg = peer.regime(repo)
            assert peer_reg["regime"] == "workspace"
            assert peer_reg["regime_origin"] == "first_registration"
            assert peer_reg["first_registration_id"] == expected_id
        with peer.store.connection() as conn:
            peer_row = conn.execute(
                "SELECT regime, regime_origin, first_registration_id "
                "FROM checkout_regimes WHERE physical_key=?",
                (key,),
            ).fetchone()
            assert peer_row is not None
            assert peer_row["regime"] == "workspace"
            assert peer_row["regime_origin"] == "first_registration"
            assert peer_row["first_registration_id"] == expected_id
    finally:
        peer.close()


def test_two_profiles_racing_first_registration_agree_across_processes(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path / "raced", {"app.py": "VALUE = 1\n"})
    authority_root = tmp_path / "authority" / "v1"
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue: Any = ctx.Queue()
    p1 = ctx.Process(
        target=_race_worker,
        args=(str(tmp_path), "alpha", str(repo), str(authority_root), barrier, queue),
    )
    p2 = ctx.Process(
        target=_race_worker,
        args=(str(tmp_path), "beta", str(repo), str(authority_root), barrier, queue),
    )
    p1.start()
    p2.start()
    p1.join(timeout=30)
    p2.join(timeout=30)
    assert p1.exitcode == 0
    assert p2.exitcode == 0
    results = [queue.get(timeout=5), queue.get(timeout=5)]
    for item in results:
        assert item[1] == "ok", item
        assert item[2] == "workspace"
        assert item[3] == "first_registration"
    assert results[0][4] == results[1][4]


def test_two_profiles_racing_first_registration_agree_across_threads(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path / "thread_race", {"app.py": "VALUE = 1\n"})
    authority_root = tmp_path / "authority" / "v1"
    alpha = _authority(
        tmp_path,
        "alpha",
        authority_root=authority_root,
        claim_free_first_registration=True,
    )
    beta = _authority(
        tmp_path,
        "beta",
        authority_root=authority_root,
        claim_free_first_registration=True,
    )
    try:

        def run(auth: PhysicalAuthority) -> tuple[str, str, str]:
            for _ in range(100):
                try:
                    with auth.pin(repo):
                        reg = auth.regime(repo)
                        result = (
                            str(reg["regime"]),
                            str(reg["regime_origin"]),
                            str(reg["first_registration_id"]),
                        )
                    auth.release_idle(force=True)
                    return result
                except LlmCoordError as exc:
                    if exc.code is ErrorCode.CHECKOUT_OWNED_BY_OTHER_PROFILE:
                        continue
                    raise
            raise AssertionError("timed out waiting for race winner")

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run, alpha)
            f2 = pool.submit(run, beta)
            r1, r2 = f1.result(timeout=20), f2.result(timeout=20)
        assert r1 == r2
        assert r1[0] == "workspace" and r1[1] == "first_registration"
    finally:
        alpha.close()
        beta.close()


def test_conflicting_state_blocks_writes(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    # 1. first-registration.json conflicts with v1 legacy marker.json
    r1 = repository_factory(tmp_path / "c1", {"a.py": "1\n"})
    auth1 = _authority(tmp_path / "s1", "alpha", claim_free_first_registration=True)
    try:
        k1, b1 = _physical_info(r1)
        cdir = auth1.root / "checkouts" / k1
        private_directory(cdir)
        private_write(
            cdir / "first-registration.json",
            build_first_registration_journal(
                physical_key=k1,
                binding=b1,
                first_registration_id="first_reg_conflict_1",
                decided_at=1_700_000_000_000,
                decided_by_profile="alpha",
                decided_by_database_instance_id=auth1.installation.validate(),
                canonical_path=str(r1.resolve()),
            ),
        )
        private_write(
            cdir / "marker.json",
            {
                "version": MARKER_VERSION_LEGACY,
                "physical_key": k1,
                "binding": b1,
                "generation": 1,
                "state": "clean",
                "execution_contract": "claim_backed_v1",
                "owner_profile": "alpha",
                "database_instance_id": auth1.installation.validate(),
                "daemon_boot": "boot-alpha",
                "checkout_id": None,
                "journal_id": None,
                "journal_kind": None,
            },
        )
        with pytest.raises(LlmCoordError) as err:
            auth1.acquire(r1)
        assert err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
    finally:
        auth1.close()

    # 2. v3 marker conflicts with local cutover checkout_regimes row
    r2 = repository_factory(tmp_path / "c2", {"b.py": "2\n"})
    auth2 = _authority(tmp_path / "s2", "alpha", claim_free_first_registration=True)
    try:
        k2, b2 = _physical_info(r2)
        cdir2 = auth2.root / "checkouts" / k2
        private_directory(cdir2)
        private_write(
            cdir2 / "marker.json",
            build_first_registration_marker(
                physical_key=k2,
                binding=b2,
                generation=1,
                state="clean",
                regime_generation=1,
                first_registration_id="first_reg_conflict_2",
                decided_at=1_700_000_000_000,
                decided_by_profile="alpha",
                decided_by_database_instance_id=auth2.installation.validate(),
                owner_profile="alpha",
                database_instance_id=auth2.installation.validate(),
                daemon_boot="boot-alpha",
            ),
        )
        with auth2.store.connection() as conn:
            conn.execute(
                "INSERT INTO checkout_regimes("
                "physical_key,canonical_path,regime,generation,intent_id,"
                "checkpoint,updated_at,regime_origin,first_registration_id) "
                "VALUES (?,?,'workspace',2,'cutover_xyz',?,10,'cutover',NULL)",
                (k2, str(r2.resolve()), "a" * 64),
            )
            conn.commit()
        with pytest.raises(LlmCoordError) as err2:
            auth2.acquire(r2)
        assert err2.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
    finally:
        auth2.close()

    # 3. Corrupt first-registration.json blocks writes
    r3 = repository_factory(tmp_path / "c3", {"c.py": "3\n"})
    auth3 = _authority(tmp_path / "s3", "alpha", claim_free_first_registration=True)
    try:
        k3, _ = _physical_info(r3)
        cdir3 = auth3.root / "checkouts" / k3
        private_directory(cdir3)
        (cdir3 / "first-registration.json").write_text('{"version":1,"checksum":"bad"}')
        with pytest.raises(LlmCoordError) as err3:
            auth3.acquire(r3)
        assert err3.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
    finally:
        auth3.close()

    # 4. v3 marker conflicts with on-disk legacy provenance
    r4 = repository_factory(tmp_path / "c4", {"d.py": "4\n"})
    auth4 = _authority(tmp_path / "s4", "alpha", claim_free_first_registration=True)
    try:
        with auth4.pin(r4):
            pass
        auth4.release_idle(force=True)
        k4, b4 = _physical_info(r4)
        # Tamper marker to v1 legacy while provenance says first_registration
        private_write(
            auth4.root / "checkouts" / k4 / "marker.json",
            {
                "version": MARKER_VERSION_LEGACY,
                "physical_key": k4,
                "binding": b4,
                "generation": 99,
                "state": "clean",
                "execution_contract": "claim_backed_v1",
                "owner_profile": "alpha",
                "database_instance_id": auth4.installation.validate(),
                "daemon_boot": "boot-alpha",
                "checkout_id": None,
                "journal_id": None,
                "journal_kind": None,
            },
        )
        with pytest.raises(LlmCoordError) as err4:
            auth4.acquire(r4)
        assert err4.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
    finally:
        auth4.close()


def test_legacy_and_non_new_checkouts_keep_legacy_behavior_even_with_switch_on(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
) -> None:
    repo_old = repository_factory(tmp_path / "old", {"a.py": "1\n"})
    repo_moved = repository_factory(tmp_path / "moved_src", {"b.py": "2\n"})
    repo_pruned = repository_factory(tmp_path / "pruned_src", {"c.py": "3\n"})
    repo_missing = repository_factory(tmp_path / "missing", {"d.py": "4\n"})
    repo_unbound_unresolved = repository_factory(
        tmp_path / "unresolved", {"e.py": "5\n"}
    )
    repo_new = tmp_path / "new_clone"
    git_run(repo_old, "clone", "--no-hardlinks", str(repo_old), str(repo_new))

    authority_root = tmp_path / "authority" / "v1"
    legacy_profile = _authority(
        tmp_path,
        "legacy-user",
        authority_root=authority_root,
        register_repo=repo_old,
        claim_free_first_registration=False,
    )
    try:
        for repo in (repo_old, repo_moved, repo_pruned, repo_missing):
            with legacy_profile.pin(repo):
                pass
        legacy_profile.close()

        # Move repo_moved and repo_pruned; prune repo_pruned; delete marker on
        # repo_missing.
        moved_dst = tmp_path / "moved_dst"
        repo_moved.rename(moved_dst)
        pruned_dst = tmp_path / "pruned_dst"
        repo_pruned.rename(pruned_dst)
        k_miss, _ = _physical_info(repo_missing)
        (authority_root / "checkouts" / k_miss / "marker.json").unlink()

        g7_profile = _authority(
            tmp_path,
            "g7-user",
            authority_root=authority_root,
            claim_free_first_registration=True,
        )
        try:
            g7_profile.records(
                prune=True,
                apply=True,
                include_other_profiles=True,
            )
            assert g7_profile.classify_checkout(pruned_dst).classification == "pruned"

            # old, moved, pruned -> ALL stay legacy (v1), NEVER v3.
            for repo in (repo_old, moved_dst, pruned_dst):
                with g7_profile.pin(repo):
                    reg = g7_profile.regime(repo)
                    assert reg["regime"] == "legacy"
                    assert reg["regime_origin"] == "legacy"
                k, _ = _physical_info(repo)
                m = private_read(authority_root / "checkouts" / k / "marker.json")
                assert m is not None and m["version"] == MARKER_VERSION_LEGACY

            # missing bound marker -> refuses with recovery-required.
            with pytest.raises(LlmCoordError) as miss_err:
                g7_profile.acquire(repo_missing)
            assert miss_err.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED

            # Verified new clone -> starts in workspace via first_registration!
            with g7_profile.pin(repo_new):
                reg_new = g7_profile.regime(repo_new)
                assert reg_new["regime"] == "workspace"
                assert reg_new["regime_origin"] == "first_registration"
                assert reg_new["first_registration_id"] is not None

            # Now create an unresolved peer registration (deleted checkout path
            # registered without binding) -> unbound checkout cannot be proved
            # new, so it preserves legacy behavior!
            vanished = repository_factory(tmp_path / "vanished", {"v.py": "1\n"})
            peer_unres = _authority(
                tmp_path,
                "peer-unresolved",
                authority_root=authority_root,
                register_repo=vanished,
                claim_free_first_registration=False,
            )
            peer_unres.close()
            shutil.rmtree(vanished)

            cls_amb = g7_profile.classify_checkout(repo_unbound_unresolved)
            assert cls_amb.classification == "ambiguous"
            assert not cls_amb.is_new
            assert not cls_amb.requires_recovery
            with g7_profile.pin(repo_unbound_unresolved):
                reg_amb = g7_profile.regime(repo_unbound_unresolved)
                assert reg_amb["regime"] == "legacy"
                assert reg_amb["regime_origin"] == "legacy"
            k_amb, _ = _physical_info(repo_unbound_unresolved)
            m_amb = private_read(authority_root / "checkouts" / k_amb / "marker.json")
            assert m_amb is not None and m_amb["version"] == MARKER_VERSION_LEGACY
        finally:
            g7_profile.close()
    finally:
        legacy_profile.close()


def test_rollback_switch_off_still_operates_existing_v3_and_keeps_new_legacy(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    existing_v3 = repository_factory(tmp_path / "existing_v3", {"a.py": "1\n"})
    later_new = repository_factory(tmp_path / "later_new", {"b.py": "2\n"})
    authority_root = tmp_path / "authority" / "v1"

    on_auth = _authority(
        tmp_path,
        "alpha",
        authority_root=authority_root,
        claim_free_first_registration=True,
    )
    try:
        with on_auth.pin(existing_v3):
            first_reg_id = on_auth.regime(existing_v3)["first_registration_id"]
            assert first_reg_id is not None
    finally:
        on_auth.close()

    # Rollback: switch turned OFF.
    off_auth = _authority(
        tmp_path,
        "alpha",
        authority_root=authority_root,
        claim_free_first_registration=False,
    )
    try:
        # Existing v3 checkout stays workspace & operates normally (mutations keep v3).
        with (
            off_auth.pin(existing_v3),
            off_auth.mutation(existing_v3, "batch", "b-rollback-1") as op,
        ):
            op.confirm()
            reg = off_auth.regime(existing_v3)
            assert reg["regime"] == "workspace"
            assert reg["regime_origin"] == "first_registration"
            assert reg["first_registration_id"] == first_reg_id
        k_v3, _ = _physical_info(existing_v3)
        m_v3 = private_read(authority_root / "checkouts" / k_v3 / "marker.json")
        assert m_v3 is not None and m_v3["version"] == MARKER_VERSION_FIRST_REGISTRATION
        assert m_v3["state"] == "clean"

        # New checkout after rollback starts in legacy (v1).
        with off_auth.pin(later_new):
            reg_later = off_auth.regime(later_new)
            assert reg_later["regime"] == "legacy"
            assert reg_later["regime_origin"] == "legacy"
        k_new, _ = _physical_info(later_new)
        m_new = private_read(authority_root / "checkouts" / k_new / "marker.json")
        assert m_new is not None and m_new["version"] == MARKER_VERSION_LEGACY
    finally:
        off_auth.close()
