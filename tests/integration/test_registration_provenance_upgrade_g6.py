"""G6 upgrade integration tests: 0.1.0a2 pre-authority and schema-34 upgrades."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from test_release_upgrade import FIXTURE, _restore_profile

from llm_cli.git.inspect import inspect_repository
from llm_cli.paths import AppPaths
from llm_cli.storage.connection import connect_control
from llm_cli.storage.control import ControlStore
from llm_cli.storage.migrations import CONTROL_MIGRATIONS, apply_migrations
from llm_cli.workspace.authority import PhysicalAuthority, PhysicalCheckout
from llm_cli.workspace.installation import (
    encode,
    private_directory,
    private_read,
    private_write,
)
from llm_cli.workspace.regime import CutoverManager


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


def test_pre_authority_010a2_checkout_shown_first_to_empty_profile_is_never_new(
    tmp_path: Path, git_run: Callable[..., str]
) -> None:
    """ADR 0011 safety test using the authentic 0.1.0a2 pre-authority fixture."""
    git_run(
        tmp_path, "clone", "--quiet", str(FIXTURE / "repository.bundle"), "repository"
    )
    repository = tmp_path / "repository"
    git_run(
        repository,
        "remote",
        "set-url",
        "origin",
        "https://example.invalid/loupe-upgrade.git",
    )
    # Separate clean clone of the exact same bundle/remote with its own identity.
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
    old_db_hash_before = hashlib.sha256(old_paths.control_db.read_bytes()).hexdigest()

    # Empty profile opens FIRST after upgrade; legacy-a2 has NEVER upgraded or
    # written any physical authority marker.
    empty_paths = _paths(tmp_path, "empty-after-upgrade")
    empty_paths.ensure()
    empty_store = ControlStore(empty_paths.control_db)
    empty_store.initialize()
    authority_root = tmp_path / "authority" / "v1"
    empty_auth = PhysicalAuthority(
        empty_store,
        "empty-after-upgrade",
        "boot-empty",
        empty_paths.socket,
        root=authority_root,
    )
    try:
        assert not authority_root.exists()
        cls_old = empty_auth.classify_checkout(repository)
        assert cls_old.classification == "old"
        assert not cls_old.is_new
        assert cls_old.regime == "legacy"

        # A separate clean clone with its own identity IS classified as new.
        cls_new = empty_auth.classify_checkout(clean_clone)
        assert cls_new.classification == "new"
        assert cls_new.is_new

        # Inspecting legacy-a2 left its pre-authority database byte-identical.
        assert (
            hashlib.sha256(old_paths.control_db.read_bytes()).hexdigest()
            == old_db_hash_before
        )

        # If the pre-authority checkout moved before inventory was recorded,
        # classification fails closed as ambiguous (never new).
        moved = tmp_path / "repository-moved"
        repository.rename(moved)
        cls_moved = empty_auth.classify_checkout(moved)
        assert cls_moved.classification == "ambiguous"
        assert not cls_moved.is_new
        assert cls_moved.unresolved_registrations
        assert empty_auth.classify_checkout(clean_clone).classification == "ambiguous"

        # Restore, upgrade legacy-a2, publish its inventory, then move again:
        # now the moved checkout is provably 'moved' and clean_clone stays 'new'.
        moved.rename(repository)
        old_store = ControlStore(old_paths.control_db)
        old_store.initialize()
        old_auth = PhysicalAuthority(
            old_store,
            "legacy-a2",
            "boot-old",
            old_paths.socket,
            root=authority_root,
        )
        try:
            old_auth.publish_inventory()
            repository.rename(moved)
            assert empty_auth.classify_checkout(moved).classification == "moved"
            assert empty_auth.classify_checkout(clean_clone).classification == "new"
        finally:
            old_auth.close()
    finally:
        empty_auth.close()


def test_schema_34_upgrade_classifies_all_six_cases_across_two_profiles(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
) -> None:
    """Simulate a 0.1.0a4/a5 (schema 34) profile with markers but no provenance dir."""
    repo_old = repository_factory(tmp_path / "r_old", {"a.py": "1\n"})
    repo_missing = repository_factory(tmp_path / "r_missing", {"b.py": "2\n"})
    repo_moved = repository_factory(tmp_path / "r_moved", {"c.py": "3\n"})
    repo_pruned = repository_factory(tmp_path / "r_pruned", {"d.py": "4\n"})
    repo_cutover = repository_factory(tmp_path / "r_cutover", {"e.py": "5\n"})
    repo_new = tmp_path / "r_new_clone"
    git_run(repo_old, "clone", "--no-hardlinks", str(repo_old), str(repo_new))

    a_paths = _paths(tmp_path, "profile-a")
    a_paths.ensure()
    authority_root = tmp_path / "authority" / "v1"
    instance_id = "a" * 64
    older = tuple(m for m in CONTROL_MIGRATIONS if m.version <= 34)

    # Populate a schema-34 database with v1 and v2 markers (no provenance/*.json).
    with closing(connect_control(a_paths.control_db)) as connection:
        apply_migrations(connection, older)
        connection.execute(
            "INSERT INTO authority_installation(singleton, database_instance_id) "
            "VALUES (1, ?)",
            (instance_id,),
        )
        for idx, repo in enumerate(
            (repo_old, repo_missing, repo_moved, repo_pruned, repo_cutover), start=1
        ):
            info = inspect_repository(repo, profile_id="profile-a")
            repo_id = f"repo-{idx}"
            checkout_id = f"checkout-{idx}"
            connection.execute(
                "INSERT INTO repositories(repository_id,repo_key,profile_id,"
                "display_name,git_common_dir,main_worktree_path,target_ref,"
                "created_at,updated_at,last_seen_at) VALUES (?,?,?,?,?,?,?,?,10,10)",
                (
                    repo_id,
                    info.repo_key,
                    "profile-a",
                    repo.name,
                    str(info.common_git_dir),
                    str(info.main_worktree),
                    info.target_ref,
                    10,
                ),
            )
            connection.execute(
                "INSERT INTO repository_heads(repo_key,last_effective_time,"
                "created_at,updated_at) VALUES (?,10,10,10)",
                (info.repo_key,),
            )
            connection.execute(
                "INSERT INTO checkouts(checkout_id,repository_id,repo_key,"
                "canonical_path,git_common_dir,path_case_insensitive,created_at,"
                "updated_at) VALUES (?,?,?,?,?,0,10,10)",
                (
                    checkout_id,
                    repo_id,
                    info.repo_key,
                    str(repo.resolve()),
                    str(info.common_git_dir),
                ),
            )
            physical = PhysicalCheckout.inspect(repo)
            try:
                connection.execute(
                    "INSERT INTO authority_checkouts(physical_key,checkout_id,"
                    "binding_json,marker_generation) VALUES (?,?,?,1)",
                    (physical.key, checkout_id, encode(physical.binding).decode()),
                )
                cdir = authority_root / "checkouts" / physical.key
                private_directory(cdir)
                (cdir / "ownership.lock").touch(mode=0o600)
                if repo is repo_cutover:
                    connection.execute(
                        "INSERT INTO checkout_regimes(physical_key,canonical_path,"
                        "regime,generation,intent_id,checkpoint,updated_at) "
                        "VALUES (?,?,'workspace',2,'cutover_a5',?,20)",
                        (physical.key, str(repo.resolve()), "f" * 64),
                    )
                    marker: dict[str, Any] = {
                        "version": 2,
                        "physical_key": physical.key,
                        "binding": physical.binding,
                        "generation": 1,
                        "state": "clean",
                        "execution_contract": "workspace_v1",
                        "regime": "workspace",
                        "regime_generation": 2,
                        "regime_checkpoint": "f" * 64,
                        "regime_intent_id": "cutover_a5",
                        "owner_profile": "profile-a",
                        "database_instance_id": instance_id,
                        "daemon_boot": "boot-a5",
                        "checkout_id": checkout_id,
                        "journal_id": None,
                        "journal_kind": None,
                    }
                else:
                    marker = {
                        "version": 1,
                        "physical_key": physical.key,
                        "binding": physical.binding,
                        "generation": 1,
                        "state": "clean",
                        "execution_contract": "claim_backed_v1",
                        "owner_profile": "profile-a",
                        "database_instance_id": instance_id,
                        "daemon_boot": "boot-a5",
                        "checkout_id": checkout_id,
                        "journal_id": None,
                        "journal_kind": None,
                    }
                if repo is not repo_missing:
                    private_write(cdir / "marker.json", marker)
                private_write(
                    cdir / "owner.json",
                    {
                        "version": 1,
                        "profile": "profile-a",
                        "database_instance_id": instance_id,
                        "boot_id": "boot-a5",
                        "pid": 1,
                        "process_start": "old",
                        "socket": str(a_paths.socket),
                        "acquired_at": 10,
                        "checkout_path": str(repo.resolve()),
                    },
                )
            finally:
                physical.close()
        connection.commit()

    # Write matching external installation witness for profile-a.
    st = a_paths.control_db.lstat()
    private_write(
        a_paths.control_db.parent / "authority-installation.json",
        {
            "version": 1,
            "instance_id": instance_id,
            "physical": {
                "dev": st.st_dev,
                "ino": st.st_ino,
                "birth_ns": int(getattr(st, "st_birthtime", 0) * 1_000_000_000),
            },
        },
    )

    # Upgrade profile-a to schema 36 and create an empty profile-b.
    a_store = ControlStore(a_paths.control_db)
    a_store.initialize()
    a_auth = PhysicalAuthority(
        a_store, "profile-a", "boot-a-new", a_paths.socket, root=authority_root
    )
    b_paths = _paths(tmp_path, "profile-b")
    b_paths.ensure()
    b_store = ControlStore(b_paths.control_db)
    b_store.initialize()
    b_auth = PhysicalAuthority(
        b_store, "profile-b", "boot-b-new", b_paths.socket, root=authority_root
    )
    try:
        assert not (authority_root / "provenance").exists()
        # 1. old (both legacy v1 and upgraded cutover v2)
        assert a_auth.classify_checkout(repo_old).classification == "old"
        assert b_auth.classify_checkout(repo_old).classification == "old"
        ws_cls = b_auth.classify_checkout(repo_cutover)
        assert ws_cls.classification == "old"
        assert ws_cls.regime == "workspace" and ws_cls.regime_origin == "cutover"

        # 2. missing
        assert a_auth.classify_checkout(repo_missing).classification == "missing"
        assert b_auth.classify_checkout(repo_missing).classification == "missing"

        # 3. moved
        moved_dst = tmp_path / "r_moved_after"
        repo_moved.rename(moved_dst)
        assert a_auth.classify_checkout(moved_dst).classification == "moved"
        assert b_auth.classify_checkout(moved_dst).classification == "moved"

        # 4. pruned (pre-G6 record with no prior provenance file gets provenance
        # recorded by prune before checkouts/<key>/ is removed; v2 tombstone kept!)
        pruned_dst = tmp_path / "r_pruned_after"
        repo_pruned.rename(pruned_dst)
        cutover_moved = tmp_path / "r_cutover_moved"
        repo_cutover.rename(cutover_moved)
        prune_report = b_auth.records(
            prune=True, apply=True, include_other_profiles=True
        )["records"]
        p_pruned = PhysicalCheckout.inspect(pruned_dst)
        p_cutover = PhysicalCheckout.inspect(cutover_moved)
        try:
            k_pruned, k_cutover = p_pruned.key, p_cutover.key
        finally:
            p_pruned.close()
            p_cutover.close()
        by_key = {r["physical_key"]: r for r in prune_report}
        assert by_key[k_pruned]["removed"] is True
        assert by_key[k_cutover]["reason"] == "regime_tombstone"
        assert by_key[k_cutover]["removed"] is False
        assert b_auth.classify_checkout(pruned_dst).classification == "pruned"
        assert b_auth.classify_checkout(cutover_moved).classification == "moved"

        # 5. new
        assert a_auth.classify_checkout(repo_new).classification == "new"
        assert b_auth.classify_checkout(repo_new).classification == "new"

        # 6. ambiguous (reused path with changed identity)
        backup = tmp_path / "r_old_backup"
        repo_old.rename(backup)
        shutil.copytree(backup, repo_old)
        assert a_auth.classify_checkout(repo_old).classification == "ambiguous"
        assert CutoverManager(b_store, b_auth).classify(repo_new)["classification"] == (
            "new"
        )
    finally:
        a_auth.close()
        b_auth.close()


def test_daemon_service_flows_never_write_v3_markers(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    service_factory: Callable[..., Any],
    request_factory: Callable[..., Any],
) -> None:
    repo = repository_factory(tmp_path / "repo", {"file.py": "VALUE = 1\n"})
    service = service_factory(tmp_path / "svc")
    service.initialize()

    async def scenario() -> None:
        await service.handle(request_factory("repo.add", {"path": str(repo)}))
        secret = "g6-session-secret"
        creds = {"session_id": "g6-sess", "resume_secret": secret}
        opened = await service.handle(
            request_factory(
                "session.open",
                {
                    "path": str(repo),
                    "session_id": creds["session_id"],
                    "workspace": "shared",
                    "resume_token_hash": hashlib.sha256(secret.encode()).hexdigest(),
                },
            )
        )
        await service.handle(
            request_factory(
                "session.ack", {**creds, "sequence": opened["bootstrap_sequence"]}
            )
        )
        ws_status = await service.handle(
            request_factory("workspace.status", {"path": str(repo)})
        )
        assert ws_status["authority"]["regime"] == "legacy"
        assert ws_status["authority"]["regime_origin"] == "legacy"
        cutover_status = await service.handle(
            request_factory("workspace.cutover.status", {"path": str(repo)})
        )
        assert cutover_status["regime"] == "legacy"
        assert cutover_status["regime_origin"] == "legacy"
        await service.handle(request_factory("session.close", creds))

    try:
        asyncio.run(scenario())
        markers = [
            private_read(p)
            for p in service.physical_authority.root.rglob("marker.json")
        ]
        assert markers and all(m is not None and m["version"] == 1 for m in markers)
        # Durable provenance was recorded and survives daemon shutdown.
        prov = service.physical_authority.provenance(repo)
        assert prov is not None
        assert prov.ever_registered is True
        assert prov.regime == "legacy"
        assert prov.regime_origin == "legacy"
        with closing(sqlite3.connect(service.store.path)) as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM checkout_registration_provenance"
                ).fetchone()[0]
                == 1
            )
    finally:
        service.close()
