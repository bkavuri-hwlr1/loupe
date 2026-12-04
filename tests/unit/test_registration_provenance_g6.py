"""G6: durable registration provenance, legacy inventory, v3 marker, classifier."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.git.inspect import inspect_repository
from llm_cli.paths import AppPaths
from llm_cli.storage.connection import connect_control
from llm_cli.storage.control import ControlStore
from llm_cli.storage.migrations import CONTROL_MIGRATIONS, apply_migrations
from llm_cli.workspace import authority as authority_module
from llm_cli.workspace.authority import (
    MARKER_VERSION_CUTOVER,
    MARKER_VERSION_FIRST_REGISTRATION,
    MARKER_VERSION_LEGACY,
    PhysicalAuthority,
    PhysicalCheckout,
    _peer_db_authorizer,
    build_first_registration_marker,
    parse_authority_marker,
)
from llm_cli.workspace.installation import (
    private_directory,
    private_read,
    private_write,
)
from llm_cli.workspace.regime import CutoverManager


def _profile_authority(
    tmp_path: Path,
    profile: str,
    *,
    data_root: Path | None = None,
    authority_root: Path | None = None,
    register_repo: Path | None = None,
    profile_roots: tuple[Path, ...] | None = None,
) -> PhysicalAuthority:
    base = data_root if data_root is not None else tmp_path / "data"
    paths = AppPaths.resolve(
        profile,
        environ={
            "LLM_COORD_CONFIG_HOME": str(tmp_path / "config"),
            "LLM_COORD_DATA_HOME": str(base),
            "LLM_COORD_STATE_HOME": str(tmp_path / "state"),
            "LLM_COORD_RUNTIME_DIR": str(tmp_path / "run"),
        },
        home=tmp_path,
    )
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
        profile_roots=profile_roots,
    )
    store.authority = auth
    return auth


def _physical_info(repo: Path) -> tuple[str, dict[str, Any]]:
    physical = PhysicalCheckout.inspect(repo)
    try:
        return physical.key, dict(physical.binding)
    finally:
        physical.close()


def _sample_v3_marker(
    repo: Path,
    *,
    profile: str = "alpha",
    instance_id: str = "a" * 64,
    state: str = "clean",
    generation: int = 1,
    regime_generation: int = 1,
    first_registration_id: str = "first_reg_0001",
    journal_id: str | None = None,
    journal_kind: str | None = None,
) -> dict[str, Any]:
    key, binding = _physical_info(repo)
    return build_first_registration_marker(
        physical_key=key,
        binding=binding,
        generation=generation,
        state=state,
        regime_generation=regime_generation,
        first_registration_id=first_registration_id,
        decided_at=1_700_000_000_000,
        decided_by_profile=profile,
        decided_by_database_instance_id=instance_id,
        owner_profile=profile,
        database_instance_id=instance_id,
        daemon_boot="boot-alpha",
        checkout_id=None,
        journal_id=journal_id,
        journal_kind=journal_kind,
    )


# Frozen 0.1.0a4/0.1.0a5 _supported_marker gate: accepts v1 and v2 only.
_PRE_G6_MARKER_GATE = """
import json
import sys
from pathlib import Path
from llm_cli.workspace.installation import private_read

marker = private_read(Path(sys.argv[1]))
supported = False
if marker is not None:
    if marker.get("version") == 1:
        supported = marker.get("execution_contract") == "claim_backed_v1"
    else:
        supported = (
            marker.get("version") == 2
            and marker.get("regime") in {"transition", "workspace"}
            and type(marker.get("regime_generation")) is int
            and marker["regime_generation"] > 0
            and isinstance(marker.get("regime_checkpoint"), str)
            and len(marker["regime_checkpoint"]) == 64
            and isinstance(marker.get("regime_intent_id"), str)
            and bool(marker["regime_intent_id"])
            and marker.get("execution_contract")
            == ("workspace_v1" if marker["regime"] == "workspace" else "transition_v1")
        )
print(json.dumps({"supported": supported}))
"""


def test_v3_marker_roundtrip_and_frozen_010a4_reader_refusal(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path, {"app.py": "VALUE = 1\n"})
    payload = _sample_v3_marker(repo)
    assert payload["version"] == MARKER_VERSION_FIRST_REGISTRATION
    assert payload["regime"] == "workspace"
    assert payload["regime_origin"] == "first_registration"
    assert payload["execution_contract"] == "workspace_v1"
    assert "regime_intent_id" not in payload
    assert "regime_checkpoint" not in payload

    marker_file = tmp_path / "marker.json"
    private_write(marker_file, payload)
    loaded = private_read(marker_file)
    assert loaded is not None
    parsed = parse_authority_marker(loaded)
    assert parsed.version == 3
    assert parsed.regime == "workspace"
    assert parsed.regime_origin == "first_registration"
    assert parsed.regime_generation == 1
    assert parsed.first_registration_id == "first_reg_0001"
    assert parsed.regime_intent_id is None
    assert parsed.regime_checkpoint is None
    assert parsed.decided_by_profile == "alpha"

    # A frozen 0.1.0a4/0.1.0a5 reader must refuse v3 markers.
    proc = subprocess.run(
        [sys.executable, "-c", _PRE_G6_MARKER_GATE, str(marker_file)],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")},
    )
    assert json.loads(proc.stdout) == {"supported": False}


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d.update({"version": 4}),
        lambda d: d.update({"regime": "legacy"}),
        lambda d: d.update({"regime": "transition"}),
        lambda d: d.update({"regime_origin": "cutover"}),
        lambda d: d.update({"execution_contract": "claim_backed_v1"}),
        lambda d: d.update({"regime_generation": 0}),
        lambda d: d.update({"regime_generation": True}),
        lambda d: d.update({"first_registration_id": ""}),
        lambda d: d.update({"first_registration_id": "x" * 129}),
        lambda d: d.update({"decided_at": -1}),
        lambda d: d.update({"decided_at": False}),
        lambda d: d.update({"decided_by_profile": ""}),
        lambda d: d.update({"decided_by_database_instance_id": ""}),
        lambda d: d.update({"regime_intent_id": "cutover_fake"}),
        lambda d: d.update({"regime_checkpoint": "0" * 64}),
        lambda d: d.update({"unexpected": "extra"}),
        lambda d: d.update({"journal_id": "stray_on_clean"}),
        lambda d: d.update({"physical_key": "0" * 64}),
        lambda d: d.pop("first_registration_id"),
    ],
)
def test_v3_marker_parser_rejects_malformed_variants(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    mutation: Callable[[dict[str, Any]], Any],
) -> None:
    repo = repository_factory(tmp_path, {"app.py": "VALUE = 1\n"})
    payload = _sample_v3_marker(repo)
    mutation(payload)
    with pytest.raises(LlmCoordError) as exc:
        parse_authority_marker(payload)
    assert exc.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED


def test_v3_marker_read_paths_and_tombstone_protection_without_writing_v3(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path, {"app.py": "VALUE = 1\n"})
    auth = _profile_authority(tmp_path, "observer", register_repo=repo)
    try:
        key, _ = _physical_info(repo)
        checkout_dir = auth.root / "checkouts" / key
        private_directory(checkout_dir)
        (checkout_dir / "ownership.lock").touch(mode=0o600)
        v3 = _sample_v3_marker(repo, profile="creator", instance_id="b" * 64)
        private_write(checkout_dir / "marker.json", v3)
        private_write(
            checkout_dir / "owner.json",
            {
                "version": 1,
                "profile": "creator",
                "database_instance_id": "b" * 64,
                "boot_id": "boot-creator",
                "pid": os.getpid(),
                "process_start": "start",
                "socket": str(tmp_path / "sock"),
                "acquired_at": 1_700_000_000_000,
                "checkout_path": str(repo.resolve()),
            },
        )

        # Read paths parse v3 and expose first_registration origin cleanly.
        reg = auth.regime(repo)
        assert reg["regime"] == "workspace"
        assert reg["generation"] == 1
        assert reg["intent_id"] is None
        assert reg["checkpoint"] is None
        assert reg["regime_origin"] == "first_registration"
        assert reg["first_registration_id"] == "first_reg_0001"

        st = auth.status(repo)
        assert st["regime"] == "workspace"
        assert st["regime_origin"] == "first_registration"
        assert st["first_registration_id"] == "first_reg_0001"
        assert st["execution_contract"] == "workspace_v1"

        cutover_status = CutoverManager(auth.store, auth).status(repo)
        assert cutover_status["regime"] == "workspace"
        assert cutover_status["regime_origin"] == "first_registration"
        assert cutover_status["first_registration_id"] == "first_reg_0001"

        classified = auth.classify_checkout(repo)
        assert classified.classification == "old"
        assert not classified.is_new
        assert classified.regime == "workspace"
        assert classified.regime_origin == "first_registration"
        assert classified.marker_version == 3
        assert classified.first_registration_id == "first_reg_0001"

        # Acquiring an existing clean v3 marker adopts it cleanly (even with
        # the first-registration switch off, per ADR 0011 compatibility) and
        # must NEVER downgrade v3 to v1/v2.
        with auth.pin(repo):
            adopted = private_read(checkout_dir / "marker.json")
            assert adopted is not None
            assert adopted["version"] == MARKER_VERSION_FIRST_REGISTRATION
            assert adopted["regime"] == "workspace"
            assert adopted["regime_origin"] == "first_registration"
            assert adopted["first_registration_id"] == "first_reg_0001"
            assert adopted["generation"] == v3["generation"] + 1
            assert adopted["owner_profile"] == "observer"
            assert adopted["decided_by_profile"] == "creator"
        auth.close()
        with auth.store.connection() as connection:
            assert (
                connection.execute(
                    "SELECT count(*) FROM authority_checkouts"
                ).fetchone()[0]
                == 1
            )
            regime_row = connection.execute(
                "SELECT regime, regime_origin, first_registration_id "
                "FROM checkout_regimes WHERE physical_key=?",
                (key,),
            ).fetchone()
            assert regime_row is not None
            assert regime_row["regime"] == "workspace"
            assert regime_row["regime_origin"] == "first_registration"
            assert regime_row["first_registration_id"] == "first_reg_0001"

        # Moving a v3 checkout classifies as moved and prune preserves tombstone.
        moved = tmp_path / "moved-v3"
        repo.rename(moved)
        assert auth.classify_checkout(moved).classification == "moved"
        other = _profile_authority(tmp_path, "other", authority_root=auth.root)
        try:
            rec = other.records(
                prune=True,
                apply=True,
                include_unrecorded=True,
                include_other_profiles=True,
            )["records"][0]
            assert rec["reason"] == "regime_tombstone"
            assert not rec["removed"]
            assert (checkout_dir / "marker.json").exists()
        finally:
            other.close()
    finally:
        auth.close()


def test_no_production_code_path_writes_v3_marker_yet(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo1 = repository_factory(tmp_path / "r1", {"a.py": "1\n"})
    repo2 = repository_factory(tmp_path / "r2", {"b.py": "2\n"})
    auth = _profile_authority(tmp_path, "writer", register_repo=repo1)
    try:
        # Classification & inventory on a new checkout write no marker at all.
        assert auth.classify_checkout(repo2).classification == "new"
        assert not (auth.root / "checkouts").exists()
        assert auth.legacy_inventory()["complete"] is True

        # Acquire + mutation on a fresh checkout writes v1 only.
        with auth.pin(repo1), auth.mutation(repo1, "batch", "batch-1") as op:
            op.confirm()
        k1, _ = _physical_info(repo1)
        m1 = private_read(auth.root / "checkouts" / k1 / "marker.json")
        assert m1 is not None and m1["version"] == MARKER_VERSION_LEGACY

        # Cutover writes v2 only.
        manager = CutoverManager(auth.store, auth)
        plan = manager.preview(repo1)
        result = manager.begin(repo1, plan["checkpoint"])
        assert result["regime"] == "workspace"
        m2 = private_read(auth.root / "checkouts" / k1 / "marker.json")
        assert m2 is not None and m2["version"] == MARKER_VERSION_CUTOVER

        # Acquiring an unregistered fresh checkout writes v1 only (never v3).
        with auth.pin(repo2):
            pass
        k2, _ = _physical_info(repo2)
        m_new = private_read(auth.root / "checkouts" / k2 / "marker.json")
        assert m_new is not None and m_new["version"] == MARKER_VERSION_LEGACY

        # Publish inventory and inspect every marker under authority root.
        auth.publish_inventory()
        markers = [
            private_read(p) for p in (auth.root / "checkouts").rglob("marker.json")
        ]
        assert markers and all(
            m is not None and m["version"] in {1, 2} for m in markers
        )
    finally:
        auth.close()


def test_readonly_classification_and_inventory_create_no_state(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path, {"a.py": "1\n"})
    auth = _profile_authority(tmp_path, "readonly")
    try:
        assert not auth.root.exists()
        assert not auth.installation.record.exists()
        classified = auth.classify_checkout(repo)
        assert classified.classification == "new"
        assert classified.is_new
        inv = auth.legacy_inventory()
        assert inv["complete"] is True
        assert inv["known_checkouts"] == {}
        assert not auth.root.exists()
        assert not auth.installation.record.exists()
        with auth.store.connection() as connection:
            assert (
                connection.execute(
                    "SELECT count(*) FROM authority_installation"
                ).fetchone()[0]
                == 0
            )
    finally:
        auth.close()


def test_durable_provenance_survives_idle_restart_handoff_rename_and_prune(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path, {"src.py": "X = 1\n"})
    alpha = _profile_authority(tmp_path, "alpha", register_repo=repo)
    beta = _profile_authority(tmp_path, "beta")
    try:
        key, _ = _physical_info(repo)
        # Acquire in alpha, then idle release + restart.
        with alpha.pin(repo):
            pass
        alpha.release_idle(force=True)
        assert not alpha._owned
        alpha.close()

        restarted_alpha = _profile_authority(tmp_path, "alpha")
        prov = restarted_alpha.provenance(repo)
        assert prov is not None
        assert prov.ever_registered is True
        assert prov.regime == "legacy"
        assert prov.regime_origin == "legacy"
        assert prov.first_profile == "alpha"
        assert prov.last_profile == "alpha"
        assert prov.last_known_path == str(repo.resolve())
        assert prov.marker_pruned is False

        # Profile handoff to beta keeps first_profile='alpha' and updates last_profile.
        with beta.pin(repo):
            pass
        beta.close()
        prov_after_handoff = restarted_alpha.provenance(repo)
        assert prov_after_handoff is not None
        assert prov_after_handoff.first_profile == "alpha"
        assert prov_after_handoff.last_profile == "beta"

        # Rename repo -> classified as moved by both profiles.
        moved = tmp_path / "renamed-checkout"
        repo.rename(moved)
        assert restarted_alpha.classify_checkout(moved).classification == "moved"
        gamma = _profile_authority(tmp_path, "gamma")
        try:
            moved_cls = gamma.classify_checkout(moved)
            assert moved_cls.classification == "moved"
            assert not moved_cls.is_new
            assert str(repo.resolve()) in moved_cls.previous_paths

            # Prune retires checkouts/<key>/ while keeping provenance/<key>.json.
            pruned = gamma.records(prune=True, apply=True, include_other_profiles=True)[
                "records"
            ][0]
            assert pruned["removed"] is True
            assert not (gamma.root / "checkouts" / key).exists()
            assert gamma.records()["records"] == []

            prov_after_prune = gamma.provenance(moved)
            assert prov_after_prune is not None
            assert prov_after_prune.ever_registered is True
            assert prov_after_prune.marker_pruned is True
            assert prov_after_prune.pruned_at is not None
            assert prov_after_prune.pruned_by_profile == "gamma"
            assert prov_after_prune.first_profile == "alpha"
            assert str(repo.resolve()) in prov_after_prune.known_paths

            # Unbound gamma classifies moved checkout as 'pruned' (never 'new').
            pruned_cls = gamma.classify_checkout(moved)
            assert pruned_cls.classification == "pruned"
            assert not pruned_cls.is_new
            assert not pruned_cls.requires_recovery
            assert "marker_pruned" in pruned_cls.reasons

            # Still-bound alpha sees 'missing' (requires recovery) and acquire refuses.
            alpha_cls = restarted_alpha.classify_checkout(moved)
            assert alpha_cls.classification == "missing"
            assert alpha_cls.requires_recovery
            assert "marker_pruned" in alpha_cls.reasons
            with pytest.raises(LlmCoordError) as refused:
                restarted_alpha.acquire(moved)
            assert refused.value.code is ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED

            # Re-acquiring in unbound gamma updates provenance monotonically.
            with gamma.pin(moved):
                pass
            prov_reacquired = gamma.provenance(moved)
            assert prov_reacquired is not None
            assert prov_reacquired.marker_pruned is False
            assert prov_reacquired.pruned_at == prov_after_prune.pruned_at
            assert prov_reacquired.first_profile == "alpha"
            assert prov_reacquired.last_profile == "gamma"
            assert prov_reacquired.last_known_path == str(moved.resolve())
            assert str(repo.resolve()) in prov_reacquired.known_paths
            assert str(moved.resolve()) in prov_reacquired.known_paths
            assert gamma.classify_checkout(moved).classification == "old"
        finally:
            gamma.close()
        restarted_alpha.close()
    finally:
        alpha.close()
        beta.close()


def test_all_six_classifications_across_two_profiles(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
) -> None:
    repo_old = repository_factory(tmp_path / "old", {"a.py": "1\n"})
    repo_missing = repository_factory(tmp_path / "missing", {"b.py": "2\n"})
    repo_moved = repository_factory(tmp_path / "moved_src", {"c.py": "3\n"})
    repo_pruned = repository_factory(tmp_path / "pruned_src", {"d.py": "4\n"})
    repo_new = tmp_path / "clean_clone"
    git_run(repo_old, "clone", "--no-hardlinks", str(repo_old), str(repo_new))
    linked_new = tmp_path / "linked_new"
    git_run(repo_old, "worktree", "add", "--detach", str(linked_new), "HEAD")

    alpha = _profile_authority(tmp_path, "alpha", register_repo=repo_old)
    beta = _profile_authority(tmp_path, "beta")
    try:
        for repo in (repo_old, repo_missing, repo_moved, repo_pruned):
            with alpha.pin(repo):
                pass
        alpha.close()

        # 1. old (including symlink alias and branch switch).
        alias = tmp_path / "old_alias"
        alias.symlink_to(repo_old, target_is_directory=True)
        git_run(repo_old, "checkout", "-q", "-b", "other-branch")
        assert alpha.classify_checkout(repo_old).classification == "old"
        assert beta.classify_checkout(repo_old).classification == "old"
        assert beta.classify_checkout(alias).classification == "old"

        # 2. missing (marker externally deleted without pruning).
        k_miss, _ = _physical_info(repo_missing)
        (alpha.root / "checkouts" / k_miss / "marker.json").unlink()
        assert alpha.classify_checkout(repo_missing).classification == "missing"
        miss_beta = beta.classify_checkout(repo_missing)
        assert miss_beta.classification == "missing"
        assert miss_beta.requires_recovery

        # 3. moved (renamed on disk, marker still present).
        moved_dst = tmp_path / "moved_dst"
        repo_moved.rename(moved_dst)
        assert alpha.classify_checkout(moved_dst).classification == "moved"
        moved_beta = beta.classify_checkout(moved_dst)
        assert moved_beta.classification == "moved"
        assert not moved_beta.is_new

        # 4. pruned (moved + retired via authority prune).
        pruned_dst = tmp_path / "pruned_dst"
        repo_pruned.rename(pruned_dst)
        k_pruned, _ = _physical_info(pruned_dst)
        results = beta.records(prune=True, apply=True, include_other_profiles=True)[
            "records"
        ]
        pruned_entry = next(r for r in results if r["physical_key"] == k_pruned)
        assert pruned_entry["removed"] is True
        pruned_beta = beta.classify_checkout(pruned_dst)
        assert pruned_beta.classification == "pruned"
        assert not pruned_beta.is_new

        # 5. new (separate clean clone + separate linked worktree).
        assert alpha.classify_checkout(repo_new).classification == "new"
        assert beta.classify_checkout(repo_new).classification == "new"
        assert beta.classify_checkout(linked_new).classification == "new"

        # 6. ambiguous (corrupt marker, replaced path identity, unresolved path).
        k_old, _ = _physical_info(repo_old)
        marker_old = alpha.root / "checkouts" / k_old / "marker.json"
        saved_bytes = marker_old.read_bytes()
        marker_old.write_text('{"version":1,"checksum":"bad"}')
        amb_corrupt = beta.classify_checkout(repo_old)
        assert amb_corrupt.classification == "ambiguous"
        assert not amb_corrupt.is_new and amb_corrupt.requires_recovery
        # Unrelated new checkout stays usable when another marker is corrupt.
        assert beta.classify_checkout(repo_new).classification == "new"
        marker_old.write_bytes(saved_bytes)

        # Replaced checkout at alpha's bound path -> ambiguous for alpha.
        saved_old = tmp_path / "saved_old_repo"
        repo_old.rename(saved_old)
        shutil.copytree(saved_old, repo_old)
        amb_replaced = alpha.classify_checkout(repo_old)
        assert amb_replaced.classification == "ambiguous"
        assert "identity_changed" in amb_replaced.reasons
    finally:
        alpha.close()
        beta.close()


def test_ambiguous_fail_closed_for_unresolved_corrupt_and_invalid_installation(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = repository_factory(tmp_path / "r1", {"a.py": "1\n"})
    fresh = repository_factory(tmp_path / "r2", {"b.py": "2\n"})

    # 1. Pre-authority unresolved registration fails closed -> ambiguous.
    old_auth = _profile_authority(tmp_path, "old", register_repo=repo)
    empty = _profile_authority(tmp_path, "empty")
    try:
        repo.rename(tmp_path / "moved_before_inventory")
        cls_moved = empty.classify_checkout(tmp_path / "moved_before_inventory")
        cls_fresh = empty.classify_checkout(fresh)
        assert cls_moved.classification == "ambiguous" and not cls_moved.is_new
        assert cls_fresh.classification == "ambiguous" and not cls_fresh.is_new
        assert cls_moved.unresolved_registrations
        assert "unresolved_registrations" in cls_moved.reasons
        # Restore path -> resolves cleanly again!
        (tmp_path / "moved_before_inventory").rename(repo)
        assert empty.classify_checkout(repo).classification == "old"
        assert empty.classify_checkout(fresh).classification == "new"

        # 2. Corrupt peer database fails closed -> ambiguous.
        corrupt_dir = tmp_path / "data" / "llm-coord" / "profiles" / "broken"
        corrupt_dir.mkdir(parents=True, mode=0o700)
        corrupt_db = corrupt_dir / "control.sqlite3"
        corrupt_db.write_bytes(b"not a sqlite database")
        corrupt_db.chmod(0o600)
        cls_corrupt = empty.classify_checkout(fresh)
        assert cls_corrupt.classification == "ambiguous" and not cls_corrupt.is_new
        assert any(
            i["kind"] == "unreadable_profile" for i in cls_corrupt.inventory_issues
        )
        shutil.rmtree(corrupt_dir)
        assert empty.classify_checkout(fresh).classification == "new"

        # 3. Corrupt provenance file in authority root fails closed -> ambiguous.
        prov_dir = empty.root / "provenance"
        private_directory(prov_dir)
        bad_prov = prov_dir / ("f" * 64 + ".json")
        bad_prov.write_text("{bad json")
        bad_prov.chmod(0o600)
        cls_bad_prov = empty.classify_checkout(fresh)
        assert cls_bad_prov.classification == "ambiguous" and not cls_bad_prov.is_new
        bad_prov.unlink()
        assert empty.classify_checkout(fresh).classification == "new"

        # 3b. Permissive authority root fails closed -> ambiguous.
        empty.root.chmod(0o755)
        cls_perm = empty.classify_checkout(fresh)
        assert cls_perm.classification == "ambiguous" and not cls_perm.is_new
        assert "unsafe_authority_root" in cls_perm.reasons
        empty.root.chmod(0o700)
        assert empty.classify_checkout(fresh).classification == "new"

        # 4. Broken installation witness fails closed -> ambiguous.
        empty.installation.validate()
        empty.installation.record.unlink()
        cls_bad_inst = empty.classify_checkout(fresh)
        assert cls_bad_inst.classification == "ambiguous" and not cls_bad_inst.is_new
        assert "installation_binding_invalid" in cls_bad_inst.reasons

        # 5. Unsupported filesystem fails closed -> ambiguous.
        monkeypatch.setattr(authority_module, "_filesystem", lambda p: "virtiofs")
        cls_fs = old_auth.classify_checkout(fresh)
        assert cls_fs.classification == "ambiguous" and not cls_fs.is_new
        assert "unsupported_filesystem" in cls_fs.reasons
    finally:
        old_auth.close()
        empty.close()


def test_peer_inventory_never_reads_private_conversations_or_leaks_secrets(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    canary_conv = "TOP-SECRET-CONVERSATION-CANARY-991827"
    canary_task = "PRIVATE-TASK-TITLE-CANARY-445566"
    canary_env = "ENV-SECRET-CANARY-778899"
    repo = repository_factory(tmp_path, {"a.py": "VALUE = 1\n", ".gitignore": ".env\n"})
    (repo / ".env").write_text("SECRET=" + canary_env + "\n")

    alpha = _profile_authority(tmp_path, "alpha", register_repo=repo)
    beta = _profile_authority(tmp_path, "beta")
    try:
        with alpha.store.connection() as connection:
            checkout = connection.execute(
                "SELECT checkout_id, repository_id FROM checkouts"
            ).fetchone()
            connection.execute(
                "INSERT INTO sessions(session_id,checkout_id,resume_token_hash,"
                "provider,model,state,conversation_json,opened_at,"
                "last_heartbeat_at,updated_at) VALUES "
                "('sess-private',?,?, 'openai','gpt','active',?,1,1,1)",
                (
                    checkout["checkout_id"],
                    "b" * 64,
                    json.dumps({"messages": [canary_conv]}),
                ),
            )
            alpha.store.create_task(
                repository_id=checkout["repository_id"],
                title=canary_task,
                session_id="sess-private",
            )

        # SQLite C-level authorizer: registration tables OK, private tables DENIED.
        with closing(
            sqlite3.connect(
                f"file:{alpha.store.path}?mode=ro", uri=True, isolation_level=None
            )
        ) as ro:
            ro.set_authorizer(_peer_db_authorizer)
            assert ro.execute("SELECT repo_key FROM repositories").fetchall()
            for forbidden in (
                "SELECT conversation_json FROM sessions",
                "SELECT title FROM tasks",
                "SELECT payload_json FROM task_events",
                "SELECT checkpoint_json FROM execution_checkpoints",
                "DELETE FROM repositories",
            ):
                with pytest.raises(
                    sqlite3.DatabaseError, match=r"prohibited|not authorized"
                ):
                    ro.execute(forbidden)

        # Peer inventory & published snapshot contain zero conversation or secret bytes.
        published = alpha.publish_inventory()
        before_bytes = alpha.store.path.read_bytes()
        inv = beta.legacy_inventory()
        classified = beta.classify_checkout(repo)
        assert classified.classification == "old"
        assert alpha.store.path.read_bytes() == before_bytes

        serialized = json.dumps(
            {"published": published, "inv": inv, "cls": classified.to_dict()}
        )
        all_files = b"".join(p.read_bytes() for p in alpha.root.rglob("*.json"))
        for secret in (canary_conv, canary_task, canary_env):
            assert secret not in serialized
            assert secret.encode() not in all_files
            assert hashlib.sha256(secret.encode()).hexdigest() not in serialized
    finally:
        alpha.close()
        beta.close()


def test_migration_36_backfills_provenance_and_enforces_monotonic_triggers(
    tmp_path: Path,
) -> None:
    db = tmp_path / "control.sqlite3"
    older = tuple(m for m in CONTROL_MIGRATIONS if m.version <= 35)
    key_legacy = "1" * 64
    key_workspace = "2" * 64
    with closing(connect_control(db)) as connection:
        apply_migrations(connection, older)
        connection.execute(
            "INSERT INTO repositories(repository_id,repo_key,profile_id,display_name,"
            "git_common_dir,main_worktree_path,target_ref,created_at,updated_at,"
            "last_seen_at) VALUES ('r1',?,'p','d','/tmp/a/.git','/tmp/a',"
            "'refs/heads/main',10,10,10)",
            ("a" * 64,),
        )
        connection.execute(
            "INSERT INTO repository_heads(repo_key,last_effective_time,created_at,"
            "updated_at) VALUES (?,10,10,10)",
            ("a" * 64,),
        )
        connection.execute(
            "INSERT INTO checkouts(checkout_id,repository_id,repo_key,canonical_path,"
            "git_common_dir,path_case_insensitive,created_at,updated_at) "
            "VALUES ('c1','r1',?,'/tmp/a','/tmp/a/.git',0,10,20)",
            ("a" * 64,),
        )
        connection.execute(
            "INSERT INTO authority_checkouts(physical_key,checkout_id,binding_json,"
            "marker_generation) VALUES (?,'c1','{}',3)",
            (key_legacy,),
        )
        connection.execute(
            "INSERT INTO authority_checkouts(physical_key,checkout_id,binding_json,"
            "marker_generation) VALUES (?,NULL,'{}',4)",
            (key_workspace,),
        )
        connection.execute(
            "INSERT INTO checkout_regimes(physical_key,canonical_path,regime,"
            "generation,intent_id,checkpoint,updated_at) "
            "VALUES (?,'/tmp/b','workspace',2,'cutover_1',?,50)",
            (key_workspace, "c" * 64),
        )
        connection.commit()

        assert apply_migrations(connection) == CONTROL_MIGRATIONS[-1].version
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        reg_row = connection.execute(
            "SELECT regime_origin, first_registration_id FROM checkout_regimes "
            "WHERE physical_key=?",
            (key_workspace,),
        ).fetchone()
        assert reg_row["regime_origin"] == "cutover"
        assert reg_row["first_registration_id"] is None

        prov_legacy = connection.execute(
            "SELECT * FROM checkout_registration_provenance WHERE physical_key=?",
            (key_legacy,),
        ).fetchone()
        assert prov_legacy["regime"] == "legacy"
        assert prov_legacy["regime_origin"] == "legacy"
        assert prov_legacy["marker_version"] == 1
        assert prov_legacy["last_known_path"] == "/tmp/a"

        prov_ws = connection.execute(
            "SELECT * FROM checkout_registration_provenance WHERE physical_key=?",
            (key_workspace,),
        ).fetchone()
        assert prov_ws["regime"] == "workspace"
        assert prov_ws["regime_origin"] == "cutover"
        assert prov_ws["cutover_intent_id"] == "cutover_1"
        assert prov_ws["marker_version"] == 2

        # Retention and monotonicity triggers reject deletion and regression.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM checkout_registration_provenance")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE checkout_registration_provenance SET regime='legacy',"
                "regime_origin='legacy',regime_generation=0 WHERE physical_key=?",
                (key_workspace,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE checkout_regimes SET regime_origin='first_registration',"
                "first_registration_id='fr1' WHERE physical_key=?",
                (key_workspace,),
            )
        # Valid first_registration row can be stored cleanly (for G7).
        connection.execute(
            "INSERT INTO checkout_regimes(physical_key,canonical_path,regime,"
            "generation,intent_id,checkpoint,updated_at,regime_origin,"
            "first_registration_id) VALUES (?,'/tmp/c','workspace',1,NULL,?,60,"
            "'first_registration','first_reg_1')",
            ("3" * 64, "d" * 64),
        )
        # Invalid first_registration with cutover intent_id is rejected.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO checkout_regimes(physical_key,canonical_path,regime,"
                "generation,intent_id,checkpoint,updated_at,regime_origin,"
                "first_registration_id) VALUES (?,'/tmp/d','workspace',1,"
                "'cutover_bad',?,60,'first_registration','first_reg_2')",
                ("4" * 64, "e" * 64),
            )


def test_cross_data_root_participating_profile_published_inventory(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
) -> None:
    repo = repository_factory(tmp_path / "repo", {"main.py": "1\n"})
    clone = tmp_path / "clean_clone"
    git_run(repo, "clone", "--no-hardlinks", str(repo), str(clone))
    shared_root = tmp_path / "shared-authority" / "v1"

    # Two profiles in completely separate data roots sharing one authority root.
    alpha = _profile_authority(
        tmp_path,
        "alpha",
        data_root=tmp_path / "data-alpha",
        authority_root=shared_root,
        register_repo=repo,
    )
    beta = _profile_authority(
        tmp_path,
        "beta",
        data_root=tmp_path / "data-beta",
        authority_root=shared_root,
    )
    try:
        # Alpha registered repo without acquiring (no physical marker), then
        # published its registration inventory.
        alpha.publish_inventory()
        assert (
            not (shared_root / "checkouts").exists()
            or list((shared_root / "checkouts").iterdir()) == []
        )

        assert beta.classify_checkout(repo).classification == "old"
        assert beta.classify_checkout(clone).classification == "new"

        # Moving repo after alpha's published inventory still classifies as moved.
        moved = tmp_path / "repo-moved"
        repo.rename(moved)
        moved_cls = beta.classify_checkout(moved)
        assert moved_cls.classification == "moved"
        assert not moved_cls.is_new
        assert beta.classify_checkout(clone).classification == "new"

        # Tampering with published inventory snapshot fails closed -> ambiguous.
        snap_files = list((shared_root / "inventory" / "profiles").glob("*.json"))
        assert len(snap_files) == 1
        snap_files[0].write_text('{"version":1,"checksum":"tampered"}')
        amb = beta.classify_checkout(clone)
        assert amb.classification == "ambiguous" and not amb.is_new
        assert any(
            i["kind"] == "corrupt_profile_inventory" for i in amb.inventory_issues
        )
    finally:
        alpha.close()
        beta.close()


def test_lock_only_directory_provenance_contradiction_and_unsafe_peer_fail_closed(
    tmp_path: Path, repository_factory: Callable[..., Path]
) -> None:
    repo = repository_factory(tmp_path / "repo", {"a.py": "1\n"})
    fresh = repository_factory(tmp_path / "fresh", {"b.py": "2\n"})
    alpha = _profile_authority(tmp_path, "alpha", register_repo=repo)
    beta = _profile_authority(tmp_path, "beta")
    try:
        # 1. Cutover updates durable provenance monotonically.
        manager = CutoverManager(alpha.store, alpha)
        plan = manager.preview(repo)
        assert manager.begin(repo, plan["checkpoint"])["regime"] == "workspace"
        alpha.release_idle(force=True)
        prov = alpha.provenance(repo)
        assert prov is not None
        assert prov.regime == "workspace"
        assert prov.regime_origin == "cutover"
        assert prov.marker_version == MARKER_VERSION_CUTOVER
        assert prov.cutover_intent_id is not None

        # 2. Tampering marker back to v1 while provenance says workspace/cutover
        # is rejected as ambiguous and refuses pruning.
        key, binding = _physical_info(repo)
        marker_path = alpha.root / "checkouts" / key / "marker.json"
        saved_v2 = private_read(marker_path)
        assert saved_v2 is not None
        v1_downgraded = {
            "version": 1,
            "physical_key": key,
            "binding": binding,
            "generation": saved_v2["generation"] + 1,
            "state": "clean",
            "execution_contract": "claim_backed_v1",
            "owner_profile": "alpha",
            "database_instance_id": saved_v2["database_instance_id"],
            "daemon_boot": "boot-alpha",
            "checkout_id": None,
            "journal_id": None,
            "journal_kind": None,
        }
        private_write(marker_path, v1_downgraded)
        contradicted = beta.classify_checkout(repo)
        assert contradicted.classification == "ambiguous"
        assert "provenance_contradicts_marker" in contradicted.reasons
        moved = tmp_path / "repo-moved"
        repo.rename(moved)
        rec = beta.records(prune=True, apply=True, include_other_profiles=True)[
            "records"
        ][0]
        assert not rec["removed"] and rec["reason"] == "unsafe_record"
        moved.rename(repo)
        private_write(marker_path, saved_v2)

        # 3. Lock-only directory with no marker is classified as missing (never new).
        k_fresh, _ = _physical_info(fresh)
        lock_only_dir = alpha.root / "checkouts" / k_fresh
        private_directory(lock_only_dir)
        (lock_only_dir / "ownership.lock").touch(mode=0o600)
        miss = beta.classify_checkout(fresh)
        assert miss.classification == "missing" and not miss.is_new
        assert miss.requires_recovery
        shutil.rmtree(lock_only_dir)
        assert beta.classify_checkout(fresh).classification == "new"

        # 4. Symlinked peer profile directory fails closed -> ambiguous.
        profiles_dir = tmp_path / "data" / "llm-coord" / "profiles"
        sym_profile = profiles_dir / "symlinked"
        sym_profile.symlink_to(tmp_path, target_is_directory=True)
        amb_sym = beta.classify_checkout(fresh)
        assert amb_sym.classification == "ambiguous" and not amb_sym.is_new
        sym_profile.unlink()
        assert beta.classify_checkout(fresh).classification == "new"

        # 5. World-writable peer DB fails closed -> ambiguous.
        unsafe_dir = profiles_dir / "worldwritable"
        unsafe_dir.mkdir(mode=0o700)
        unsafe_db = unsafe_dir / "control.sqlite3"
        shutil.copyfile(alpha.store.path, unsafe_db)
        unsafe_db.chmod(0o666)
        amb_ww = beta.classify_checkout(fresh)
        assert amb_ww.classification == "ambiguous" and not amb_ww.is_new
        shutil.rmtree(unsafe_dir)
        assert beta.classify_checkout(fresh).classification == "new"
    finally:
        alpha.close()
        beta.close()
