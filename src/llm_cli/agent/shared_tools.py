"""Model tools with private candidate bytes over a coordinated shared checkout.

Source tools stage candidates without writing the checkout. The execution
runner publishes them after the agent finishes, comparing each path with its
last full-file observation. A runner may explicitly materialize the overlay in
an admitted isolated worktree before launching a managed process. Checkpoints
retain observations and pending bytes so replay cannot silently adopt another
session's base.
"""

from __future__ import annotations

import base64
import binascii
import difflib
import hashlib
import json
import os
import threading
from _thread import RLock
from collections import deque
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from llm_cli.agent.bounded_search import SearchBudget, SearchError, SearchSnapshot
from llm_cli.agent.hooks import EDITED_PATH
from llm_cli.agent.limits import ExecutionLimits
from llm_cli.agent.source_policy import (
    contains_unsafe_source,
    ensure_safe_source,
    excluded_paths,
)
from llm_cli.agent.tools import (
    ToolBroker,
    ToolBudgetExhausted,
    ToolOutcome,
    _bounded_children,
    _display_path,
    _error,
    _listing_response,
    _ok,
    _page_options,
    _read_range,
    _read_response,
    _search_response,
    _string,
)
from llm_cli.coordination.scopes import (
    normalize_changed_path,
    normalize_scope,
    uncovered_paths,
)
from llm_cli.errors import LlmCoordError
from llm_cli.ids import new_id
from llm_cli.mcp.tools import PREFIX as MCP_PREFIX
from llm_cli.workspace.batches import BatchFile, candidate_target, result_identity
from llm_cli.workspace.broker import (
    MAX_SHARED_TEXT_BYTES,
    WorkspaceBrokerError,
    _open_publication_parent,
    atomic_delete_file,
    atomic_replace_regular_file,
    atomic_replace_symlink,
    read_candidate_path,
    validate_symlink_target,
    workspace_target,
)
from llm_cli.workspace.identity import (
    ABSENT,
    DIRECTORY_MODE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    SYMLINK_MODE,
    FileIdentity,
    IdentityError,
    ObjectKind,
    content_identity,
    read_identified_path,
)
from llm_cli.workspace.merge import (
    BASE_LABEL,
    OURS_LABEL,
    THEIRS_LABEL,
    has_conflict_markers,
    merge_text,
)

_MAX_CANDIDATES = 50
# Rounds of merging onto the checkout and rerunning checks before finishing,
# for when other sessions keep publishing while checks run.
CATCH_UP_ROUNDS = 3
_MAX_OBSERVATIONS = 200
_MAX_RETAINED_BYTES = 4 * 1024 * 1024


def _materialized_result_matches(current: FileIdentity, expected: FileIdentity) -> bool:
    if current != expected:
        return False
    if expected.permissions is None:
        return True
    return (
        current.permissions is not None
        and current.permissions & ~expected.permissions == 0
    )


# Directory entries gathered before one exclusion check during a search.
_SEARCH_BATCH_ENTRIES = 1_000


@dataclass(frozen=True, slots=True)
class _Observation:
    base: FileIdentity
    content: bytes | None


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """What moving pending edits onto files that changed underneath them did."""

    merged: tuple[str, ...] = ()
    conflicted: tuple[str, ...] = ()
    # The checkout already holds exactly these edits.
    adopted: tuple[str, ...] = ()
    # Deleted on one side and changed on the other: the edit was set aside.
    dropped: tuple[str, ...] = ()
    # Changed into something the tools may not read; publication will refuse.
    unmerged: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return any(
            (self.merged, self.conflicted, self.adopted, self.dropped, self.unmerged)
        )

    @property
    def clean(self) -> bool:
        """Whether every edit went onto the current files as it was."""

        return not (self.conflicted or self.dropped or self.unmerged)

    def payload(self) -> dict[str, object]:
        return {
            "merged": list(self.merged),
            "conflicted": list(self.conflicted),
            "adopted": list(self.adopted),
            "dropped": list(self.dropped),
            "unmerged": list(self.unmerged),
        }

    def note(self) -> str:
        """Tell the model what happened, or "" when nothing changed."""

        if not self:
            return ""
        lines = [
            "Files you edited changed in the shared checkout since you read them "
            "(another session published, or someone edited them):"
        ]
        lines += [
            f"- {path}: your edits were merged onto its current version."
            for path in self.merged
        ]
        lines += [
            f"- {path}: your edits conflict with its current version. The file "
            f"now holds conflict markers (<<<<<<< {OURS_LABEL}, ||||||| "
            f"{BASE_LABEL}, =======, >>>>>>> {THEIRS_LABEL}). Read it and "
            "resolve every conflict with apply_patch, keeping both changes "
            "where they belong."
            for path in self.conflicted
        ]
        lines += [
            f"- {path}: the checkout already has your edits; nothing is pending."
            for path in self.adopted
        ]
        lines += [
            f"- {path}: it was deleted, or changed after you deleted it, so your "
            "edit was set aside. Read it again and redo the edit if it is still "
            "needed."
            for path in self.dropped
        ]
        lines += [
            f"- {path}: it changed in a way that cannot be merged, so publication "
            "will refuse your edit to it."
            for path in self.unmerged
        ]
        if self.merged or self.conflicted:
            lines.append(
                "Read merged files again before replacing them with write_file."
            )
        return "\n".join(lines)


class _ReadBatch:
    """Work a batch of reads shares, done once while the barrier is held."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._results: dict[Hashable, Future[object]] = {}

    def once[T](self, key: Hashable, compute: Callable[[], T]) -> T:
        with self._lock:
            pending = self._results.get(key)
            owner = pending is None
            if pending is None:
                pending = self._results[key] = Future()
        if owner:
            try:
                value = compute()
            except BaseException as exc:
                # A failure is the caller's own: a search that ran out of time
                # must not cut short another search's budget.
                with self._lock:
                    del self._results[key]
                pending.set_exception(exc)
                raise
            pending.set_result(value)
            return value
        try:
            return pending.result()  # type: ignore[return-value]
        except BaseException:
            return compute()

    def keep(self, key: Hashable, value: object) -> None:
        """Record a value prepared ahead, for ``kept`` to return."""

        done: Future[object] = Future()
        done.set_result(value)
        with self._lock:
            self._results[key] = done

    def kept(self, key: Hashable) -> object | None:
        with self._lock:
            done = self._results.get(key)
        return done.result() if done is not None and done.done() else None


@dataclass(slots=True)
class SharedToolBroker(ToolBroker):
    """Read shared source while accumulating one task's unpublished overlay.

    Ignored files and nested repositories are excluded from this tool surface.
    This is a cooperative boundary, not a sandbox for arbitrary processes.
    Reads outside the write claim remain available for source context.
    """

    publication_lock: RLock = field(default_factory=RLock)
    guard: Callable[[], None] | None = None
    # Session relevance metadata only; helpers share this callback while
    # keeping their write-authorizing observations private.
    on_read: Callable[[str, FileIdentity], None] | None = None
    _observations: dict[str, _Observation] = field(default_factory=dict, init=False)
    _contents: dict[str, bytes | None] = field(default_factory=dict, init=False)

    _binary: set[str] = field(default_factory=set, init=False)
    _modes: dict[str, str] = field(default_factory=dict, init=False)
    _permissions: dict[str, int] = field(default_factory=dict, init=False)
    # While a batch of reads prepares its answers: work its searches share.
    _batch: _ReadBatch | None = field(
        default=None, init=False, repr=False, compare=False
    )

    def tool_names(self) -> tuple[str, ...]:
        names = super(SharedToolBroker, self).tool_names()
        extra: tuple[str, ...] = ("read_binary", "read_symlink")
        if self.agent_mode != "plan" and self._helper_tools is None:
            extra += ("write_binary", "write_symlink")
        return (*names, *extra)

    def invoke(self, name: str, arguments: Mapping[str, object]) -> ToolOutcome:
        if self.pending_parent_notice() is not None:
            return ToolBroker.invoke(self, name, arguments)
        # Hooks run outside the publication lock: a slow hook must not hold
        # every other session's read barrier.
        if self.hooks is not None and name in self.tool_names():
            blocked = self.hooks.before_tool(name, arguments)
            if blocked is not None:
                return self._blocked_by_hook(*blocked)
        outcome = self._invoke_unhooked(name, arguments)
        if self.hooks is not None and not outcome.is_error and name in EDITED_PATH:
            outcome = self._after_edit_hooks(name, arguments, outcome)
        return outcome

    def _blocked_by_hook(self, hook: str, reason: str) -> ToolOutcome:
        # A blocked call still counts, so a model cannot retry it forever.
        with self._budget_lock:
            if self.usage.calls >= self.limits.max_tool_calls:
                raise ToolBudgetExhausted(
                    f"execution exceeded its {self.limits.max_tool_calls} "
                    "tool-call budget"
                )
            self.usage.calls += 1
        self.usage.denied += 1
        return _error(f"a pre_tool hook ({hook}) blocked this call: {reason}")

    def _after_edit_hooks(
        self, name: str, arguments: Mapping[str, object], outcome: ToolOutcome
    ) -> ToolOutcome:
        assert self.hooks is not None
        path = normalize_changed_path(_string(arguments, EDITED_PATH[name]))
        notes = self.hooks.after_edit(
            [path], current=self._pending_content, stage=self._stage_hook_edit
        )
        if not notes:
            return outcome
        return ToolOutcome("\n".join([outcome.content, *notes]), outcome.is_error)

    def _pending_content(self, relative: str) -> bytes | None:
        with self.publication_lock:
            if relative in self._contents:
                return self._contents[relative]
            observed = self._observations.get(relative)
            return observed.content if observed is not None else None

    def _stage_hook_edit(self, relative: str, content: bytes) -> str | None:
        """Stage a hook's rewrite of a file the agent just edited."""

        with self.publication_lock:
            if relative not in self._observations:
                return "the file was not part of this task's edits"
            is_binary = _binary_content(content)
            if not is_binary:
                try:
                    content.decode("utf-8")
                except UnicodeDecodeError:
                    is_binary = True
            try:
                staged = self._stage(relative, content, mode=self._modes.get(relative))
            except (LlmCoordError, WorkspaceBrokerError, IdentityError) as exc:
                return exc.message if isinstance(exc, LlmCoordError) else str(exc)
            if not staged.is_error:
                if is_binary:
                    self._binary.add(relative)
                else:
                    self._binary.discard(relative)
            return staged.content if staged.is_error else None

    def _rollback_failed_write(self, snapshot: Mapping[str, object]) -> None:
        self.restore_usage(
            {
                **snapshot,
                "calls": self.usage.calls,
                "denied": self.usage.denied,
            }
        )

    def _invoke_unhooked(
        self, name: str, arguments: Mapping[str, object]
    ) -> ToolOutcome:
        # An operator, an MCP server, or a web server can take minutes to
        # answer. These tools have no shared checkout effect and must not hold
        # every other session's read barrier.
        if name in {
            "ask_user",
            "run_check",
            "run_command",
            "start_process",
            "process_output",
            "stop_process",
            "finish_task",
            "update_plan",
            "explore",
            "web_fetch",
            "search_project",
        } or name.startswith(MCP_PREFIX):
            return ToolBroker.invoke(self, name, arguments)
        before = self.usage.calls
        with nullcontext() if name == "search_text" else self.publication_lock:
            snapshot = (
                self.usage_snapshot()
                if name in self.tool_names()
                and name
                in {
                    "write_file",
                    "write_binary",
                    "write_symlink",
                    "apply_patch",
                    "delete_file",
                    "rename_file",
                    "create_directory",
                }
                else None
            )
            try:
                if self.guard is not None and name != "search_text":
                    self.guard()
                result = ToolBroker.invoke(self, name, arguments)
                if result.is_error and snapshot is not None:
                    self._rollback_failed_write(snapshot)
                return result
            except (WorkspaceBrokerError, IdentityError) as exc:
                if snapshot is not None:
                    self._rollback_failed_write(snapshot)
                if self.usage.calls == before:
                    self.record_interrupted_call()
                return _error(f"the shared workspace refused that operation: {exc}")
            except LlmCoordError as exc:
                if snapshot is not None:
                    self._rollback_failed_write(snapshot)
                if self.usage.calls == before:
                    self.record_interrupted_call()
                return _error(f"the repository refused that operation: {exc.message}")

    def _retrieval_pending_paths(self) -> frozenset[str]:
        # Discovery labels the logical source view without observing file bases
        # or passing unpublished bytes into the optional index.
        with self.publication_lock:
            return frozenset(self._contents)

    def read_only_view(self, limits: ExecutionLimits) -> SharedToolBroker:
        """A helper's view: the same shared source and pending edits, read-only.

        Pending edits are copied, so the helper sees this task's overlay as it
        was when the helper started. Observations stay separate: the helper's
        reads never authorize this broker's writes.
        """

        view = SharedToolBroker(
            worktree=self.worktree,
            scopes=self.scopes,
            case_insensitive_filesystem=self.case_insensitive_filesystem,
            base_oid=self.base_oid,
            limits=limits,
            cancelled=self.cancelled,
            agent_mode="plan",
            publication_lock=self.publication_lock,
            guard=self.guard,
            on_read=self.on_read,
        )
        self._configure_read_only_view(view)
        with self.publication_lock:
            view._binary = set(self._binary)
            view._contents = dict(self._contents)
            view._modes = dict(self._modes)
            view._permissions = dict(self._permissions)
            view._observations = {
                relative: observation
                for relative, observation in self._observations.items()
                if relative in self._contents
            }
        return view

    def candidates(self) -> tuple[BatchFile, ...]:
        """Return immutable pending files; only the runner may publish them."""

        with self.publication_lock:
            for relative, content in self._contents.items():
                ensure_safe_source(self.worktree, content or b"")
                ensure_safe_source(
                    self.worktree, self._observations[relative].content or b""
                )
            return tuple(
                BatchFile(
                    relative_path=relative,
                    base=self._observations[relative].base,
                    content=content,
                    mode=self._modes.get(
                        relative, self._observations[relative].base.mode or REGULAR_MODE
                    ),
                    original=self._observations[relative].content,
                    permissions=self._permissions.get(relative),
                    binary=relative in self._binary,
                )
                for relative, content in sorted(self._contents.items())
            )

    def materialize_private_candidates(self, git_dir: Path) -> tuple[str, ...]:
        """Install this overlay only in an admitted private linked worktree.

        The runner holds its runtime activity and physical ownership pins.
        Snapshot/adoption use the publication barrier; all filesystem work is
        outside it. The accepted primary source and publication ledger stay
        unchanged. An interrupted call can recognize already installed results.
        """
        with self.publication_lock:
            files = self.candidates()
        if not files:
            return ()
        self._private_materialization_binding(git_dir)
        desired = {item.relative_path: result_identity(item) for item in files}

        def observe(item: BatchFile) -> tuple[FileIdentity, bytes | None]:
            target = self._target(item.relative_path, allow_symlink=True)
            current, content = read_candidate_path(target)
            if (
                not _materialized_result_matches(current, desired[item.relative_path])
                and current != item.base
            ):
                raise WorkspaceBrokerError(
                    f"private source {item.relative_path} changed; "
                    "read the current file before retrying start_process"
                )
            return current, content

        # Reject a known third state before installing any part of the overlay.
        for item in files:
            self.check_cancelled()
            ensure_safe_source(self.worktree, item.content or b"")
            if item.mode == SYMLINK_MODE and item.content is not None:
                self._validate_link(item.relative_path, item.content)
            observe(item)

        ordered = sorted(
            files,
            key=lambda item: (
                0
                if item.mode == DIRECTORY_MODE and item.content is not None
                else 2
                if item.base.kind is ObjectKind.DIRECTORY_MARKER
                else 1,
                -len(Path(item.relative_path).parts)
                if item.content is None
                else len(Path(item.relative_path).parts),
                item.relative_path,
            ),
        )
        installed: list[str] = []
        for item in ordered:
            self.check_cancelled()
            current, _ = observe(item)
            result = desired[item.relative_path]
            if not _materialized_result_matches(current, result):
                if result.kind is ObjectKind.DIRECTORY_MARKER:
                    self._materialize_private_directory(item, remove=False)
                elif item.content is None:
                    if item.base.kind is ObjectKind.DIRECTORY_MARKER:
                        self._materialize_private_directory(item, remove=True)
                    else:
                        atomic_delete_file(self.worktree, item.relative_path, item.base)
                elif item.mode == SYMLINK_MODE:
                    atomic_replace_symlink(
                        checkout_root=self.worktree,
                        git_common_dir=git_dir,
                        relative_path=item.relative_path,
                        content=item.content,
                        publication_id=new_id("private_process"),
                        expected_base=item.base,
                    )
                else:
                    atomic_replace_regular_file(
                        checkout_root=self.worktree,
                        git_common_dir=git_dir,
                        relative_path=item.relative_path,
                        content=item.content,
                        mode=item.mode,
                        publication_id=new_id("private_process"),
                        permissions=result.permissions,
                        expected_base=item.base,
                    )
            actual, content = observe(item)
            if not _materialized_result_matches(actual, result):
                raise WorkspaceBrokerError(
                    f"private source {item.relative_path} changed during installation; "
                    "read the current file before retrying start_process"
                )
            with self.publication_lock:
                pending = next(
                    (
                        candidate
                        for candidate in self.candidates()
                        if candidate.relative_path == item.relative_path
                    ),
                    None,
                )
                if (
                    pending is None
                    or pending != item
                    or pending.base.permissions != item.base.permissions
                ):
                    raise WorkspaceBrokerError(
                        "pending edits changed while preparing start_process; "
                        "read the current pending diff and retry"
                    )
                self._observations[item.relative_path] = _Observation(actual, content)
                self._contents.pop(item.relative_path)
                self._modes.pop(item.relative_path, None)
                self._permissions.pop(item.relative_path, None)
            installed.append(item.relative_path)
        with self.publication_lock:
            if self._contents:
                raise WorkspaceBrokerError(
                    "pending edits changed while preparing start_process; "
                    "read the current pending diff and retry"
                )
        return tuple(installed)

    def _private_materialization_binding(self, git_dir: Path) -> None:
        if self.worktree.resolve(strict=True) != self.worktree:
            raise WorkspaceBrokerError("private worktree identity changed")
        marker = self.worktree / ".git"
        identity, body = read_identified_path(marker, max_bytes=4096)
        if (
            identity.kind is not ObjectKind.REGULAR
            or body is None
            or not body.startswith(b"gitdir: ")
        ):
            raise WorkspaceBrokerError(
                "pending process edits require a private linked worktree"
            )
        admin = Path(os.fsdecode(body[8:].rstrip(b"\r\n")))
        if not admin.is_absolute():
            admin = self.worktree / admin
        if admin.resolve(strict=True) != git_dir.resolve(
            strict=True
        ) or git_dir.resolve().is_relative_to(self.worktree):
            raise WorkspaceBrokerError("private Git administration binding changed")
        back_identity, back = read_identified_path(git_dir / "gitdir", max_bytes=4096)
        if (
            back_identity.kind is not ObjectKind.REGULAR
            or back is None
            or Path(os.fsdecode(back.rstrip(b"\r\n"))).resolve(strict=True) != marker
        ):
            raise WorkspaceBrokerError("private Git administration binding changed")

    def _materialize_private_directory(self, item: BatchFile, *, remove: bool) -> None:
        target = workspace_target(self.worktree, item.relative_path)
        parent = _open_publication_parent(self.worktree, item.relative_path)
        try:
            if read_candidate_path(target)[0] != item.base:
                raise WorkspaceBrokerError(
                    "private directory changed before installation"
                )
            opened = os.fstat(parent)
            live = target.parent.stat()
            if (opened.st_dev, opened.st_ino) != (live.st_dev, live.st_ino):
                raise WorkspaceBrokerError("private directory parent changed")
            if remove:
                os.rmdir(target.name, dir_fd=parent)
            else:
                os.mkdir(target.name, mode=0o700, dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    def reconcile(self, *, only_if_clean: bool = False) -> Reconciliation:
        """Move pending edits onto files that changed since they were read.

        Another session's publication, or an edit outside Loupe, leaves an
        edit's recorded base behind the checkout, and publication would refuse
        it. Each such edit is merged onto the file's current bytes, as a rebase
        would, and those bytes become its base. Overlapping changes leave
        conflict markers for the model to resolve. A merged file must be read
        again before write_file may replace it, so the model cannot overwrite
        changes it has not seen. With ``only_if_clean``, nothing changes unless
        every edit goes onto the current files as it is.
        """

        merged: list[str] = []
        conflicted: list[str] = []
        adopted: list[str] = []
        dropped: list[str] = []
        unmerged: list[str] = []
        with self.publication_lock:
            observations = dict(self._observations)
            contents = dict(self._contents)
            modes = dict(self._modes)
            for relative, ours in sorted(self._contents.items()):
                observed = self._observations[relative]
                result = None
                try:
                    target = self._target(relative, allow_symlink=True)
                    if modes.get(relative) == DIRECTORY_MODE:
                        if target.is_dir():
                            contents.pop(relative)
                            modes.pop(relative, None)
                            adopted.append(relative)
                        continue
                    current, theirs = self._observe(relative, screen=False, typed=True)
                    ensure_safe_source(self.worktree, theirs or b"")
                    if current == observed.base:
                        continue
                    desired = result_identity(
                        BatchFile(
                            relative_path=relative,
                            base=observed.base,
                            content=ours,
                            mode=modes.get(
                                relative, observed.base.mode or REGULAR_MODE
                            ),
                            permissions=self._permissions.get(relative),
                        )
                    )
                    if _materialized_result_matches(current, desired):
                        # A private process preparation may have installed this
                        # exact result before a crash/checkpoint adoption. Typed
                        # results can be adopted, but never three-way merged.
                        observations[relative] = _Observation(current, theirs)
                        contents.pop(relative)
                        modes.pop(relative, None)
                        adopted.append(relative)
                        continue
                    if (
                        relative in self._binary
                        or modes.get(relative) == SYMLINK_MODE
                        or observed.base.kind is ObjectKind.SYMLINK
                        or current.kind is ObjectKind.SYMLINK
                    ):
                        unmerged.append(relative)
                        continue
                    ensure_safe_source(self.worktree, theirs or b"")
                    if ours is not None and theirs is not None:
                        result = merge_text(observed.content or b"", ours, theirs)
                except (WorkspaceBrokerError, IdentityError, LlmCoordError):
                    unmerged.append(relative)
                    continue
                except UnicodeDecodeError:
                    unmerged.append(relative)
                    continue
                observations[relative] = _Observation(current, theirs)
                if ours == theirs or ours is None or theirs is None:
                    contents.pop(relative)
                    modes.pop(relative, None)
                    (adopted if ours == theirs else dropped).append(relative)
                    continue
                assert result is not None
                if result.content == theirs:
                    contents.pop(relative)
                    modes.pop(relative, None)
                    adopted.append(relative)
                    continue
                contents[relative] = result.content
                if modes.get(relative) == observed.base.mode and current.mode:
                    modes[relative] = current.mode
                (conflicted if result.conflicts else merged).append(relative)
            report = Reconciliation(
                tuple(merged),
                tuple(conflicted),
                tuple(adopted),
                tuple(dropped),
                tuple(unmerged),
            )
            if only_if_clean and not report.clean:
                return report
            try:
                _check_retained_bounds(observations, contents)
            except WorkspaceBrokerError:
                stale = [*merged, *conflicted, *adopted, *dropped, *unmerged]
                return Reconciliation(unmerged=tuple(sorted(stale)))
            self._observations = observations
            self._contents = contents
            self._modes = modes
            for relative in [*adopted, *dropped]:
                self._permissions.pop(relative, None)
            for relative in [*conflicted, *merged]:
                if len(self._partial_reads) >= self.limits.max_read_files:
                    break
                self._partial_reads.add(relative)
        return report

    def unresolved(self) -> list[str]:
        """Pending files that still hold conflict markers from a merge."""

        with self.publication_lock:
            return sorted(
                relative
                for relative, content in self._contents.items()
                if relative not in self._binary
                and self._modes.get(relative) != SYMLINK_MODE
                and has_conflict_markers(content)
            )

    def stale_paths(self) -> list[str]:
        """Pending files whose checkout bytes are no longer their recorded base."""

        with self.publication_lock:
            return [
                candidate.relative_path
                for candidate in self.candidates()
                if not self._at_base(candidate)
            ]

    def _at_base(self, candidate: BatchFile) -> bool:
        try:
            target = self._target(candidate.relative_path, allow_symlink=True)
            return read_identified_path(target)[0] == candidate.base
        except (WorkspaceBrokerError, IdentityError, LlmCoordError):
            # A path tools may no longer read cannot be at its base.
            return False

    def catch_up(self) -> Reconciliation:
        """Reconcile, recording what changed for the conversation view."""

        report = self.reconcile()
        if report:
            self.emit("edits.reconciled", report.payload())
        return report

    def catching_up[**P](
        self, run: Callable[P, ToolOutcome]
    ) -> Callable[P, ToolOutcome]:
        """Wrap a check or command so it sees edits moved onto current files."""

        def wrapped(*args: P.args, **kwargs: P.kwargs) -> ToolOutcome:
            note = self.catch_up().note()
            if note and self.helper_call_active():
                self.notify_parent(note)
            unresolved = self.unresolved()
            if unresolved:
                return _error(_joined(note, _resolve_first(unresolved)))
            outcome = run(*args, **kwargs)
            if not note:
                return outcome
            return ToolOutcome(_joined(note, outcome.content), outcome.is_error)

        return wrapped

    def finish_gate_with(
        self,
        gate: Callable[[], ToolOutcome | None] | None,
        current: Callable[[], bool],
    ) -> ToolOutcome | None:
        """Catch up with the checkout, then require checks, before finishing.

        Checks rerun on the merged edits. When another session publishes while
        they run, the edits are merged again and the checks rerun, up to
        CATCH_UP_ROUNDS times, so a failure the combination causes comes back
        to the agent. Conflicts and failed checks refuse to finish; a checkout
        that keeps changing does not, since publication catches up again
        without the agent.
        """

        notes: list[str] = []
        for _ in range(CATCH_UP_ROUNDS):
            report = self.catch_up()
            if note := report.note():
                notes.append(note)
            unresolved = self.unresolved()
            if unresolved:
                return _error(_joined(*notes, _resolve_first(unresolved)))
            if report.dropped:
                # Publishing the rest unseen would split the agent's change.
                return _error(
                    _joined(
                        *notes,
                        "Redo the edits that were set aside if they are still "
                        "needed, then finish again.",
                    )
                )
            if not self.candidates():
                return None
            refused = gate() if gate is not None else None
            # Catching up again cannot fix a change that cannot be merged;
            # publication refuses it instead.
            if set(self.stale_paths()) - set(report.unmerged):
                continue
            if refused is not None:
                return ToolOutcome(_joined(*notes, refused.content), True)
            if current():
                return None
        return None

    def usage_snapshot(self) -> dict[str, object]:
        with self.publication_lock:
            for relative, observation in self._observations.items():
                ensure_safe_source(self.worktree, observation.content or b"")
                ensure_safe_source(self.worktree, self._contents.get(relative) or b"")
            saved = ToolBroker.usage_snapshot(self)
            saved["shared_workspace_state"] = {
                "version": 3,
                "files": [
                    {
                        "path": relative,
                        "base": {
                            "kind": str(observation.base.kind),
                            "mode": observation.base.mode,
                            "digest": observation.base.digest,
                            "size": observation.base.size,
                            "permissions": observation.base.permissions,
                        },
                        "read_content": _encode(observation.content),
                        "content": _encode(self._contents.get(relative)),
                        "pending": relative in self._contents,
                        "mode": self._modes.get(relative),
                        "permissions": self._permissions.get(relative),
                        **({"binary": True} if relative in self._binary else {}),
                    }
                    for relative, observation in sorted(self._observations.items())
                ],
            }
            return saved

    def restore_usage(self, saved: Mapping[str, object]) -> None:
        with self.publication_lock:
            state = saved.get("shared_workspace_state")
            if state is None:
                if saved.get("files_read", 0) or saved.get("writes", 0):
                    raise ValueError("saved shared workspace observations are missing")
                ToolBroker.restore_usage(self, saved)
                self._observations = {}
                self._contents = {}
                self._modes = {}
                self._permissions = {}
                self._binary = set()
                return
            if (
                not isinstance(state, dict)
                or set(state) != {"version", "files"}
                or type(state["version"]) is not int
                or state["version"] not in {1, 2, 3}
                or not isinstance(state["files"], list)
            ):
                raise ValueError("saved shared workspace state is invalid")
            files = state["files"]
            if len(files) > min(_MAX_OBSERVATIONS, self.limits.max_read_files):
                raise ValueError("saved shared workspace has too many observations")
            observations: dict[str, _Observation] = {}
            contents: dict[str, bytes | None] = {}
            modes: dict[str, str] = {}
            permissions: dict[str, int] = {}
            binary: set[str] = set()
            for item in files:
                if not isinstance(item, dict) or set(item) - {"binary"} != (
                    {
                        "path",
                        "base",
                        "read_content",
                        "content",
                    }
                    | ({"pending", "mode"} if state["version"] >= 2 else set())
                    | ({"permissions"} if state["version"] >= 3 else set())
                ):
                    raise ValueError("saved shared workspace file is invalid")
                relative = item["path"]
                if (
                    not isinstance(relative, str)
                    or normalize_changed_path(relative) != relative
                    or relative in observations
                ):
                    raise ValueError("saved shared workspace path is invalid")
                self._target(relative, allow_symlink=True)
                if type(item.get("binary", False)) is not bool:
                    raise ValueError("saved binary flag is invalid")
                if item.get("binary", False):
                    binary.add(relative)
                original = _decode(item["read_content"])
                ensure_safe_source(self.worktree, original or b"")
                base = _restore_identity(item["base"], original)
                observations[relative] = _Observation(base, original)
                access = item.get("permissions")
                if access is not None:
                    if type(access) is not int or not 0 <= access <= 0o777:
                        raise ValueError("saved filesystem permissions are invalid")
                    permissions[relative] = access
                content = _decode(item["content"])
                ensure_safe_source(self.worktree, content or b"")
                pending = item.get("pending", content is not None)
                if not isinstance(pending, bool):
                    raise ValueError("invalid pending flag")
                if pending:
                    if self.agent_mode == "plan":
                        raise ValueError(
                            "plan mode cannot restore a checkpoint containing edits"
                        )
                    mode = item.get("mode") or (base.mode or REGULAR_MODE)
                    if content is None:
                        mode = ""
                    if mode not in {
                        "",
                        DIRECTORY_MODE,
                        REGULAR_MODE,
                        EXECUTABLE_MODE,
                        SYMLINK_MODE,
                    }:
                        raise ValueError("invalid candidate mode")
                    if mode == SYMLINK_MODE:
                        self._validate_link(relative, content or b"")
                    modes[relative] = mode
                    outside = uncovered_paths(
                        self.scopes,
                        (relative,),
                        case_insensitive_filesystem=self.case_insensitive_filesystem,
                    )
                    if outside:
                        raise ValueError("saved shared candidate is outside the claim")
                    if len(content or b"") > self.limits.max_write_bytes:
                        raise ValueError(
                            "saved shared candidate exceeds the write limit"
                        )
                    contents[relative] = content
            _check_retained_bounds(observations, contents)
            ToolBroker.restore_usage(self, saved)
            self._observations = observations
            self._contents = contents
            self._modes = modes
            self._permissions = permissions
            self._binary = binary

    def _list_files(self, arguments: Mapping[str, object]) -> ToolOutcome:
        directory = self._directory(_string(arguments, "path", default="."))
        children, capped = self._visible_children(directory)
        entries = {
            child.relative_to(self.worktree).as_posix()
            + ("/" if child.is_dir() else "")
            for child in children
        }
        entries.update(
            relative
            for relative in self._contents
            if (self.worktree / relative).parent == directory
            and self._contents[relative] is not None
        )
        entries = {
            entry
            for entry in entries
            if self._contents.get(entry.rstrip("/"), b"") is not None
        }
        entries = {
            entry.rstrip("/")
            + (
                "/"
                if self._modes.get(entry.rstrip("/")) == DIRECTORY_MODE
                else ("/" if entry.endswith("/") else "")
            )
            for entry in entries
        }
        return _listing_response(
            sorted(entries),
            arguments,
            self.limits,
            stop_reason="scanned_file_limit; narrow path" if capped else None,
        )

    def _read_file(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        _read_range(arguments)
        partial_request = any(
            key in arguments for key in ("start_line", "end_line", "start_column")
        )
        refresh = arguments.get("refresh", False)
        if not isinstance(refresh, bool):
            return _error("refresh must be a boolean")
        pinned = (partial_request or relative in self._partial_reads) and not refresh
        prepared = (
            self._batch is not None
            and self._batch.kept(("observe", relative)) is not None
        )
        # A private/pinned view is not a new observation of the checkout. A
        # prefetched disk read was registered when captured under its barrier.
        fresh_source = (
            relative not in self._contents
            and (not pinned or relative not in self._observations)
            and not prepared
        )
        content = self._read(
            relative, pin_observation=pinned, charge=not partial_request
        )
        if content is None:
            if fresh_source and self.on_read is not None:
                self.on_read(relative, self._observations[relative].base)
            # An explicit refresh with no private candidate adopts the current
            # ABSENT identity just as a successful full-file refresh adopts new
            # content. The model has now seen the whole current state, so a
            # later write may safely create the path against that exact base.
            if refresh and relative not in self._contents:
                self._partial_reads.discard(relative)
            return _error(
                f"{_display_path(relative)} is absent. "
                "Use list_files to check the exact path."
            )
        result = _read_response(content.decode("utf-8"), arguments, self.limits)
        if partial_request:
            returned_bytes = result.metadata.get("bytes_returned", 0)
            assert isinstance(returned_bytes, int)
            if self.usage.bytes_read + returned_bytes > self.limits.max_read_bytes:
                self._partial_reads.add(relative)
                return _error(
                    "this execution reached its total read-size limit; "
                    "request fewer lines"
                )
            self.usage.bytes_read += returned_bytes
        if not result.is_error and result.metadata.get("complete_file", False):
            self._partial_reads.discard(relative)
        else:
            self._partial_reads.add(relative)
        if fresh_source and not result.is_error and self.on_read is not None:
            self.on_read(relative, self._observations[relative].base)
        return result

    def _search_text(self, arguments: Mapping[str, object]) -> ToolOutcome:
        budget = SearchBudget(self.check_cancelled)
        try:
            # Copy a bounded, coherent source view under the barrier. Regex
            # matching must never block another session's reads/publication.
            with budget.lock(self.publication_lock):
                snapshot = self._batch_snapshot(arguments, budget)
            return _search_response(snapshot, arguments, self.limits, budget)
        except SearchError as exc:
            return _error(str(exc))

    def _batch_snapshot(
        self, arguments: Mapping[str, object], budget: SearchBudget
    ) -> SearchSnapshot:
        if self.guard is not None:
            self.guard()
        return self._search_snapshot(arguments, budget)

    def _read_barrier(self) -> AbstractContextManager[object]:
        return self.publication_lock

    @contextmanager
    def _read_scope(self) -> Iterator[None]:
        # Under the barrier the checkout and pending edits stay as they are, so
        # the batch's searches share their listings and file scans, and its
        # file reads use the contents read with everything else.
        self._batch = _ReadBatch()
        try:
            yield
        finally:
            self._batch = None

    def _read_paths(
        self, calls: Sequence[tuple[str, Mapping[str, object]]]
    ) -> list[str]:
        paths = ToolBroker._read_paths(self, calls)
        batch = self._batch
        if batch is None:
            return paths
        fresh: set[str] = set()
        for name, arguments in calls:
            if name != "read_file":
                continue
            try:
                relative = normalize_changed_path(_string(arguments, "path"))
                _read_range(arguments)
            except (ValueError, LlmCoordError):
                continue
            refresh = arguments.get("refresh", False)
            partial = any(
                key in arguments for key in ("start_line", "end_line", "start_column")
            )
            pinned = (partial or relative in self._partial_reads) and not refresh
            if not pinned or relative not in self._observations:
                fresh.add(relative)
        for relative in paths:
            batch.keep(("fresh_source", relative), relative in fresh)
        return paths

    def _prefetch(self, paths: list[str]) -> dict[str, bool]:
        answers = ToolBroker._prefetch(self, paths)
        batch = self._batch
        assert batch is not None
        for relative in paths:
            # An excluded file is refused before it is read; never read it.
            if (
                answers.get(relative, True)
                or relative in self._contents
                or batch.kept(("fresh_source", relative)) is False
            ):
                # Pinned-only requests must not capture a newer checkout state
                # they will never return. Keep their batched exclusion answers.
                continue
            try:
                identity, content = self._observe(relative, check_ignored=False)
                found: object = (identity, content)
                # Register the actual source capture, never its delayed replay.
                # Screening happened in _observe; binary content stays opaque.
                if self.on_read is not None:
                    try:
                        if content is not None:
                            content.decode("utf-8")
                    except UnicodeDecodeError:
                        pass
                    else:
                        self.on_read(relative, identity)
            except Exception as exc:
                found = exc
            batch.keep(("observe", relative), found)
        return answers

    def _search_snapshot(
        self, arguments: Mapping[str, object], budget: SearchBudget
    ) -> SearchSnapshot:
        _page_options(arguments, self.limits)
        raw = _string(arguments, "path", default=".")
        relative = (
            None
            if raw.strip() in {"", ".", "./", "*"}
            else normalize_scope(raw).rstrip("/")
        )
        single_file = (
            relative
            if relative is not None
            and (
                self._target(relative, remaining=budget.remaining).is_file()
                or (
                    relative in self._contents
                    and self._modes.get(relative) != DIRECTORY_MODE
                )
            )
            else None
        )
        top = (
            None
            if single_file is not None
            else self._directory(raw, remaining=budget.remaining)
        )
        tree = self._source_tree(top, budget.remaining) if top is not None else {}
        directories = [] if top is None else [top]
        files: list[tuple[str, str]] = []
        scanned = 0
        scanned_bytes = 0
        withheld = 0
        fingerprint = hashlib.sha256(
            (_string(arguments, "pattern") + "\0" + raw).encode("utf-8")
        )

        def finish(*, stop_reason: str | None = None) -> SearchSnapshot:
            return SearchSnapshot(files, fingerprint.hexdigest(), stop_reason, withheld)

        while directories or single_file is not None:
            budget.remaining()
            directory = directories.pop() if single_file is None else None
            children: list[Path] = []
            capped = False
            if directory is not None:
                if directory not in tree:
                    # Listing stopped at the scan limit before this directory;
                    # list its part of the tree now that the scan needs it.
                    tree.update(self._source_tree(directory, budget.remaining))
                children, capped = tree[directory]
            directories.extend(
                reversed(
                    [
                        path
                        for path in children
                        if path.is_dir()
                        or self._modes.get(path.relative_to(self.worktree).as_posix())
                        == DIRECTORY_MODE
                    ]
                )
            )
            relative_paths = {
                path.relative_to(self.worktree).as_posix()
                for path in children
                if not path.is_dir()
                and self._modes.get(path.relative_to(self.worktree).as_posix())
                != DIRECTORY_MODE
            }
            relative_paths.update(
                relative
                for relative in self._contents
                if (self.worktree / relative).parent == directory
            )
            if single_file is not None:
                relative_paths.add(single_file)
                single_file = None
            for relative in sorted(relative_paths):
                budget.remaining()
                if relative in self._contents and (
                    self._contents[relative] is None
                    or self._modes.get(relative) in {DIRECTORY_MODE, SYMLINK_MODE}
                    or relative in self._binary
                ):
                    continue
                if scanned >= self.limits.max_scanned_files:
                    return finish(stop_reason="scanned_file_limit; narrow path")
                scanned += 1
                try:
                    content = self._contents.get(relative)
                    secret: bool | None = None
                    text: str | None = None
                    if content is None:
                        # The tree was already filtered in batched Git calls;
                        # do not spawn Git again for every file.
                        content, secret, text = self._search_file(relative)
                    if content is None:
                        continue
                    scanned_bytes += len(content)
                    if scanned_bytes > self.limits.max_read_bytes:
                        return finish(stop_reason="read_size_limit; narrow path")
                    if (
                        contains_unsafe_source(self.worktree, content)
                        if secret is None
                        else secret
                    ):
                        withheld += 1
                        continue
                    current = content.decode("utf-8") if text is None else text
                    fingerprint.update(
                        json.dumps(
                            [relative, hashlib.sha256(content).hexdigest()]
                        ).encode("utf-8")
                    )
                except (WorkspaceBrokerError, IdentityError, UnicodeDecodeError):
                    continue
                files.append((relative, current))
            if capped:
                return finish(stop_reason="scanned_file_limit; narrow path")
        return finish()

    def _batch_observation(self, relative: str) -> tuple[FileIdentity, bytes | None]:
        batch = self._batch
        found = batch.kept(("observe", relative)) if batch is not None else None
        if found is None:
            return self._observe(relative, check_ignored=False)
        if isinstance(found, Exception):
            raise found
        assert isinstance(found, tuple)
        return found

    def _search_file(self, relative: str) -> tuple[bytes | None, bool, str | None]:
        """A file for search: its bytes, whether it holds secrets, and its text.

        The text is None when the file is not UTF-8 or holds secrets. A batch
        of reads works this out once per file for all of its searches.
        """

        def read() -> tuple[bytes | None, bool, str | None]:
            identity, content = self._observe(
                relative, check_ignored=False, screen=False
            )
            if content is None:
                return None, False, None
            if contains_unsafe_source(self.worktree, content):
                return content, True, None
            try:
                text = content.decode("utf-8")
                if self.on_read is not None:
                    self.on_read(relative, identity)
                return content, False, text
            except UnicodeDecodeError:
                return content, False, None

        batch = self._batch
        return read() if batch is None else batch.once(("file", relative), read)

    def _source_tree(
        self, top: Path, remaining: Callable[[], float]
    ) -> dict[Path, tuple[list[Path], bool]]:
        batch = self._batch
        if batch is None:
            return self._list_tree(top, remaining)
        # The search adds to its copy of the tree as it scans.
        return dict(batch.once(("tree", top), lambda: self._list_tree(top, remaining)))

    def _list_tree(
        self, top: Path, remaining: Callable[[], float]
    ) -> dict[Path, tuple[list[Path], bool]]:
        """List visible entries under ``top``, a batch of directories at a time.

        Each batch's exclusion rules cost two Git processes rather than two
        per directory. Listing stops once it has found as many files as a
        search may scan; the search lists any directory it reaches beyond that.
        """

        tree: dict[Path, tuple[list[Path], bool]] = {}
        pending = deque([top])
        found = 0
        while pending and found < self.limits.max_scanned_files:
            listing: dict[Path, tuple[list[Path], bool]] = {}
            entries = 0
            while pending and entries < _SEARCH_BATCH_ENTRIES:
                remaining()
                directory = pending.popleft()
                listing[directory] = self._candidate_children(directory)
                entries += len(listing[directory][0])
            for directory, (children, capped) in self._unignored(
                listing, remaining=remaining
            ).items():
                tree[directory] = (children, capped)
                for child in children:
                    if (
                        child.is_dir()
                        or self._modes.get(child.relative_to(self.worktree).as_posix())
                        == DIRECTORY_MODE
                    ):
                        pending.append(child)
                    else:
                        found += 1
        return tree

    def _has_staged_directory_or_children(self, relative: str) -> bool:
        prefix = relative + "/"
        return self._modes.get(relative) == DIRECTORY_MODE or any(
            path.startswith(prefix) and content is not None
            for path, content in self._contents.items()
        )

    def _typed_read(
        self, relative: str, *, symlink: bool = False, pin_observation: bool = False
    ) -> bytes | None:
        self._target(relative, allow_symlink=symlink)
        if self.usage.files_read >= self.limits.max_read_files:
            raise WorkspaceBrokerError("this execution reached its file-read limit")
        if pin_observation and relative in self._observations:
            observation = self._observations[relative]
            identity, content = observation.base, observation.content
        else:
            identity, content = self._observe(relative, typed=True)
        if relative in self._contents:
            content = self._contents[relative]
            if self._modes.get(relative) == DIRECTORY_MODE:
                kind = ObjectKind.DIRECTORY_MARKER
            elif self._modes.get(relative) == SYMLINK_MODE:
                kind = ObjectKind.SYMLINK
            elif content is None:
                kind = ObjectKind.ABSENT
            else:
                kind = ObjectKind.REGULAR
        else:
            kind = identity.kind
        if kind not in {
            ObjectKind.ABSENT,
            ObjectKind.SYMLINK if symlink else ObjectKind.REGULAR,
        }:
            raise WorkspaceBrokerError("path has a different object type")
        ensure_safe_source(self.worktree, content or b"")
        if self.usage.bytes_read + len(content or b"") > self.limits.max_read_bytes:
            raise WorkspaceBrokerError(
                "this execution reached its total read-size limit"
            )
        self._remember(relative, identity, content)
        self.usage.files_read += 1
        self.usage.bytes_read += len(content or b"")
        if self.on_read is not None:
            self.on_read(relative, identity)
        return content

    def _read_binary(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        metadata_only = arguments.get("metadata_only", False)
        if not isinstance(metadata_only, bool):
            return _error("metadata_only must be a boolean")
        content = self._typed_read(relative)
        if content is None:
            return _error("file is absent")
        rendered = (
            json.dumps(
                {
                    "path": relative,
                    "bytes": len(content),
                    "base_identity": self._observations[relative].base.digest,
                    "encoding": "binary",
                    "replacement_base_captured": True,
                }
            )
            if metadata_only
            else base64.b64encode(content).decode("ascii")
        )
        result = _ok(rendered, self.limits)
        self._binary.add(relative)
        if len(rendered.encode("utf-8")) > self.limits.max_tool_output_bytes:
            self._partial_reads.add(relative)
        else:
            self._partial_reads.discard(relative)
        return result

    def _read_symlink(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        content = self._typed_read(relative, symlink=True)
        if content is None:
            return _error("symlink is absent")
        try:
            decoded = content.decode("utf-8")
        except UnicodeDecodeError:
            return _error("symlink target is not valid UTF-8")
        return _ok(decoded, self.limits)

    def _write_binary(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        encoded = _string(arguments, "content_base64")
        if len(encoded) > 4 * (
            (min(MAX_SHARED_TEXT_BYTES, self.limits.max_write_bytes) + 2) // 3
        ):
            return _error("binary content exceeds the per-file size limit")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            return _error("content_base64 must contain valid base64")
        denied = self._write_denial(relative)
        if denied:
            return denied
        if self._has_staged_directory_or_children(relative):
            return _error("that path is a staged directory")
        if relative in self._partial_reads:
            return _error(
                "read the complete binary with read_binary before replacing it"
            )
        self._target(relative)
        if relative not in self._observations:
            identity, original = self._observe(relative, typed=True)
            if not identity.absent:
                return _error(
                    "read the existing file with read_binary before replacing it"
                )
            self._remember(relative, identity, original)
        if self._observations[relative].base.kind not in {
            ObjectKind.ABSENT,
            ObjectKind.REGULAR,
        }:
            return _error("binary replacement requires a regular file")
        self._parents(relative)
        result = self._stage(relative, content)
        if not result.is_error:
            self._binary.add(relative)
        return result

    def _validate_link(self, relative: str, content: bytes) -> None:
        destination = validate_symlink_target(self.worktree, relative, content)
        denied = self._write_denial(destination)
        if denied is not None:
            raise WorkspaceBrokerError("symlink target must be within scope")
        self._target(destination)

    def _write_symlink(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        content = _string(arguments, "target").encode("utf-8")
        denied = self._write_denial(relative)
        if denied:
            return denied
        if self._has_staged_directory_or_children(relative):
            return _error("that path is a staged directory")
        self._target(relative, allow_symlink=True)
        self._validate_link(relative, content)
        if relative not in self._observations:
            identity, original = self._observe(relative, typed=True)
            if not identity.absent:
                return _error(
                    "read the existing link with read_symlink before retargeting it"
                )
            self._remember(relative, identity, original)
        if self._observations[relative].base.kind not in {
            ObjectKind.ABSENT,
            ObjectKind.SYMLINK,
        }:
            return _error("symlink replacement requires an absent path or symlink")
        if self._observations[relative].base.kind is ObjectKind.SYMLINK:
            self._validate_link(relative, self._observations[relative].content or b"")
        self._parents(relative)
        return self._stage(relative, content, mode=SYMLINK_MODE)

    def _write_file(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        if relative in self._partial_reads:
            return _error(
                "only part of this file was shown; use apply_patch to preserve "
                "unseen content, or read the complete file before replacing it"
            )
        denial = self._write_denial(relative)
        if denial is not None:
            return denial
        content = _string(arguments, "content").encode("utf-8")
        if self._has_staged_directory_or_children(relative):
            return _error("that path is a staged directory")
        if (
            relative in self._binary
            and relative not in self._contents
            and relative in self._observations
            and not self._observations[relative].base.absent
        ):
            return _error(f"read {relative} with read_file before replacing it")
        self._target(relative)
        if relative not in self._observations:
            identity, original = self._observe(relative)
            if not identity.absent:
                return _error(f"read {relative} with read_file before replacing it")
            self._remember(relative, identity, original)
        self._parents(relative)
        result = self._stage(relative, content)
        if not result.is_error:
            self._binary.discard(relative)
        return result

    def _apply_patch(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        old_text = _string(arguments, "old_text")
        new_text = _string(arguments, "new_text")
        if not old_text:
            return _error("old_text must not be empty; use write_file to create a file")
        denial = self._write_denial(relative)
        if denial is not None:
            return denial
        if relative in self._binary:
            return _error(f"{relative} is binary; use write_binary to replace it")
        self._target(relative)
        current = self._contents.get(relative)
        if current is None:
            current = self._read(
                relative,
                pin_observation=relative in self._partial_reads,
                charge=relative not in self._partial_reads,
            )
        if current is None:
            return _error(f"{relative} is absent; use write_file to create it")
        try:
            text = current.decode("utf-8")
        except UnicodeDecodeError:
            return _error(f"{relative} is not UTF-8 text")
        occurrences = text.count(old_text)
        if occurrences != 1:
            return _error(
                f"old_text appears {occurrences} times in {relative}; "
                "include enough surrounding context to make it unique"
            )
        content = text.replace(old_text, new_text, 1).encode("utf-8")
        return self._stage(relative, content, mode=self._modes.get(relative))

    def _read_diff(self, arguments: Mapping[str, object]) -> ToolOutcome:
        del arguments
        if not self._contents:
            return _ok("(no changes yet)", self.limits)
        diffs: list[str] = []
        for relative, content in sorted(self._contents.items()):
            self._target(relative, allow_symlink=True)
            observed = self._observations[relative]
            ensure_safe_source(self.worktree, observed.content or b"")
            ensure_safe_source(self.worktree, content or b"")
            if (
                relative in self._binary
                or _binary_content(observed.content)
                or _binary_content(content)
            ):
                diffs.append(
                    f"Binary change {relative}: {len(observed.content or b'')} -> "
                    f"{len(content or b'')} bytes\n"
                )
                continue
            if (
                observed.base.kind is ObjectKind.SYMLINK
                or self._modes.get(relative) == SYMLINK_MODE
            ):
                diffs.append(
                    f"Symlink {relative}: {observed.content!r} -> {content!r}\n"
                )
                continue
            diffs.extend(
                difflib.unified_diff(
                    (observed.content or b"").decode("utf-8").splitlines(keepends=True),
                    (content or b"").decode("utf-8").splitlines(keepends=True),
                    fromfile="/dev/null" if observed.base.absent else f"a/{relative}",
                    tofile="/dev/null" if content is None else f"b/{relative}",
                )
            )
        paths = "\n".join(f"  {relative}" for relative in sorted(self._contents))
        return _ok(
            f"Pending candidate paths:\n{paths}\n\n{''.join(diffs)}", self.limits
        )

    def _validate_changes(self, arguments: Mapping[str, object]) -> ToolOutcome:
        del arguments
        note = self.catch_up().note()
        if not self._contents:
            return _ok(
                _joined(note, "no changes yet; nothing to validate"), self.limits
            )
        conflicts: list[str] = []
        for candidate in self.candidates():
            denial = self._write_denial(candidate.relative_path)
            if denial is not None:
                return denial
            identity, _ = read_identified_path(
                self._target(candidate.relative_path, allow_symlink=True)
            )
            if identity != candidate.base:
                conflicts.append(candidate.relative_path)
        if conflicts:
            return _error(
                _joined(
                    note,
                    "shared paths changed since their base read; candidates are "
                    f"preserved but publication will conflict: {', '.join(conflicts)}",
                )
            )
        unresolved = self.unresolved()
        if unresolved:
            return _error(_joined(note, _resolve_first(unresolved)))
        listing = "\n".join(f"  {relative}" for relative in sorted(self._contents))
        return _ok(
            _joined(
                note,
                f"all {len(self._contents)} candidate path(s) are in scope and "
                f"match their observed bases:\n{listing}\nPublication rechecks "
                "these identities.",
            ),
            self.limits,
        )

    def _parents(self, relative: str) -> None:
        for parent in reversed(Path(relative).parents):
            if str(parent) == ".":
                continue
            path = parent.as_posix()
            target = self._target(path)
            if path in self._contents:
                if self._modes.get(path) != DIRECTORY_MODE:
                    raise WorkspaceBrokerError("candidate parent is not a directory")
            elif not target.exists():
                if excluded_paths(self.worktree, [path], directory_paths=(path,)):
                    raise WorkspaceBrokerError(
                        "ignored runtime files are not shared source"
                    )
                denied = self._write_denial(path)
                if denied:
                    raise WorkspaceBrokerError(denied.content)
                self._remember(path, ABSENT, None)
                self._stage(path, b"", mode=DIRECTORY_MODE)

    def _create_directory(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        denied = self._write_denial(relative)
        if denied:
            return denied
        if excluded_paths(self.worktree, [relative], directory_paths=(relative,)):
            return _error(
                "the shared workspace refused that operation: ignored runtime files "
                "are not shared source"
            )
        target = self._target(relative)
        if relative in self._contents and self._modes.get(relative) != DIRECTORY_MODE:
            return _error("directory destination already has a staged file")
        if target.exists():
            if target.is_dir():
                return _ok("directory already exists", self.limits)
            return _error("directory destination already exists")
        self._parents(relative)
        self._remember(relative, ABSENT, None)
        return self._stage(relative, b"", mode=DIRECTORY_MODE)

    def _delete_file(self, arguments: Mapping[str, object]) -> ToolOutcome:
        relative = normalize_changed_path(_string(arguments, "path"))
        denied = self._write_denial(relative)
        if denied:
            return denied
        if self._has_staged_directory_or_children(relative):
            return _error("that path is a staged directory")
        # Deletion is authorized against the version already read by this
        # task, including a partial or restored read. Observing the disk here
        # would silently authorize deletion of a concurrent replacement.
        observation = self._observations.get(relative)
        if observation is None:
            identity, _ = self._observe(relative, typed=True)
        else:
            identity = observation.base
        if (
            self._typed_read(
                relative,
                symlink=self._modes.get(relative) == SYMLINK_MODE
                or identity.kind is ObjectKind.SYMLINK,
                pin_observation=True,
            )
            is None
        ):
            return _error("file is absent")
        if self._observations[relative].base.kind is ObjectKind.SYMLINK:
            self._validate_link(relative, self._observations[relative].content or b"")
        if _binary_content(self._observations[relative].content):
            self._binary.add(relative)
        result = self._stage(relative, None)
        if not result.is_error:
            self._partial_reads.discard(relative)
        return result

    def _rename_file(self, arguments: Mapping[str, object]) -> ToolOutcome:
        source = normalize_changed_path(_string(arguments, "source"))
        destination = normalize_changed_path(_string(arguments, "destination"))
        if source.casefold() == destination.casefold():
            return _error("same-path and case-only renames are unavailable")
        for path in (source, destination):
            denied = self._write_denial(path)
            if denied:
                return denied
            if self._has_staged_directory_or_children(path):
                return _error("that path is a staged directory")
        # Roll back all private state if either side cannot be staged.
        saved = self.usage_snapshot()
        source_was_partial = source in self._partial_reads
        try:
            content = self._read(source, pin_observation=source_was_partial)
            if content is None:
                return _error("source file is absent")
            if (
                self._read(destination) is not None
                or self._target(destination).exists()
            ):
                return _error("rename destination must be absent")
            self._parents(destination)
            mode = self._modes.get(source, self._observations[source].base.mode)
            result = self._stage(destination, content, mode=mode)
            if result.is_error:
                raise WorkspaceBrokerError(result.content)
            access = self._permissions.get(
                source, self._observations[source].base.permissions
            )
            if access is not None:
                self._permissions[destination] = access
            self._stage(source, None)
            self._partial_reads.discard(source)
            if source_was_partial:
                self._partial_reads.add(destination)
            else:
                self._partial_reads.discard(destination)
            return _ok(f"staged rename {source} -> {destination}", self.limits)
        except Exception:
            self.restore_usage(saved)
            raise

    def _read(
        self, relative: str, *, pin_observation: bool = False, charge: bool = True
    ) -> bytes | None:
        if self.usage.files_read >= self.limits.max_read_files:
            raise WorkspaceBrokerError("this execution reached its file-read limit")
        self._target(relative)
        if self._modes.get(relative) == DIRECTORY_MODE:
            raise WorkspaceBrokerError("that path is a directory")
        content: bytes | None
        identity: FileIdentity | None = None
        if relative in self._contents:
            content = self._contents[relative]
        elif pin_observation and relative in self._observations:
            # A later range or patch must keep the base captured with the first
            # partial view, even when a peer published while the model thought.
            content = self._observations[relative].content
        else:
            # _target above already applied the exclusion rules. A batch of
            # reads read the file along with the rest of its reads.
            identity, content = self._batch_observation(relative)
            if content is not None:
                try:
                    content.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise WorkspaceBrokerError(f"{relative} is not UTF-8 text") from exc
        if self._modes.get(relative) == SYMLINK_MODE or (
            identity is not None and identity.kind is ObjectKind.SYMLINK
        ):
            raise WorkspaceBrokerError("use read_symlink for link targets")
        if _binary_content(content):
            raise WorkspaceBrokerError("use read_binary for binary content")
        ensure_safe_source(self.worktree, content or b"")
        size = len(content) if content is not None else 0
        if charge and self.usage.bytes_read + size > self.limits.max_read_bytes:
            raise WorkspaceBrokerError(
                "this execution reached its total read-size limit"
            )
        if identity is not None:
            self._remember(relative, identity, content)
        self.usage.files_read += 1
        if charge:
            self.usage.bytes_read += size
        return content

    def _remember(
        self, relative: str, identity: FileIdentity, content: bytes | None
    ) -> None:
        ensure_safe_source(self.worktree, content or b"")
        if relative in self._contents:
            return
        proposed = {**self._observations, relative: _Observation(identity, content)}
        if len(proposed) > min(_MAX_OBSERVATIONS, self.limits.max_read_files):
            raise WorkspaceBrokerError("this task reached its observation limit")
        _check_retained_bounds(proposed, self._contents)
        self._observations = proposed

    def _stage(
        self, relative: str, content: bytes | None, *, mode: str | None = None
    ) -> ToolOutcome:
        ensure_safe_source(self.worktree, content or b"")
        if len(content or b"") > min(
            MAX_SHARED_TEXT_BYTES, self.limits.max_write_bytes
        ):
            return _error("that content exceeds the shared per-file size limit")
        effective_mode = (
            ""
            if content is None
            else (
                mode
                or self._modes.get(relative)
                or self._observations[relative].base.mode
                or REGULAR_MODE
            )
        )
        proposed = dict(self._contents)
        if content == self._observations[relative].content and (
            effective_mode == (self._observations[relative].base.mode or REGULAR_MODE)
            if content is not None
            else self._observations[relative].base.absent
        ):
            proposed.pop(relative, None)
        else:
            proposed[relative] = content
        _check_retained_bounds(self._observations, proposed)
        self._contents = proposed
        self._modes[relative] = effective_mode
        self.usage.writes += 1
        if relative not in proposed:
            self._modes.pop(relative, None)
            self._permissions.pop(relative, None)
            if not _binary_content(self._observations[relative].content):
                self._binary.discard(relative)
            return _ok(
                f"{relative} matches its observed base; no pending change", self.limits
            )
        return _ok(
            f"staged {relative} ({len(content or b'')} bytes; unpublished)", self.limits
        )

    def _observe(
        self,
        relative: str,
        *,
        check_ignored: bool = True,
        screen: bool = True,
        typed: bool = False,
    ) -> tuple[FileIdentity, bytes | None]:
        """Read one path; ``screen=False`` leaves secret screening to the caller."""

        identity, content = read_candidate_path(
            self._target(relative, check_ignored=check_ignored, allow_symlink=typed),
            max_bytes=MAX_SHARED_TEXT_BYTES,
        )
        if identity.kind not in {
            ObjectKind.ABSENT,
            ObjectKind.REGULAR,
            *([ObjectKind.SYMLINK] if typed else []),
        }:
            raise WorkspaceBrokerError(f"{relative} is not a regular source file")
        if screen:
            ensure_safe_source(self.worktree, content or b"")
        return identity, content

    def _target(
        self,
        relative: str,
        *,
        check_ignored: bool = True,
        remaining: Callable[[], float] | None = None,
        allow_symlink: bool = False,
    ) -> Path:
        target = candidate_target(self.worktree, relative)
        current = self.worktree
        for component in Path(relative).parts[:-1]:
            current /= component
            if (current / ".git").exists():
                raise WorkspaceBrokerError("tools cannot enter a nested repository")
        if target.is_symlink() and not allow_symlink:
            raise WorkspaceBrokerError("tools cannot follow repository symlinks")
        if check_ignored and relative in self._ignored_paths(
            [relative], remaining=remaining
        ):
            raise WorkspaceBrokerError("ignored runtime files are not shared source")
        return target

    def _directory(
        self, raw: str, *, remaining: Callable[[], float] | None = None
    ) -> Path:
        if raw.strip() in {"", ".", "./", "*"}:
            return self.worktree
        relative = normalize_scope(raw).rstrip("/")
        target = self._target(relative, remaining=remaining)
        if (not target.is_dir() and self._modes.get(relative) != DIRECTORY_MODE) or (
            target / ".git"
        ).exists():
            raise WorkspaceBrokerError(
                f"{_display_path(relative)} is not a real source directory. "
                "Use list_files to check the exact path."
            )
        return target

    def _visible_children(
        self, directory: Path, *, remaining: Callable[[], float] | None = None
    ) -> tuple[list[Path], bool]:
        listing = {directory: self._candidate_children(directory)}
        return self._unignored(listing, remaining=remaining)[directory]

    def _candidate_children(self, directory: Path) -> tuple[list[Path], bool]:
        """List a directory's source entries before exclusion rules apply."""

        raw_children, capped = (
            _bounded_children(directory, self.limits.max_scanned_files)
            if directory.exists()
            else ([], False)
        )
        children = [
            child
            for child in raw_children
            if child.name.casefold() != ".git"
            and not child.is_symlink()
            and (child.is_file() or child.is_dir())
            and not (child.is_dir() and (child / ".git").exists())
        ]
        children.extend(
            self.worktree / path
            for path, mode in self._modes.items()
            if mode == DIRECTORY_MODE
            and (self.worktree / path).parent == directory
            and self.worktree / path not in children
        )
        return children, capped

    def _unignored(
        self,
        listing: Mapping[Path, tuple[list[Path], bool]],
        *,
        remaining: Callable[[], float] | None = None,
    ) -> dict[Path, tuple[list[Path], bool]]:
        """Drop excluded entries from several directories in one exclusion check."""

        ignored = self._ignored_paths(
            [
                child.relative_to(self.worktree).as_posix()
                for children, _ in listing.values()
                for child in children
            ],
            remaining=remaining,
        )
        return {
            directory: (
                sorted(
                    (
                        child
                        for child in children
                        if child.relative_to(self.worktree).as_posix() not in ignored
                    ),
                    key=lambda child: child.name,
                ),
                capped,
            )
            for directory, (children, capped) in listing.items()
        }

    def _ignored_paths(
        self, relative_paths: list[str], *, remaining: Callable[[], float] | None = None
    ) -> set[str]:
        return excluded_paths(self.worktree, relative_paths, remaining=remaining)


def _joined(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def _resolve_first(paths: Sequence[str]) -> str:
    return (
        "Resolve the conflict markers in "
        + ", ".join(paths)
        + " before running checks or finishing."
    )


def _check_retained_bounds(
    observations: Mapping[str, _Observation], contents: Mapping[str, bytes | None]
) -> None:
    if len(contents) > _MAX_CANDIDATES:
        raise WorkspaceBrokerError("this task exceeds the 50-candidate-file limit")
    retained = sum(len(item.content or b"") for item in observations.values())
    retained += sum(len(content or b"") for content in contents.values())
    if retained > _MAX_RETAINED_BYTES:
        raise WorkspaceBrokerError(
            "this task exceeds its 4-MiB private workspace limit"
        )


def _encode(content: bytes | None) -> str | None:
    return base64.b64encode(content).decode("ascii") if content is not None else None


def _decode(value: object) -> bytes | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 4 * (
        (MAX_SHARED_TEXT_BYTES + 2) // 3
    ):
        raise ValueError("saved shared workspace content is invalid or too large")
    try:
        content = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("saved shared workspace content is not valid base64") from exc
    if len(content) > MAX_SHARED_TEXT_BYTES:
        raise ValueError("saved shared workspace content exceeds its file limit")
    return content


def _restore_identity(value: object, content: bytes | None) -> FileIdentity:
    if not isinstance(value, dict) or set(value) not in (
        {"kind", "mode", "digest", "size"},
        {"kind", "mode", "digest", "size", "permissions"},
    ):
        raise ValueError("saved shared file identity is invalid")
    kind, mode, digest, size = (
        value["kind"],
        value["mode"],
        value["digest"],
        value["size"],
    )
    if type(size) is not int or size < 0:
        raise ValueError("saved shared file identity has an invalid size")
    permissions = value.get("permissions")
    if permissions is not None and (
        kind != str(ObjectKind.REGULAR)
        or type(permissions) is not int
        or not 0 <= permissions <= 0o777
    ):
        raise ValueError("saved filesystem permissions are invalid")
    if kind == str(ObjectKind.DIRECTORY_MARKER):
        from llm_cli.workspace.batches import directory_identity

        identity = directory_identity()
        if (
            content is not None
            or mode != identity.mode
            or digest != identity.digest
            or size != 0
        ):
            raise ValueError("invalid directory identity")
        return identity
    if kind == str(ObjectKind.ABSENT):
        if content is not None or mode != "" or digest != ABSENT.digest or size != 0:
            raise ValueError("saved absent file identity is inconsistent")
        return ABSENT
    if (
        kind not in (str(ObjectKind.REGULAR), str(ObjectKind.SYMLINK))
        or (
            kind == str(ObjectKind.REGULAR)
            and mode not in (REGULAR_MODE, EXECUTABLE_MODE)
        )
        or (kind == str(ObjectKind.SYMLINK) and mode != SYMLINK_MODE)
        or content is None
        or size != len(content)
        or digest != content_identity(ObjectKind(kind), mode, content)
    ):
        raise ValueError("saved shared file identity does not match its read content")
    return FileIdentity(ObjectKind(kind), mode, digest, size, permissions)


__all__ = ["SharedToolBroker"]


def _binary_content(content: bytes | None) -> bool:
    if content is None:
        return False
    if b"\x00" in content:
        return True
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False
