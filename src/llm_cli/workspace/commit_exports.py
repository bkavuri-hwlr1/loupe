"""Build exact-base Git trees, commits, and refs for explicit source exports.

Only manifests, hashes, fixed commit metadata, and object/ref receipts enter
SQLite. Source bodies stay in owner-private content-addressed files. Neither
HEAD, the checkout index, the working tree, nor any existing branch or tag is
ever modified.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from llm_cli.agent.source_policy import ensure_safe_source
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.git.environment import run_git
from llm_cli.git.integrate import (
    CommitIdentity,
    assert_export_ref_absent,
    create_export_commit,
    create_export_ref,
    format_commit_timestamp,
    internal_export_ref,
    read_commit_identity,
    read_export_ref,
    resolve_export_parent,
    validate_export_branch_name,
    verify_export_commit,
    verify_export_tree_exists,
)
from llm_cli.git.worktrees import resolve_exact_commit
from llm_cli.paths import AppPaths
from llm_cli.storage.connection import immediate_transaction
from llm_cli.storage.control import ControlStore
from llm_cli.workspace.authority import managed_pin
from llm_cli.workspace.batches import BatchFile
from llm_cli.workspace.exports import (
    _KINDS,
    SourceExporter,
    _hash,
    _json,
    _unsafe,
    check_export_privacy,
)
from llm_cli.workspace.identity import DIRECTORY_MODE, ObjectKind
from llm_cli.workspace.patches import export_manifest

if TYPE_CHECKING:
    from llm_cli.workspace.isolated import IsolatedWorkspaceManager

_MAX_MESSAGE_BYTES = 65_536


def _blob_oid(body: bytes, parent: str) -> str:
    algorithm = "sha1" if len(parent) == 40 else "sha256"
    digest = hashlib.new(algorithm, f"blob {len(body)}\0".encode())
    digest.update(body)
    return digest.hexdigest()


def _tree_entries(
    repository: Path, parent: str, changed: set[str]
) -> dict[str, tuple[str, str]]:
    names = {parent.as_posix() for path in changed for parent in Path(path).parents}
    names.discard(".")
    names.update(changed)
    # ls-tree with -t -r would also return every descendant of a selected
    # directory. Query same-depth components together instead, so each
    # response is bounded by the number of requested names.
    levels: dict[int, list[str]] = {}
    for name in sorted(names):
        levels.setdefault(len(Path(name).parts), []).append(":(literal)" + name)
    entries: dict[str, tuple[str, str]] = {}
    for level in levels.values():
        # Normalized paths can be up to 1000 characters. Bound argv on macOS.
        for start in range(0, len(level), 32):
            result = run_git(
                repository,
                [
                    "ls-tree",
                    "--full-tree",
                    "-z",
                    parent,
                    "--",
                    *level[start : start + 32],
                ],
                text=False,
            )
            assert isinstance(result.stdout, bytes)
            for record in result.stdout.split(b"\0"):
                if record:
                    header, path_bytes = record.split(b"\t", 1)
                    mode, _, oid = header.decode("ascii").split()
                    entries[os.fsdecode(path_bytes)] = (mode, oid)
    return entries


def _implicit_directory_markers(files: tuple[BatchFile, ...]) -> set[str]:
    non_dirs = [
        item.relative_path
        for item in files
        if item.content is not None and item.mode != DIRECTORY_MODE
    ]
    implicit: set[str] = set()
    for item in files:
        if item.base.absent and item.mode == DIRECTORY_MODE:
            prefix = item.relative_path + "/"
            if any(path.startswith(prefix) for path in non_dirs):
                implicit.add(item.relative_path)
    return implicit


def _check_base(repository: Path, parent: str, files: tuple[BatchFile, ...]) -> None:
    changed = {item.relative_path for item in files}
    implicit_dirs = _implicit_directory_markers(files)
    entries = _tree_entries(repository, parent, changed)
    mismatches = []
    for item in files:
        path = item.relative_path
        if item.base.kind == ObjectKind.DIRECTORY_MARKER or item.mode == DIRECTORY_MODE:
            if path not in implicit_dirs:
                raise LlmCoordError(
                    ErrorCode.CONFIG_INVALID,
                    "Git cannot export an explicit directory marker",
                    {"path": path},
                )
            if path in entries and entries[path][0] != "040000":
                mismatches.append(path)
            continue
        expected = None
        if not item.base.absent:
            if item.original is None:
                raise LlmCoordError(
                    ErrorCode.CONFIG_INVALID,
                    "exact before bytes are unavailable for commit export",
                    {"path": path},
                )
            expected = (item.base.mode, _blob_oid(item.original, parent))
        if entries.get(path) != expected:
            mismatches.append(path)
            continue
        # Adding a child through a file (or gitlink) would silently replace
        # that parent. The same ambiguity can appear within the change itself.
        for ancestor in Path(path).parents:
            name = ancestor.as_posix()
            if (name in changed and name not in implicit_dirs) or (
                name in entries and entries[name][0] != "040000"
            ):
                mismatches.append(path)
                break
    if mismatches:
        raise LlmCoordError(
            ErrorCode.TARGET_MOVED,
            "export base differs from the parent; select a matching --onto "
            "commit or export a patch",
            {"paths": sorted(set(mismatches))},
        )


def _check_attributes(repository: Path, paths: list[str], index: Path) -> None:
    if not paths:
        return
    # Check the live attributes and the private index. On --onto, these may
    # differ. Refuse conversions without running any repository filter driver.
    attributes = ["filter", "text", "crlf", "eol", "working-tree-encoding", "ident"]
    for options in ([], ["--cached"]):
        result = run_git(
            repository,
            ["check-attr", *options, "--stdin", "-z", *attributes],
            private_index=index,
            input_data=b"\0".join(map(os.fsencode, paths)) + b"\0",
            text=False,
        )
        assert isinstance(result.stdout, bytes)
        fields = result.stdout.removesuffix(b"\0").split(b"\0")
        for path, _, value in zip(fields[::3], fields[1::3], fields[2::3], strict=True):
            if value not in (b"unspecified", b"unset"):
                raise LlmCoordError(
                    ErrorCode.REPOSITORY_UNSAFE,
                    "commit export requires paths without Git content conversions",
                    {"path": os.fsdecode(path)},
                )
    autocrlf = run_git(repository, ["config", "--get", "core.autocrlf"], check=False)
    if autocrlf.returncode != 1 and (
        autocrlf.returncode != 0 or str(autocrlf.stdout).strip().lower() != "false"
    ):
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "commit export requires paths without automatic line-ending conversion",
        )


def build_export_tree(
    repository: Path,
    parent_oid: str,
    files: tuple[BatchFile, ...],
    *,
    source_root: Path,
    runtime_paths: tuple[str, ...],
    fallback_root: Path | None = None,
) -> str:
    """Return an unreachable tree for a previously frozen, screened change.

    The caller supplies the exact parent recorded in the export intent.
    This operation can be replayed without creating a commit or reference.
    """
    if not source_root.is_dir() and (
        fallback_root is None or not fallback_root.is_dir()
    ):
        raise LlmCoordError(ErrorCode.REPOSITORY_UNSAFE, "export source is unavailable")
    export_manifest(files)
    check_export_privacy(source_root, files, runtime_paths, fallback_root=fallback_root)
    parent = resolve_exact_commit(repository, parent_oid)
    _check_base(repository, parent, files)
    regular = [
        item.relative_path
        for item in files
        if item.base.kind == ObjectKind.REGULAR or item.mode in ("100644", "100755")
    ]
    with TemporaryDirectory(prefix="loupe-export-index-") as directory:
        index = Path(directory) / "index"
        run_git(repository, ["read-tree", parent], private_index=index)
        _check_attributes(repository, regular, index)
        updates = bytearray()
        for item in files:
            if item.mode == DIRECTORY_MODE:
                continue
            mode, oid = "0", "0" * len(parent)
            if item.content is not None:
                result = run_git(
                    repository,
                    ["hash-object", "--no-filters", "-w", "--stdin"],
                    text=False,
                    input_data=item.content,
                )
                assert isinstance(result.stdout, bytes)
                mode, oid = item.mode, result.stdout.decode("ascii").strip()
            updates.extend(
                f"{mode} {oid}\t".encode() + os.fsencode(item.relative_path) + b"\0"
            )
        run_git(
            repository,
            ["-c", "core.ignoreCase=false", "update-index", "-z", "--index-info"],
            private_index=index,
            text=False,
            input_data=bytes(updates),
        )
        if any(Path(item.relative_path).name == ".gitattributes" for item in files):
            _check_attributes(repository, regular, index)
        tree = run_git(repository, ["write-tree"], private_index=index)
        assert isinstance(tree.stdout, str)
        return tree.stdout.strip()


def _check_message_privacy(
    source_root: Path, message: str, *, fallback_root: Path | None = None
) -> None:
    encoded = message.encode("utf-8")
    roots = (
        (source_root,)
        if fallback_root is None or fallback_root == source_root
        else (source_root, fallback_root)
    )
    for candidate_root in roots:
        try:
            ensure_safe_source(candidate_root, encoded)
        except LlmCoordError:
            raise _unsafe(
                "screened content cannot appear in commit export message"
            ) from None


def _prepare_message(
    message: str | None,
    *,
    source_kind: str,
    source_id: str,
    source_root: Path,
    fallback_root: Path | None = None,
) -> str:
    if message is None:
        safe_id = (
            "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in source_id).strip()
            or "change"
        )
        text = f"Export {source_kind} {safe_id}\n"
    else:
        if (
            not isinstance(message, str)
            or "\x00" in message
            or not message.strip()
            or len(message.encode("utf-8")) > _MAX_MESSAGE_BYTES
        ):
            raise LlmCoordError(
                ErrorCode.CONFIG_INVALID,
                "commit export --message must be non-empty UTF-8 up to 64 KiB",
            )
        text = message if message.endswith("\n") else message + "\n"
    _check_message_privacy(source_root, text, fallback_root=fallback_root)
    return text


def _reflog_message(intent_id: str) -> str:
    clean = "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in intent_id)[:128]
    return f"loupe export {clean}".strip()


class CommitExporter:
    """Durable, idempotent Git commit and branch exporter for frozen changes."""

    def __init__(
        self,
        store: ControlStore,
        candidate_dir: Path,
        storage: Path,
        *,
        isolated: IsolatedWorkspaceManager | None = None,
        fault: Callable[[str], None] = lambda phase: None,
    ) -> None:
        self.store = store
        self.candidate_dir = candidate_dir
        self.storage = storage
        self.isolated = isolated
        self.fault = fault
        self._exporter = SourceExporter(
            store, candidate_dir, storage, isolated=isolated
        )

    def get(self, intent_id: str) -> dict[str, Any] | None:
        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT * FROM commit_export_intents WHERE export_intent_id=?",
                (intent_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def _update(self, row: dict[str, Any], **fields: Any) -> dict[str, Any]:
        allowed = {"state", "tree_oid", "commit_oid", "terminal_at"}
        if not fields or not set(fields) <= allowed:
            raise ValueError("invalid commit export transition")
        with self.store.connection() as connection, immediate_transaction(connection):
            changed = connection.execute(
                "UPDATE commit_export_intents SET "
                + ",".join(field + "=?" for field in fields)
                + ",state_version=state_version+1,updated_at=? "
                "WHERE export_intent_id=? AND state_version=?",
                (
                    *fields.values(),
                    self.store._now(None),
                    row["export_intent_id"],
                    row["state_version"],
                ),
            ).rowcount
            if changed != 1:
                raise _unsafe("commit export intent changed; inspect before retrying")
        current = self.get(str(row["export_intent_id"]))
        assert current is not None
        return current

    @contextmanager
    def _git_store_lock(self, root: Path) -> Iterator[None]:
        # Serialize shared Git common-store writes without writing a dirty
        # working-tree marker on the physical checkout.
        if self.store.authority is None:
            yield
        else:
            with self.store.authority.pin(root, git_store=True):
                yield

    def export(
        self,
        identifier: str,
        *,
        intent_id: str,
        kind: str | None = None,
        branch: str | None = None,
        onto: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        try:
            return self._export(
                identifier,
                intent_id=intent_id,
                kind=kind,
                branch=branch,
                onto=onto,
                message=message,
            )
        except LlmCoordError:
            raise
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            raise _unsafe(
                "commit export record or object could not be verified; "
                "inspect before retrying"
            ) from None

    def _export(
        self,
        identifier: str,
        *,
        intent_id: str,
        kind: str | None = None,
        branch: str | None = None,
        onto: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        if (
            not isinstance(identifier, str)
            or not identifier
            or len(identifier) > 256
            or not isinstance(intent_id, str)
            or not intent_id
            or len(intent_id) > 128
            or kind not in (None, *_KINDS)
            or (branch is not None and (not isinstance(branch, str) or not branch))
            or (onto is not None and (not isinstance(onto, str) or not onto))
            or (message is not None and not isinstance(message, str))
        ):
            raise LlmCoordError(
                ErrorCode.CONFIG_INVALID, "invalid commit export request"
            )
        request_hash = _hash(
            _json(
                {
                    "id": identifier,
                    "kind": kind,
                    "format": "commit",
                    "branch": branch,
                    "onto": onto,
                    "message": message,
                }
            ).encode()
        )
        with self._exporter._lock():
            if self._exporter.get(intent_id) is not None:
                raise LlmCoordError(
                    ErrorCode.CONFIG_INVALID,
                    "export intent is already bound to different arguments",
                )
            row = self.get(intent_id)
            if row is not None and row["canonical_request_hash"] != request_hash:
                raise LlmCoordError(
                    ErrorCode.CONFIG_INVALID,
                    "export intent is already bound to different arguments",
                )
            source = None if row else self._exporter._source(identifier, kind)
            checkout = self.store.get_checkout(
                str(row["checkout_id"]) if row else source.checkout_id if source else ""
            )
            if checkout is None:
                raise _unsafe("source export checkout is unavailable")
            root = Path(checkout.canonical_path)
            workspace_id = (
                str(row["source_workspace_id"])
                if row
                else source.workspace_id
                if source
                else ""
            )
            with managed_pin(self.store, root), self._exporter._activity(workspace_id):
                self._exporter._prime_privacy(workspace_id)
                if row is None:
                    assert source is not None
                    source_ws = self.store.get_workspace(source.workspace_id)
                    retired_isolated = (
                        source_ws is not None
                        and source_ws.mode == "isolated"
                        and source_ws.state == "retired"
                    )
                    if not source.root.is_dir() and not (
                        retired_isolated and root.is_dir()
                    ):
                        raise _unsafe("export source is unavailable")
                    target_ref = (
                        validate_export_branch_name(root, branch)
                        if branch is not None
                        else internal_export_ref(root, intent_id)
                    )
                    assert_export_ref_absent(
                        root,
                        target_ref,
                        branch_name=branch,
                        case_insensitive=checkout.path_case_insensitive,
                    )
                    parent_oid = resolve_export_parent(root, onto)
                    (
                        author_name,
                        author_email,
                        committer_name,
                        committer_email,
                    ) = read_commit_identity(root)
                    commit_message = _prepare_message(
                        message,
                        source_kind=source.kind,
                        source_id=source.identifier,
                        source_root=source.root,
                        fallback_root=root,
                    )
                    files, manifest, runtime = self._exporter.prepare_source(
                        source, extra_commit=(root, parent_oid)
                    )
                    _check_base(root, parent_oid, files)
                    self._exporter.persist_bodies(files)
                    commit_timestamp = format_commit_timestamp()
                    now = self.store._now(None)
                    with (
                        self.store.connection() as connection,
                        immediate_transaction(connection),
                    ):
                        connection.execute(
                            "INSERT INTO commit_export_intents("
                            "export_intent_id,idempotency_key,"
                            "canonical_request_hash,checkout_id,session_id,"
                            "source_workspace_id,source_kind,source_id,"
                            "source_attempt,source_root,runtime_paths_json,"
                            "source_manifest_json,onto_rev,parent_oid,"
                            "branch_name,target_ref,author_name,author_email,"
                            "committer_name,committer_email,commit_timestamp,"
                            "commit_message,state,created_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
                            "'requested',?,?)",
                            (
                                intent_id,
                                intent_id,
                                request_hash,
                                source.checkout_id,
                                source.session_id,
                                source.workspace_id,
                                source.kind,
                                source.identifier,
                                source.attempt,
                                str(source.root),
                                _json(runtime),
                                _json(manifest),
                                onto,
                                parent_oid,
                                branch,
                                target_ref,
                                author_name,
                                author_email,
                                committer_name,
                                committer_email,
                                commit_timestamp,
                                commit_message,
                                now,
                                now,
                            ),
                        )
                    self.fault("intent_recorded")
                    row = self.get(intent_id)
                    assert row is not None

                files = self._exporter._cached_files(row)
                source_root = Path(row["source_root"])
                runtime_paths = tuple(json.loads(row["runtime_paths_json"]))
                if not source_root.is_dir() and not root.is_dir():
                    raise _unsafe("export source is unavailable")
                check_export_privacy(
                    source_root, files, runtime_paths, fallback_root=root
                )
                _check_message_privacy(
                    source_root, str(row["commit_message"]), fallback_root=root
                )
                identity = CommitIdentity(
                    author_name=str(row["author_name"]),
                    author_email=str(row["author_email"]),
                    committer_name=str(row["committer_name"]),
                    committer_email=str(row["committer_email"]),
                    timestamp=str(row["commit_timestamp"]),
                )

                def ensure_tree(current: dict[str, Any]) -> str:
                    recorded = current["tree_oid"]
                    if recorded is not None and verify_export_tree_exists(
                        root, str(recorded)
                    ):
                        return str(recorded)
                    with self._git_store_lock(root):
                        built = build_export_tree(
                            root,
                            str(current["parent_oid"]),
                            files,
                            source_root=source_root,
                            runtime_paths=runtime_paths,
                            fallback_root=root,
                        )
                    if recorded is not None and built != str(recorded):
                        raise _unsafe(
                            "rebuilt export tree no longer matches recorded intent"
                        )
                    return built

                def ensure_commit(current: dict[str, Any]) -> str:
                    recorded_tree = str(current["tree_oid"])
                    recorded_commit = current["commit_oid"]
                    if recorded_commit is not None and verify_export_commit(
                        root,
                        str(recorded_commit),
                        expected_tree_oid=recorded_tree,
                        expected_parent_oid=str(current["parent_oid"]),
                    ):
                        return str(recorded_commit)
                    tree_oid = ensure_tree(current)
                    with self._git_store_lock(root):
                        created = create_export_commit(
                            root,
                            tree_oid=tree_oid,
                            parent_oid=str(current["parent_oid"]),
                            message=str(current["commit_message"]),
                            identity=identity,
                        )
                    if recorded_commit is not None and created != str(recorded_commit):
                        raise _unsafe(
                            "rebuilt export commit no longer matches recorded intent"
                        )
                    return created

                if row["state"] == "requested":
                    tree_oid = ensure_tree(row)
                    self.fault("tree_built")
                    row = self._update(row, state="tree_ready", tree_oid=tree_oid)
                    self.fault("tree_recorded")

                if row["state"] == "tree_ready":
                    commit_oid = ensure_commit(row)
                    self.fault("commit_built")
                    row = self._update(row, state="commit_ready", commit_oid=commit_oid)
                    self.fault("commit_recorded")

                if row["state"] == "commit_ready":
                    ensure_commit(row)
                    assert_export_ref_absent(
                        root,
                        str(row["target_ref"]),
                        branch_name=row["branch_name"],
                        case_insensitive=checkout.path_case_insensitive,
                    )
                    row = self._update(row, state="publishing_ref")
                    self.fault("ref_prepared")

                if row["state"] == "publishing_ref":
                    commit_oid = ensure_commit(row)
                    with self._git_store_lock(root):
                        existing = read_export_ref(root, str(row["target_ref"]))
                        if existing is None:
                            assert_export_ref_absent(
                                root,
                                str(row["target_ref"]),
                                branch_name=row["branch_name"],
                                case_insensitive=checkout.path_case_insensitive,
                            )
                        create_export_ref(
                            root,
                            ref=str(row["target_ref"]),
                            commit_oid=commit_oid,
                            reflog_message=_reflog_message(
                                str(row["export_intent_id"])
                            ),
                            branch_name=row["branch_name"],
                            allow_existing_match=True,
                            case_insensitive=checkout.path_case_insensitive,
                        )
                    self.fault("ref_published")
                    row = self._update(
                        row,
                        state="exported",
                        terminal_at=self.store._now(None),
                    )
                    self.fault("export_recorded")

                if row["state"] == "exported":
                    actual = read_export_ref(root, str(row["target_ref"]))
                    if actual != row["commit_oid"] or not verify_export_commit(
                        root,
                        str(row["commit_oid"]),
                        expected_tree_oid=str(row["tree_oid"]),
                        expected_parent_oid=str(row["parent_oid"]),
                    ):
                        raise LlmCoordError(
                            ErrorCode.TARGET_MOVED,
                            "exported ref no longer matches the recorded commit; "
                            "inspect before retrying",
                            {
                                "ref": row["target_ref"],
                                "expected_oid": row["commit_oid"],
                                "actual_oid": actual,
                            },
                        )
                    return self._result(row)

                raise _unsafe("commit export intent is in an unknown state")

    def _result(self, row: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "export_intent_id": row["export_intent_id"],
            "state": "exported",
            "source_kind": row["source_kind"],
            "source_id": row["source_id"],
            "format": "commit",
            "commit_oid": row["commit_oid"],
            "parent_oid": row["parent_oid"],
            "tree_oid": row["tree_oid"],
            "ref": row["target_ref"],
            "files": len(json.loads(row["source_manifest_json"])),
        }
        if row["branch_name"] is not None:
            result["branch"] = row["branch_name"]
        return result


def export_commit_source(
    store: ControlStore,
    paths: AppPaths,
    params: Mapping[str, Any],
    isolated: IsolatedWorkspaceManager | None = None,
) -> dict[str, Any]:
    required = ("identifier", "export_intent_id")
    if any(
        not isinstance(params.get(name), str) or not params[name] for name in required
    ):
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "commit export requires ID and intent",
        )
    kind = params.get("kind")
    if kind not in (None, *_KINDS):
        raise LlmCoordError(ErrorCode.CONFIG_INVALID, "invalid source export kind")
    return CommitExporter(
        store,
        paths.candidate_dir,
        paths.data_dir / "source-exports",
        isolated=isolated,
    ).export(
        params["identifier"],
        intent_id=params["export_intent_id"],
        kind=kind,
        branch=params.get("branch"),
        onto=params.get("onto"),
        message=params.get("message"),
    )


__all__ = ["CommitExporter", "build_export_tree", "export_commit_source"]
