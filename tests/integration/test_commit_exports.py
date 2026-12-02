"""End-to-end commit and branch exports: exact bases, crash replay, privacy, C11/C12."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from test_cli_process_orchestration import _Cluster, _wait
from test_cli_process_orchestration import cluster as cluster
from test_session_switch_cli import _cli, _switch
from test_shared_batches import BatchEnvironment
from test_shared_batches import batch_env as batch_env
from test_source_export_cli import _CANARY, _held
from test_source_exports import _batch, _proposal

from llm_cli.agent.source_policy import contains_secret_material
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.git.environment import run_git
from llm_cli.protocol.client import DaemonClient
from llm_cli.workspace import gitstate
from llm_cli.workspace.batches import BatchFile
from llm_cli.workspace.commit_exports import CommitExporter
from llm_cli.workspace.exports import SourceExporter
from llm_cli.workspace.external import ExternalWorkspaceScanner
from llm_cli.workspace.identity import (
    ABSENT,
    DIRECTORY_MODE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    SYMLINK_MODE,
    ObjectKind,
    identify_path,
    read_identified_path,
)
from llm_cli.workspace.watchers import WatchRegistry
from llm_cli.workspace.workflow import decode_files, encode_files


def _normalize_patch(patch: bytes) -> bytes:
    """Normalize ``git diff --no-index -- old new`` headers to ``a/`` and ``b/``."""
    out = []
    for line in patch.splitlines(keepends=True):
        if line.startswith(b"diff --git "):
            line = (
                re.sub(
                    rb"^diff --git (?:old|new)/(\S+) (?:old|new)/(\S+)$",
                    rb"diff --git a/\1 b/\2",
                    line.rstrip(b"\n"),
                )
                + b"\n"
            )
        elif line.startswith(b"--- old/"):
            line = b"--- a/" + line[len(b"--- old/") :]
        elif line.startswith(b"+++ new/"):
            line = b"+++ b/" + line[len(b"+++ new/") :]
        out.append(line)
    return b"".join(out)


def _open_named(cluster: _Cluster, session_id: str) -> dict[str, str]:
    secret = f"secret-for-{session_id}"
    cluster.rpc("repo.add", path=str(cluster.repository))
    opened = cluster.rpc(
        "session.open",
        path=str(cluster.repository),
        session_id=session_id,
        resume_token_hash=hashlib.sha256(secret.encode()).hexdigest(),
        provider="process-test",
        model="scripted-no-model-calls",
        workspace="shared",
    )
    authenticated = {"session_id": session_id, "resume_secret": secret}
    cluster.rpc("session.ack", **authenticated, sequence=opened["bootstrap_sequence"])
    secret_file = cluster.paths.session_secret_file(session_id)
    secret_file.write_text(secret)
    secret_file.chmod(0o600)
    return authenticated


def _commit_exporter(
    env: BatchEnvironment, tmp_path: Path, **kwargs: Any
) -> CommitExporter:
    return CommitExporter(
        env.store, env.publisher.candidate_dir, tmp_path / "exports", **kwargs
    )


def _file_exporter(
    env: BatchEnvironment, tmp_path: Path, **kwargs: Any
) -> SourceExporter:
    return SourceExporter(
        env.store, env.publisher.candidate_dir, tmp_path / "exports", **kwargs
    )


def _all_change_types(
    env: BatchEnvironment, git_run: Callable[..., str]
) -> tuple[str, tuple[BatchFile, ...]]:
    """Seed a repo commit with every file kind, then return a 6-way BatchFile tuple."""
    repo = env.repository
    (repo / "delete.txt").write_text("remove me\n")
    (repo / "mode.sh").write_text("#!/bin/sh\necho hi\n")
    (repo / "link.txt").symlink_to("a.txt")
    git_run(repo, "add", "delete.txt", "mode.sh", "link.txt")
    git_run(repo, "commit", "-m", "seed all change types")
    parent = git_run(repo, "rev-parse", "HEAD")

    a_id, a_bytes = read_identified_path(repo / "a.txt")
    del_id, del_bytes = read_identified_path(repo / "delete.txt")
    mode_id, mode_bytes = read_identified_path(repo / "mode.sh")
    assert a_bytes is not None and del_bytes is not None and mode_bytes is not None

    files = (
        BatchFile("a.txt", a_id, b"edited text\n", REGULAR_MODE, a_bytes),
        BatchFile("added.txt", ABSENT, b"brand new file\n", REGULAR_MODE),
        BatchFile("delete.txt", del_id, None, "", del_bytes),
        BatchFile("mode.sh", mode_id, mode_bytes, EXECUTABLE_MODE, mode_bytes),
        BatchFile(
            "nested/blob.bin",
            ABSENT,
            b"\x00\xff\x01binary\x00data\xfe",
            REGULAR_MODE,
            binary=True,
        ),
        BatchFile(
            "link.txt",
            identify_path(repo / "link.txt"),
            b"added.txt",
            SYMLINK_MODE,
            b"a.txt",
        ),
    )
    return parent, files


def test_commit_diff_equals_patch_export_for_all_change_types(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    parent, files = _all_change_types(batch_env, git_run)
    identifier = _proposal(batch_env, files, "all-types")
    # Dirty working tree and index must not interfere and must remain intact.
    (batch_env.repository / "a.txt").write_text("dirty working edit\n")
    (batch_env.repository / "docs/b.txt").write_text("staged index edit\n")
    git_run(batch_env.repository, "add", "docs/b.txt")
    git_run(batch_env.repository, "tag", "v0-base")

    saved_head = git_run(batch_env.repository, "rev-parse", "HEAD")
    saved_symbolic = git_run(batch_env.repository, "symbolic-ref", "HEAD")
    saved_index = (batch_env.repository / ".git" / "index").read_bytes()
    saved_refs = git_run(batch_env.repository, "show-ref")
    saved_work_a = (batch_env.repository / "a.txt").read_text()

    patch_path = tmp_path / "change.patch"
    _file_exporter(batch_env, tmp_path).export(
        identifier, patch_path, intent_id="patch-all"
    )
    result = _commit_exporter(batch_env, tmp_path).export(
        identifier,
        intent_id="commit-all",
        message="Export all six change types",
    )
    commit_oid = result["commit_oid"]
    assert result["state"] == "exported"
    assert result["format"] == "commit"
    assert result["parent_oid"] == parent
    assert result["ref"] == "refs/llm-coord/exports/commit-all"
    assert "branch" not in result
    assert result["files"] == 6

    # 1. Exact diff equality with C22 patch export.
    diff_result = run_git(
        batch_env.repository,
        ["diff", "--binary", "--no-renames", parent, commit_oid],
        text=False,
    )
    assert isinstance(diff_result.stdout, bytes)
    assert diff_result.stdout == _normalize_patch(patch_path.read_bytes())

    # Independent tree equality via applying patch to a clean clone.
    clone = tmp_path / "clean-oracle"
    git_run(
        batch_env.repository,
        "clone",
        "--no-hardlinks",
        str(batch_env.repository),
        str(clone),
    )
    git_run(clone, "checkout", "--quiet", parent)
    run_git(
        clone,
        ["apply", "--index", "--binary", "-"],
        input_data=patch_path.read_bytes(),
        text=False,
    )
    assert git_run(clone, "write-tree") == result["tree_oid"]
    assert (
        git_run(batch_env.repository, "rev-parse", f"{commit_oid}^{{tree}}")
        == (result["tree_oid"])
    )
    assert git_run(batch_env.repository, "show", "-s", "--format=%B", commit_oid) == (
        "Export all six change types"
    )
    assert (
        git_run(
            batch_env.repository, "show", "-s", "--format=%an|%ae|%cn|%ce", commit_oid
        )
        == "Fixture|fixture@example.invalid|Fixture|fixture@example.invalid"
    )

    # 2. HEAD, index, working tree, and every existing ref are identical.
    assert git_run(batch_env.repository, "rev-parse", "HEAD") == saved_head
    assert git_run(batch_env.repository, "symbolic-ref", "HEAD") == saved_symbolic
    assert (batch_env.repository / ".git" / "index").read_bytes() == saved_index
    assert (batch_env.repository / "a.txt").read_text() == saved_work_a
    assert (batch_env.repository / "delete.txt").read_text() == "remove me\n"
    assert os.readlink(batch_env.repository / "link.txt") == "a.txt"
    assert not (batch_env.repository / "added.txt").exists()
    assert not (batch_env.repository / "nested").exists()
    # Every prior ref is unchanged; only our internal export ref was added.
    new_refs = git_run(batch_env.repository, "show-ref").splitlines()
    prior_refs = saved_refs.splitlines()
    assert set(prior_refs) < set(new_refs)
    assert set(new_refs) - set(prior_refs) == {
        f"{commit_oid} refs/llm-coord/exports/commit-all"
    }
    # Commit survives aggressive GC because of the internal ref.
    git_run(batch_env.repository, "gc", "--prune=now", "--quiet")
    assert (
        git_run(batch_env.repository, "rev-parse", "refs/llm-coord/exports/commit-all")
        == commit_oid
    )


def test_branch_export_creates_new_branch_and_refuses_existing_or_unborn(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    _batch(batch_env)
    head = git_run(batch_env.repository, "rev-parse", "HEAD")
    exporter = _commit_exporter(batch_env, tmp_path)

    # Existing branch is refused and never moved.
    with pytest.raises(LlmCoordError, match="branch already exists") as existing_err:
        exporter.export("published-batch", intent_id="existing-main", branch="main")
    assert existing_err.value.code is ErrorCode.TARGET_MOVED
    assert git_run(batch_env.repository, "rev-parse", "refs/heads/main") == head
    assert exporter.get("existing-main") is None

    # Creating a new hierarchical branch works.
    created = exporter.export(
        "published-batch",
        intent_id="new-branch",
        branch="feature/exported",
    )
    assert created["ref"] == "refs/heads/feature/exported"
    assert created["branch"] == "feature/exported"
    assert (
        git_run(batch_env.repository, "rev-parse", "refs/heads/feature/exported")
        == created["commit_oid"]
    )
    assert git_run(batch_env.repository, "rev-parse", "HEAD") == head
    assert (
        git_run(
            batch_env.repository, "show", "-s", "--format=%s", created["commit_oid"]
        )
        == "Export batch published-batch"
    )

    # Reusing that branch name with a new intent is refused (never adopted or moved).
    with pytest.raises(LlmCoordError, match="branch already exists"):
        exporter.export(
            "published-batch", intent_id="second-intent", branch="feature/exported"
        )
    # D/F ancestor and descendant branch names are also refused.
    with pytest.raises(LlmCoordError, match="conflicts"):
        exporter.export("published-batch", intent_id="df-parent", branch="feature")
    with pytest.raises(LlmCoordError, match="conflicts"):
        exporter.export(
            "published-batch", intent_id="df-child", branch="feature/exported/sub"
        )
    # Invalid branch names are refused cleanly.
    for bad in ("HEAD", "@", "-bad", "refs/heads/x", "a..b", "a@{0}", "bad.lock"):
        with pytest.raises(LlmCoordError) as bad_err:
            exporter.export("published-batch", intent_id="bad-" + bad, branch=bad)
        assert bad_err.value.code is ErrorCode.CONFIG_INVALID

    # Unborn checked-out branch is refused so HEAD is never moved.
    git_run(batch_env.repository, "checkout", "--orphan", "unborn-branch")
    with pytest.raises(LlmCoordError, match="checked out"):
        exporter.export(
            "published-batch",
            intent_id="unborn-refuse",
            branch="unborn-branch",
            onto=head,
        )
    assert (
        run_git(
            batch_env.repository,
            ["rev-parse", "--verify", "HEAD"],
            check=False,
        ).returncode
        != 0
    )


def test_stale_base_refused_with_paths_and_succeeds_with_matching_onto(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    first_head = git_run(batch_env.repository, "rev-parse", "HEAD")
    _batch(batch_env)
    # Advance checkout HEAD so a.txt no longer matches the batch's base.
    (batch_env.repository / "a.txt").write_text("unrelated later commit\n")
    git_run(batch_env.repository, "add", "a.txt")
    git_run(batch_env.repository, "commit", "-m", "advance HEAD")
    moved_head = git_run(batch_env.repository, "rev-parse", "HEAD")
    assert moved_head != first_head

    exporter = _commit_exporter(batch_env, tmp_path)
    with pytest.raises(LlmCoordError, match="--onto") as stale:
        exporter.export("published-batch", intent_id="stale-intent", branch="stale-b")
    assert stale.value.code is ErrorCode.TARGET_MOVED
    assert stale.value.details == {"paths": ["a.txt"]}
    assert exporter.get("stale-intent") is None
    assert (
        run_git(
            batch_env.repository,
            ["show-ref", "--verify", "refs/heads/stale-b"],
            check=False,
        ).returncode
        != 0
    )

    # Same export succeeds with --onto the matching ancestor commit.
    ok = exporter.export(
        "published-batch",
        intent_id="onto-intent",
        branch="onto-branch",
        onto=first_head,
    )
    assert ok["parent_oid"] == first_head
    assert git_run(batch_env.repository, "rev-parse", "HEAD") == moved_head
    assert (
        git_run(batch_env.repository, "show", f"{ok['commit_oid']}:a.txt")
        == "published export body"
    )


def test_hooks_and_commit_signing_never_run(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    _batch(batch_env)
    marker = tmp_path / "hook-ran"
    hooks_dir = batch_env.repository / ".git" / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    for hook in ("pre-commit", "commit-msg", "post-commit", "reference-transaction"):
        script = hooks_dir / hook
        script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexit 1\n")
        script.chmod(0o700)
    git_run(batch_env.repository, "config", "commit.gpgSign", "true")
    git_run(batch_env.repository, "config", "gpg.program", "/nonexistent-gpg-binary")

    result = _commit_exporter(batch_env, tmp_path).export(
        "published-batch",
        intent_id="no-hooks-no-sign",
        branch="clean-export",
    )
    assert result["state"] == "exported"
    assert not marker.exists()
    raw = git_run(batch_env.repository, "cat-file", "commit", result["commit_oid"])
    assert "gpgsig" not in raw


def test_directory_marker_and_autocrlf_are_refused(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    identifier = _proposal(
        batch_env, (BatchFile("empty-dir", ABSENT, b"", DIRECTORY_MODE),), "dir-only"
    )
    exporter = _commit_exporter(batch_env, tmp_path)
    with pytest.raises(LlmCoordError, match="directory marker"):
        exporter.export(identifier, intent_id="dir-marker")
    assert exporter.get("dir-marker") is None

    _batch(batch_env)
    git_run(batch_env.repository, "config", "core.autocrlf", "true")
    with pytest.raises(LlmCoordError, match="line-ending conversion"):
        exporter.export("published-batch", intent_id="autocrlf-refuse")
    assert (
        run_git(
            batch_env.repository,
            ["show-ref", "--verify", "refs/llm-coord/exports/autocrlf-refuse"],
            check=False,
        ).returncode
        != 0
    )


@pytest.mark.parametrize(
    "phase",
    [
        "intent_recorded",
        "tree_built",
        "tree_recorded",
        "commit_built",
        "commit_recorded",
        "ref_prepared",
        "ref_published",
        "export_recorded",
    ],
)
@pytest.mark.parametrize("branch", [None, "crash-branch"])
def test_actual_crash_at_each_step_retries_to_exact_same_commit_and_single_ref(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
    phase: str,
    branch: str | None,
) -> None:
    _batch(batch_env)
    script = """
import os, sys
from pathlib import Path
from llm_cli.storage.control import ControlStore
from llm_cli.workspace.commit_exports import CommitExporter
store = ControlStore(Path(sys.argv[1]))
branch = sys.argv[6] or None
exporter = CommitExporter(
    store,
    Path(sys.argv[2]),
    Path(sys.argv[3]),
    fault=lambda step: os._exit(86) if step == sys.argv[5] else None,
)
exporter.export("published-batch", intent_id=sys.argv[4], branch=branch)
"""
    intent = f"crash-{phase}-{'b' if branch else 'i'}"
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(batch_env.store.path),
            str(batch_env.publisher.candidate_dir),
            str(tmp_path / "exports"),
            intent,
            phase,
            branch or "",
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )
    assert child.returncode == 86, child.stderr

    exporter = _commit_exporter(batch_env, tmp_path)
    recorded_before_retry = exporter.get(intent)
    assert recorded_before_retry is not None
    expected_ref = (
        f"refs/heads/{branch}" if branch else f"refs/llm-coord/exports/{intent}"
    )

    # Before ref_published, no ref was created; only unreferenced objects may exist.
    ref_check = run_git(
        batch_env.repository,
        ["show-ref", "--verify", "--hash", expected_ref],
        check=False,
    )
    if phase in ("ref_published", "export_recorded"):
        assert ref_check.returncode == 0
        published_before = str(ref_check.stdout).strip()
        assert published_before == recorded_before_retry["commit_oid"]
    else:
        assert ref_check.returncode != 0
        # Even if HEAD advances and unreachable objects are GC'd before retry,
        # the fixed parent + timestamp reproduce the exact same commit ID.
        (batch_env.repository / "docs/b.txt").write_text("later commit on main\n")
        git_run(batch_env.repository, "add", "docs/b.txt")
        git_run(batch_env.repository, "commit", "-m", "HEAD moved during crash")
        git_run(batch_env.repository, "gc", "--prune=now", "--quiet")

    result = exporter.export("published-batch", intent_id=intent, branch=branch)
    assert result["state"] == "exported"
    assert result["ref"] == expected_ref
    if recorded_before_retry["commit_oid"] is not None:
        assert result["commit_oid"] == recorded_before_retry["commit_oid"]

    # Second retry is completely idempotent and returns the exact same commit ID.
    again = exporter.export("published-batch", intent_id=intent, branch=branch)
    assert again == result

    # Exactly one export ref exists in the repository.
    matching_refs = [
        line
        for line in git_run(batch_env.repository, "show-ref").splitlines()
        if line.endswith(" " + expected_ref) or "refs/llm-coord/exports/" in line
    ]
    assert matching_refs == [f"{result['commit_oid']} {expected_ref}"]


def test_intent_argument_immutability_cross_format_and_post_export_ref_drift(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    _batch(batch_env)
    commit_exp = _commit_exporter(batch_env, tmp_path)
    file_exp = _file_exporter(batch_env, tmp_path)

    done = commit_exp.export(
        "published-batch", intent_id="shared-id", branch="branch-one"
    )
    # Different commit args on same intent refused.
    with pytest.raises(LlmCoordError, match="different arguments"):
        commit_exp.export("published-batch", intent_id="shared-id", branch="branch-two")
    # Cross-format reuse of same intent refused in both directions.
    with pytest.raises(LlmCoordError, match="different arguments"):
        file_exp.export("published-batch", tmp_path / "x.patch", intent_id="shared-id")

    file_exp.export("published-batch", tmp_path / "y.patch", intent_id="file-first")
    with pytest.raises(LlmCoordError, match="different arguments"):
        commit_exp.export("published-batch", intent_id="file-first")

    # If the user later moves the exported branch, retry refuses instead of overwriting.
    head = git_run(batch_env.repository, "rev-parse", "HEAD")
    git_run(batch_env.repository, "branch", "-f", "branch-one", head)
    with pytest.raises(LlmCoordError, match="no longer matches") as drifted:
        commit_exp.export("published-batch", intent_id="shared-id", branch="branch-one")
    assert drifted.value.code is ErrorCode.TARGET_MOVED
    assert git_run(batch_env.repository, "rev-parse", "refs/heads/branch-one") == head
    assert done["commit_oid"] != head


def test_missing_git_identity_refused_and_global_local_precedence_honored(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _batch(batch_env)
    git_run(batch_env.repository, "config", "--unset", "user.name")
    git_run(batch_env.repository, "config", "--unset", "user.email")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)

    exporter = _commit_exporter(batch_env, tmp_path)
    with pytest.raises(LlmCoordError, match=r"user\.name and user\.email") as missing:
        exporter.export("published-batch", intent_id="no-ident")
    assert missing.value.code is ErrorCode.CONFIG_INVALID
    assert exporter.get("no-ident") is None

    # Only user.name without user.email is still refused.
    git_run(batch_env.repository, "config", "user.name", "Only Name")
    with pytest.raises(LlmCoordError, match=r"user\.name and user\.email"):
        exporter.export("published-batch", intent_id="half-ident")
    git_run(batch_env.repository, "config", "--unset", "user.name")

    # Global config supplies identity when repo-local config is unset.
    global_cfg = tmp_path / "global.gitconfig"
    global_cfg.write_text(
        "[user]\n\tname = Global Author\n\temail = global@example.invalid\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    from_global = exporter.export("published-batch", intent_id="global-ident")
    assert (
        git_run(
            batch_env.repository,
            "show",
            "-s",
            "--format=%an|%ae|%cn|%ce",
            from_global["commit_oid"],
        )
        == "Global Author|global@example.invalid|Global Author|global@example.invalid"
    )

    # Repo-local config overrides global config.
    git_run(batch_env.repository, "config", "user.name", "Local User")
    git_run(batch_env.repository, "config", "user.email", "local@example.invalid")
    from_local = exporter.export("published-batch", intent_id="local-ident")
    assert (
        git_run(
            batch_env.repository,
            "show",
            "-s",
            "--format=%an|%ae|%cn|%ce",
            from_local["commit_oid"],
        )
        == "Local User|local@example.invalid|Local User|local@example.invalid"
    )


def test_screened_content_and_runtime_paths_refused_without_db_log_or_odb_leaks(
    batch_env: BatchEnvironment,
    tmp_path: Path,
) -> None:
    secret = ("sk-" + "9" * 40).encode()
    before, original = read_identified_path(batch_env.repository / "a.txt")
    screened_id = _proposal(
        batch_env,
        (BatchFile("a.txt", before, secret, REGULAR_MODE, original),),
        "screened-prop",
    )
    # Use second session for a second concurrent held proposal in the same checkout.
    session = batch_env.store.get_session("second")
    assert session is not None
    checkout = batch_env.store.get_checkout(session.checkout_id)
    assert checkout is not None
    runtime_task = batch_env.store.create_task(
        repository_id=checkout.repository_id,
        session_id="second",
        task_id="runtime-prop",
    )
    with batch_env.store.connection() as connection:
        connection.execute(
            "INSERT INTO task_workflows(task_id,attempt,publish_mode,status,"
            "proposal_json,config_json,created_at,agent_mode) "
            "VALUES(?,1,'review','awaiting_review',?,'{}',?,'normal')",
            (
                runtime_task.task_id,
                encode_files(
                    (BatchFile(".env", ABSENT, b"MODE=ordinary\n", REGULAR_MODE),)
                ),
                batch_env.store._now(None),
            ),
        )
    runtime_id = runtime_task.task_id
    secret_oid = run_git(
        batch_env.repository, ["hash-object", "--stdin"], text=False, input_data=secret
    ).stdout
    assert isinstance(secret_oid, bytes)

    exporter = _commit_exporter(batch_env, tmp_path)
    with pytest.raises(LlmCoordError) as err1:
        exporter.export(screened_id, intent_id="refuse-secret", branch="no-secret")
    assert err1.value.code is ErrorCode.REPOSITORY_UNSAFE
    assert err1.value.details == {"path": "a.txt"}
    assert secret.decode() not in str(err1.value)
    assert exporter.get("refuse-secret") is None
    assert not list((tmp_path / "exports" / "bodies").iterdir())
    assert (
        run_git(
            batch_env.repository,
            ["cat-file", "-e", secret_oid.decode().strip()],
            check=False,
        ).returncode
        != 0
    )

    with pytest.raises(LlmCoordError) as err2:
        exporter.export(runtime_id, intent_id="refuse-runtime", branch="no-runtime")
    assert err2.value.code is ErrorCode.REPOSITORY_UNSAFE
    assert err2.value.details == {"path": ".env"}
    assert exporter.get("refuse-runtime") is None

    # Screened content in --message is also refused before creating intent or objects.
    _batch(batch_env)
    with pytest.raises(LlmCoordError, match="screened"):
        exporter.export(
            "published-batch",
            intent_id="refuse-msg",
            message=f"Oops {secret.decode()}",
        )
    assert exporter.get("refuse-msg") is None


def test_open_sessions_and_watchers_record_no_outside_git_op_or_source_change(
    batch_env: BatchEnvironment,
    tmp_path: Path,
) -> None:
    _batch(batch_env)
    repo = batch_env.repository
    # Establish C11 baseline and C4 read observation for an open session.
    gitstate.reconcile(
        batch_env.store, repo, candidate_dir=batch_env.publisher.candidate_dir
    )
    scanner = ExternalWorkspaceScanner(batch_env.store)
    a_id = identify_path(repo / "a.txt")
    batch_env.store.record_workspace_read(
        session_id="first",
        relative_path="a.txt",
        identity=a_id,
    )
    scanner.scan_session("first")

    on_change_calls: list[Path] = []
    registry = WatchRegistry(
        "auto",
        cookie_dir=tmp_path / "watch-cookies",
        on_change=on_change_calls.append,
    )
    try:
        initial = registry.changes(repo, None)
        cursor = initial.cursor if initial is not None else None
        on_change_calls.clear()

        with batch_env.store.connection() as con:
            before_git_events = con.execute(
                "SELECT count(*) FROM checkout_events WHERE event_type LIKE 'git.%'"
            ).fetchone()[0]
            before_ext_events = con.execute(
                "SELECT count(*) FROM checkout_events "
                "WHERE event_type LIKE 'external.%'"
            ).fetchone()[0]
            before_ws = tuple(
                con.execute(
                    "SELECT workspace_epoch,workspace_revision FROM workspaces "
                    "WHERE workspace_id=?",
                    (batch_env.workspace_id,),
                ).fetchone()
            )
            before_git_state = tuple(
                con.execute(
                    "SELECT head_oid,index_digest,rescan_required "
                    "FROM workspace_git_state WHERE workspace_id=?",
                    (batch_env.workspace_id,),
                ).fetchone()
            )

        # Perform both internal-ref and named-branch commit exports.
        exporter = _commit_exporter(batch_env, tmp_path)
        exporter.export("published-batch", intent_id="quiet-internal")
        exporter.export(
            "published-batch", intent_id="quiet-branch", branch="exported-quiet"
        )

        # C11 reconcile and C4 external scan observe zero outside Git/source events.
        gitstate.reconcile(
            batch_env.store, repo, candidate_dir=batch_env.publisher.candidate_dir
        )
        scanner.scan_session("first")
        with batch_env.store.connection() as con:
            assert (
                con.execute(
                    "SELECT count(*) FROM checkout_events WHERE event_type LIKE 'git.%'"
                ).fetchone()[0]
                == before_git_events
            )
            assert (
                con.execute(
                    "SELECT count(*) FROM checkout_events "
                    "WHERE event_type LIKE 'external.%'"
                ).fetchone()[0]
                == before_ext_events
            )
            assert (
                tuple(
                    con.execute(
                        "SELECT workspace_epoch,workspace_revision FROM workspaces "
                        "WHERE workspace_id=?",
                        (batch_env.workspace_id,),
                    ).fetchone()
                )
                == before_ws
            )
            assert (
                tuple(
                    con.execute(
                        "SELECT head_oid,index_digest,rescan_required "
                        "FROM workspace_git_state WHERE workspace_id=?",
                        (batch_env.workspace_id,),
                    ).fetchone()
                )
                == before_git_state
            )

        # C12 native watcher sees no source change, index touch, or rebuild.
        if cursor is not None:
            after = registry.changes(repo, cursor)
            assert after is not None
            assert after.full is None
            assert after.paths == {}
            assert after.structural is False
            assert after.index is False
            assert on_change_calls == []
    finally:
        registry.close()


def test_real_cli_commit_export_all_source_kinds_shared_and_isolated(
    cluster: _Cluster,
    git_run: Callable[..., str],
) -> None:
    base_head = git_run(cluster.repository, "rev-parse", "HEAD")

    # 1. Held proposal from an isolated session (with binary, mode, symlink).
    iso_proposal_id, _, _ = _held(cluster)
    iso_prop_result = _cli(
        cluster,
        "export-iso-proposal",
        [
            "change",
            "export",
            iso_proposal_id,
            "--format",
            "commit",
            "--branch",
            "from-iso-proposal",
            "--message",
            "Isolated proposal commit",
            "--intent",
            "cli-iso-prop",
        ],
    )
    assert iso_prop_result["state"] == "exported"
    assert iso_prop_result["source_kind"] == "proposal"
    assert iso_prop_result["branch"] == "from-iso-proposal"
    assert iso_prop_result["ref"] == "refs/heads/from-iso-proposal"
    assert iso_prop_result["files"] == 3
    assert (
        git_run(cluster.repository, "rev-parse", "refs/heads/from-iso-proposal")
        == iso_prop_result["commit_oid"]
    )
    # No exported source bytes in commit_export_intents or daemon logs.
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        con.row_factory = sqlite3.Row
        row = dict(
            con.execute(
                "SELECT * FROM commit_export_intents "
                "WHERE export_intent_id='cli-iso-prop'"
            ).fetchone()
        )
        assert "source binary" not in repr(row)
        assert "source binary" not in "\n".join(con.iterdump())

    # 2. Staged candidate from a shared session.
    shared_auth = _open_named(cluster, "shared-cli-session")
    read_shared = cluster.rpc(
        "workspace.read_file", **shared_auth, relative_path="docs/a.md"
    )
    cluster.rpc(
        "workspace.stage_file",
        **shared_auth,
        relative_path="docs/a.md",
        candidate_id="shared-cand",
        base=read_shared["identity"],
        content="shared candidate body\n",
    )
    shared_cand_res = _cli(
        cluster,
        "export-shared-cand",
        [
            "change",
            "export",
            "shared-cand",
            "--kind",
            "candidate",
            "--format",
            "commit",
            "--intent",
            "cli-shared-cand",
        ],
    )
    assert shared_cand_res["source_kind"] == "candidate"
    assert shared_cand_res["ref"] == "refs/llm-coord/exports/cli-shared-cand"
    assert (
        git_run(
            cluster.repository, "show", f"{shared_cand_res['commit_oid']}:docs/a.md"
        )
        == "shared candidate body"
    )

    # 3. Held proposal from a shared session.
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        checkout_row = con.execute(
            "SELECT repository_id,repo_key FROM checkouts LIMIT 1"
        ).fetchone()
        shared_a_id, shared_a_bytes = read_identified_path(
            cluster.repository / "docs/a.md"
        )
        con.execute(
            "INSERT INTO tasks(task_id,repository_id,repo_key,session_id,state,"
            "created_at,updated_at) VALUES ('shared-held',?,?,?,'completed',1,1)",
            (checkout_row[0], checkout_row[1], shared_auth["session_id"]),
        )
        con.execute(
            "INSERT INTO task_workflows(task_id,attempt,publish_mode,status,"
            "proposal_json,config_json,created_at,agent_mode) "
            "VALUES ('shared-held',1,'review','awaiting_review',?,'{}',1,'normal')",
            (
                encode_files(
                    (
                        BatchFile(
                            "docs/a.md",
                            shared_a_id,
                            b"shared held body\n",
                            REGULAR_MODE,
                            shared_a_bytes,
                        ),
                    )
                ),
            ),
        )
        ws_id = con.execute(
            "SELECT workspace_id FROM sessions WHERE session_id=?",
            (shared_auth["session_id"],),
        ).fetchone()[0]
        con.execute(
            "INSERT INTO switch_proposal_bindings VALUES ('shared-held',1,?,'[\"*\"]')",
            (ws_id,),
        )
        con.commit()
    shared_held_res = _cli(
        cluster,
        "export-shared-held",
        [
            "change",
            "export",
            "shared-held",
            "--format",
            "commit",
            "--branch",
            "from-shared-held",
        ],
    )
    assert shared_held_res["source_kind"] == "proposal"
    assert (
        git_run(
            cluster.repository, "show", f"{shared_held_res['commit_oid']}:docs/a.md"
        )
        == "shared held body"
    )

    # 4. Published batch from a shared session (apply the held proposal!).
    _cli(cluster, "apply-shared-held", ["task", "apply", "shared-held"])
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        shared_batch_id = con.execute(
            "SELECT publication_id FROM task_workflows WHERE task_id='shared-held'"
        ).fetchone()[0]
    shared_batch_res = _cli(
        cluster,
        "export-shared-batch",
        [
            "change",
            "export",
            shared_batch_id,
            "--kind",
            "batch",
            "--format",
            "commit",
            "--branch",
            "from-shared-batch",
        ],
    )
    assert shared_batch_res["source_kind"] == "batch"
    assert (
        git_run(
            cluster.repository, "show", f"{shared_batch_res['commit_oid']}:docs/a.md"
        )
        == "shared held body"
    )

    # 5. Staged candidate bound to an active isolated session/workspace.
    iso_session = _open_named(cluster, "isolated-cli-session")
    iso_sw = _switch(
        cluster, "iso-cand-open", iso_session["session_id"], "--to", "isolated"
    )
    private_dir = Path(iso_sw["workspace"]["canonical_path"])
    from llm_cli.workspace.broker import store_candidate_content
    from llm_cli.workspace.identity import content_identity

    iso_cand_body = b"isolated candidate body\n"
    iso_cand_hash = store_candidate_content(cluster.paths.candidate_dir, iso_cand_body)
    iso_base_id = identify_path(private_dir / "docs/b.md")
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        con.execute(
            "INSERT INTO workspace_candidates("
            "candidate_id,workspace_id,session_id,relative_path,generation,"
            "base_kind,base_mode,base_digest,result_kind,result_mode,"
            "result_digest,content_hash,byte_count,state,created_at,updated_at) "
            "VALUES ('iso-cand',?,?,'docs/b.md',1,?,?,?,'regular',"
            "?,?,?,?,'staged',1,1)",
            (
                iso_sw["workspace"]["workspace_id"],
                iso_session["session_id"],
                str(iso_base_id.kind),
                iso_base_id.mode,
                iso_base_id.digest,
                REGULAR_MODE,
                content_identity(ObjectKind.REGULAR, REGULAR_MODE, iso_cand_body),
                iso_cand_hash,
                len(iso_cand_body),
            ),
        )
        con.commit()
    iso_cand_res = _cli(
        cluster,
        "export-iso-cand",
        [
            "change",
            "export",
            "iso-cand",
            "--kind",
            "candidate",
            "--format",
            "commit",
            "--branch",
            "from-iso-cand",
        ],
    )
    assert iso_cand_res["source_kind"] == "candidate"
    assert (
        git_run(cluster.repository, "show", f"{iso_cand_res['commit_oid']}:docs/b.md")
        == "isolated candidate body"
    )

    # 6. Published batch from an isolated session (--publish on switch back to shared).
    (private_dir / "docs/iso_pub.md").write_text("published from isolated\n")
    _switch(
        cluster,
        "iso-pub-switch",
        iso_session["session_id"],
        "--to",
        "shared",
        "--publish",
    )
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        iso_batch_id = con.execute(
            "SELECT batch_id FROM workspace_batches WHERE state='published' "
            "AND batch_id<>? ORDER BY created_at DESC LIMIT 1",
            (shared_batch_id,),
        ).fetchone()[0]
    iso_batch_res = _cli(
        cluster,
        "export-iso-batch",
        [
            "change",
            "export",
            iso_batch_id,
            "--kind",
            "batch",
            "--format",
            "commit",
            "--branch",
            "from-iso-batch",
        ],
    )
    assert iso_batch_res["source_kind"] == "batch"
    assert (
        git_run(
            cluster.repository, "show", f"{iso_batch_res['commit_oid']}:docs/iso_pub.md"
        )
        == "published from isolated"
    )

    # Also verify human (non-JSON) CLI output prints the commit ID cleanly.
    human_proc = cluster._spawn(
        "export-human",
        [
            "-m",
            "llm_cli",
            "--profile",
            "test",
            "--plain",
            "change",
            "export",
            iso_batch_id,
            "--format",
            "commit",
            "--intent",
            "human-commit-id",
        ],
    )
    assert human_proc.wait(timeout=60) == 0, cluster.diagnostics()
    human_out = (cluster.root / "export-human.log").read_text()
    assert "commit_oid:" in human_out
    assert "refs/llm-coord/exports/human-commit-id" in human_out

    # Checkout HEAD never moved through any export, and no outside Git event fired.
    assert git_run(cluster.repository, "rev-parse", "HEAD") == base_head
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        assert (
            con.execute(
                "SELECT count(*) FROM checkout_events WHERE event_type LIKE 'git.%'"
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize("private_value", [False, True])
def test_real_cli_refuses_screened_commit_export_without_leaking_secret(
    cluster: _Cluster,
    private_value: bool,
) -> None:
    assert not contains_secret_material(_CANARY)
    identifier, _, _ = _held(cluster, with_runtime=private_value)
    secret = _CANARY if private_value else "sk-" + "0" * 40
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        encoded = con.execute(
            "SELECT proposal_json FROM task_workflows WHERE task_id=?", (identifier,)
        ).fetchone()[0]
        files = list(decode_files(encoded))
        files[0] = replace(files[0], content=secret.encode())
        con.execute(
            "UPDATE task_workflows SET proposal_json=? WHERE task_id=?",
            (encode_files(tuple(files)), identifier),
        )
        con.commit()

    result = _cli(
        cluster,
        "refuse-screened-commit",
        [
            "change",
            "export",
            identifier,
            "--format",
            "commit",
            "--branch",
            "must-not-create",
            "--intent",
            "private-commit-source",
        ],
        exit_code=65,
    )
    assert result["error"]["code"] == "REPOSITORY_UNSAFE"
    assert result["error"]["details"]["path"] == "docs/a.md"
    assert secret not in repr(result)
    assert (
        run_git(
            cluster.repository,
            ["show-ref", "--verify", "refs/heads/must-not-create"],
            check=False,
        ).returncode
        != 0
    )
    with closing(sqlite3.connect(cluster.paths.control_db)) as con:
        assert (
            con.execute("SELECT count(*) FROM commit_export_intents").fetchone()[0] == 0
        )
        assert secret not in "\n".join(con.iterdump())
    for log in [
        *cluster.root.glob("*.log"),
        *cluster.paths.log_file.parent.glob("*.jsonl"),
    ]:
        assert secret not in log.read_text(), log


def _paused_commit_daemon_entry() -> None:
    from test_cli_process_orchestration import _daemon_entry

    original = CommitExporter._export

    def paused(self: CommitExporter, *args: Any, **kwargs: Any) -> Any:
        signals = Path(os.environ["ORCHESTRATION_SIGNALS"])
        (signals / "commit-export-ready").touch()
        _wait(lambda: (signals / "commit-export-release").exists(), timeout=30)
        return original(self, *args, **kwargs)

    CommitExporter._export = paused  # type: ignore[method-assign]
    _daemon_entry()


class _PausedCommitCluster(_Cluster):
    def _spawn(self, name: str, args: list[str]) -> Any:
        if name == "daemon":
            args = [
                "-c",
                "from test_commit_exports import _paused_commit_daemon_entry; "
                "_paused_commit_daemon_entry()",
            ]
        return super()._spawn(name, args)


def test_slow_commit_export_does_not_hold_daemon_or_publication_lock(
    tmp_path: Path,
    repository_factory: Any,
) -> None:
    root = repository_factory(tmp_path, {"docs/a.md": "base a\n"})
    with TemporaryDirectory(prefix="c23-rpc-", dir="/tmp") as runtime:
        group = _PausedCommitCluster(tmp_path, root, runtime)
        try:
            identifier, _, authenticated = _held(group)
            process = group._spawn(
                "slow-commit-export",
                [
                    "-m",
                    "llm_cli",
                    "--profile",
                    "test",
                    "--json",
                    "change",
                    "export",
                    identifier,
                    "--format",
                    "commit",
                    "--branch",
                    "non-blocking-export",
                ],
            )
            _wait(lambda: (group.signals / "commit-export-ready").exists())
            try:
                fast = DaemonClient(group.paths, timeout_seconds=2.0)
                assert fast.call("repo.list", autostart=False)
                current = fast.call(
                    "workspace.read_file",
                    {**authenticated, "relative_path": "docs/a.md"},
                    autostart=False,
                )
                assert current["content"] == "base a\n"
            finally:
                (group.signals / "commit-export-release").touch()
            assert process.wait(timeout=60) == 0, group.diagnostics()
        finally:
            (group.signals / "commit-export-release").touch()
            group.close()


def test_crash_under_physical_authority_leaves_checkout_clean_and_retries(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
    git_run: Callable[..., str],
) -> None:
    """Crash inside commit/ref publication under PhysicalAuthority never
    strands a dirty checkout marker and converges on retry."""
    import threading

    from llm_cli.storage.control import ControlStore
    from llm_cli.workspace.authority import PhysicalAuthority
    from llm_cli.workspace.batches import SharedBatchPublisher

    repo = repository_factory(tmp_path, {"a.txt": "base\n"})
    store = ControlStore(tmp_path / "control.sqlite3")
    store.initialize()
    authority = PhysicalAuthority(
        store,
        "test",
        "boot-1",
        tmp_path / "daemon.sock",
        root=tmp_path / "authority",
    )
    store.authority = authority
    try:
        reg = store.register_repository(
            repo_key="c" * 64,
            display_name="auth fixture",
            git_common_dir=str(repo / ".git"),
            main_worktree_path=str(repo),
            target_ref="refs/heads/main",
            path_case_insensitive=False,
        )
        checkout = store.ensure_checkout(
            repository=reg,
            canonical_path=str(repo),
            git_common_dir=str(repo / ".git"),
        )
        ws = store.ensure_shared_workspace(checkout)
        store.open_session(
            session_id="s1",
            checkout_id=checkout.checkout_id,
            resume_token_hash=hashlib.sha256(b"s1").hexdigest(),
            provider="fake",
            model="fake",
            workspace_id=ws.workspace_id,
        )
        with store.connection() as con:
            con.execute("UPDATE sessions SET state='active'")

        pub = SharedBatchPublisher(store, tmp_path / "candidates", threading.RLock())
        before, orig = read_identified_path(repo / "a.txt")
        pub.publish(
            "auth-batch",
            "s1",
            (BatchFile("a.txt", before, b"after\n", REGULAR_MODE, orig),),
            ("*",),
        )
        authority.release_idle(force=True)
    finally:
        authority.close()

    script = """
import os, sys
from pathlib import Path
from llm_cli.storage.control import ControlStore
from llm_cli.workspace.authority import PhysicalAuthority
from llm_cli.workspace.commit_exports import CommitExporter
store = ControlStore(Path(sys.argv[1]))
authority = PhysicalAuthority(
    store, "test", "boot-crash", Path(sys.argv[5]), root=Path(sys.argv[2])
)
store.authority = authority
exporter = CommitExporter(
    store,
    Path(sys.argv[3]),
    Path(sys.argv[4]),
    fault=lambda step: os._exit(86) if step == "ref_published" else None,
)
exporter.export("auth-batch", intent_id="auth-intent", branch="auth-branch")
"""
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(store.path),
            str(tmp_path / "authority"),
            str(tmp_path / "candidates"),
            str(tmp_path / "exports"),
            str(tmp_path / "daemon.sock"),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        },
    )
    assert child.returncode == 86, child.stderr

    # Re-open authority cleanly after crash (must NOT require foreign/dirty recovery!).
    reopened = PhysicalAuthority(
        store,
        "test",
        "boot-2",
        tmp_path / "daemon.sock",
        root=tmp_path / "authority",
    )
    store.authority = reopened
    try:
        exporter = CommitExporter(store, tmp_path / "candidates", tmp_path / "exports")
        result = exporter.export(
            "auth-batch", intent_id="auth-intent", branch="auth-branch"
        )
        assert result["state"] == "exported"
        assert (
            git_run(repo, "rev-parse", "refs/heads/auth-branch") == result["commit_oid"]
        )
    finally:
        reopened.close()


def test_staged_candidate_with_onto_uses_verified_parent_before_bytes(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    from llm_cli.workspace.broker import store_candidate_content
    from llm_cli.workspace.identity import content_identity

    first_head = git_run(batch_env.repository, "rev-parse", "HEAD")
    base_id = identify_path(batch_env.repository / "a.txt")
    body = b"candidate replacement\n"
    content_hash = store_candidate_content(batch_env.publisher.candidate_dir, body)
    with batch_env.store.connection() as con:
        con.execute(
            "INSERT INTO workspace_candidates("
            "candidate_id,workspace_id,session_id,relative_path,generation,"
            "base_kind,base_mode,base_digest,result_kind,result_mode,"
            "result_digest,content_hash,byte_count,state,created_at,updated_at) "
            "VALUES ('old-cand',?,'first','a.txt',1,?,?,?,'regular',"
            "?,?,?,?,'staged',1,1)",
            (
                batch_env.workspace_id,
                str(base_id.kind),
                base_id.mode,
                base_id.digest,
                REGULAR_MODE,
                content_identity(ObjectKind.REGULAR, REGULAR_MODE, body),
                content_hash,
                len(body),
            ),
        )
        con.commit()
    # Move BOTH working tree and HEAD forward so only first_head has base bytes.
    (batch_env.repository / "a.txt").write_text("newer head content\n")
    git_run(batch_env.repository, "add", "a.txt")
    git_run(batch_env.repository, "commit", "-m", "advance past candidate base")

    result = _commit_exporter(batch_env, tmp_path).export(
        "old-cand",
        kind="candidate",
        intent_id="cand-onto",
        onto=first_head,
        branch="cand-on-old-base",
    )
    assert result["parent_oid"] == first_head
    assert (
        git_run(batch_env.repository, "show", f"{result['commit_oid']}:a.txt")
        == "candidate replacement"
    )


def test_configured_git_filter_is_refused_without_executing_driver(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    _batch(batch_env)
    marker = tmp_path / "filter-ran"
    git_run(
        batch_env.repository,
        "config",
        "filter.probe.clean",
        f"touch {shlex.quote(str(marker))}; cat",
    )
    with pytest.raises(LlmCoordError, match="filters"):
        _commit_exporter(batch_env, tmp_path).export(
            "published-batch", intent_id="filtered-repo", branch="must-not-exist"
        )
    assert not marker.exists()
    assert (
        run_git(
            batch_env.repository,
            ["show-ref", "--verify", "refs/heads/must-not-exist"],
            check=False,
        ).returncode
        != 0
    )


def test_non_ref_intent_id_uses_deterministic_hashed_internal_ref(
    batch_env: BatchEnvironment,
    tmp_path: Path,
    git_run: Callable[..., str],
) -> None:
    _batch(batch_env)
    exporter = _commit_exporter(batch_env, tmp_path)
    tricky_intent = "review:1/2 space..bad.lock"
    first = exporter.export("published-batch", intent_id=tricky_intent)
    assert first["ref"].startswith("refs/llm-coord/exports/sha256-")
    assert (
        git_run(batch_env.repository, "rev-parse", first["ref"]) == first["commit_oid"]
    )
    assert exporter.export("published-batch", intent_id=tricky_intent) == first


def test_git_environment_allowlists_reject_unapproved_overrides_and_keys(
    tmp_path: Path,
    repository_factory: Callable[..., Path],
) -> None:
    from llm_cli.git.environment import read_git_identity_config

    repo = repository_factory(tmp_path, {"a.txt": "x\n"})
    with pytest.raises(ValueError, match="unsupported Git environment override"):
        run_git(repo, ["rev-parse", "HEAD"], extra_env={"GIT_DIR": "/tmp"})
    with pytest.raises(ValueError, match="unsupported passive Git identity"):
        read_git_identity_config(repo, "core.hooksPath")
