"""Model-chosen commands and user hooks in sandboxed copies of the checkout.

A command runs against a private copy of the checkout with the task's pending
edits applied, inside an operating-system sandbox (see ``sandbox``). Changes
the command makes are discarded with its copy; edits still go through the
file tools. Commands diagnose; configured checks remain the verification
required for publication. Hooks run the same way, but can hand back the
contents of named files, which the task may then stage as edits.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

from llm_cli.agent.source_policy import (
    cached_source_private_values,
    ensure_safe_content,
)
from llm_cli.agent.tools import TaskCancelled, ToolOutcome
from llm_cli.coordination.scopes import normalize_changed_path
from llm_cli.errors import LlmCoordError
from llm_cli.execution.checks import (
    materialize_snapshot_file,
    source_snapshot,
    supervised_run,
)
from llm_cli.execution.environment import SANDBOX_VARIABLES, EnvironmentSupplier
from llm_cli.execution.processes import PreparedProcess
from llm_cli.execution.sandbox import SandboxPolicy, uses_reaper, wrap
from llm_cli.git.environment import run_git
from llm_cli.ids import new_id
from llm_cli.workspace.batches import BatchFile, candidate_target
from llm_cli.workspace.identity import DIRECTORY_MODE
from llm_cli.workspace.isolated import copy_runtime_files

# Ignored dependency folders a command may read in place. Copying them would
# be slow, and virtual environments embed absolute paths.
DEPENDENCY_PATHS = (".venv", "venv", "node_modules")
_CAPTURE_BYTES = 1024 * 1024
_RESULT_HEAD_BYTES = 4 * 1024
_RESULT_TAIL_BYTES = 28 * 1024
# Files a hook hands back are source files; larger ones are not read back.
_MAX_READ_BACK_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class HookRun:
    """How a hook ended, and the files it was asked to hand back."""

    state: str
    exit_code: int | None
    output: str
    # Path to content after the run; None when the file no longer exists.
    files: dict[str, bytes | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CommandSettings:
    """Daemon-wide command policy; tasks add their checkout and edits."""

    snapshot_root: Path
    protected: tuple[Path, ...] = ()
    # "ask", "allow", or "off"; see Settings.agent_commands.
    approval: str = "ask"


class CommandRunner:
    """Run one task's commands against snapshots of its checkout and edits."""

    def __init__(
        self,
        *,
        root: Path,
        snapshot_root: Path,
        candidates: Callable[[], tuple[BatchFile, ...]],
        cancelled: Callable[[], bool],
        emit: Callable[[str, dict[str, object]], None],
        lock: RLock,
        sandbox: str,
        protected: Sequence[Path] = (),
        dependency_paths: Sequence[str] = DEPENDENCY_PATHS,
        deadline_at: float | None = None,
        search_path: str | None = None,
        runtime_files: tuple[str, ...] = (),
        suppress_output: bool = False,
        sensitive_paths: tuple[str, ...] = (),
        environment: EnvironmentSupplier | None = None,
        process_socket_directory: Callable[[], Path] | None = None,
    ) -> None:
        self.environment = environment
        self.process_socket_directory = process_socket_directory
        self.runtime_files = runtime_files
        self.suppress_output = suppress_output
        self.sensitive_paths = sensitive_paths
        self.root = root.resolve()
        self.snapshot_root = snapshot_root
        self.candidates = candidates
        self.cancelled = cancelled
        self.emit = emit
        self.lock = lock
        self.sandbox = sandbox
        self.protected = tuple(path.resolve() for path in protected)
        self.dependency_paths = tuple(dependency_paths)
        self.deadline_at = deadline_at or (time.time() + 7200)
        self.search_path = (
            search_path if search_path is not None else os.environ.get("PATH", "")
        )

    def run(self, argv: list[str], cwd: str, timeout: int) -> ToolOutcome:
        if self.cancelled():
            raise TaskCancelled("task stopped")
        try:
            ensure_safe_content("\0".join(argv))
        except LlmCoordError:
            return ToolOutcome(
                "command arguments contain recognized secret material", True
            )
        relative_cwd = "." if cwd in {"", "."} else normalize_changed_path(cwd)
        state, exit_code, output, clipped, duration, _ = self._execute(
            argv, relative_cwd, timeout, quiet=False
        )
        return ToolOutcome(
            _result(state, exit_code, duration, output, clipped),
            state not in {"completed"},
        )

    def prepare_process(
        self,
        argv: list[str],
        cwd: str,
        *,
        process_id: str,
        run_root: Path,
    ) -> PreparedProcess:
        """Prepare only while the manager holds this workspace's activity pin.

        The caller has already adopted its pending ordinary-source overlay.
        The long-lived command writes the private worktree, never the checkout.
        """
        from llm_cli.workspace.runtime import private_value_sets, source_guarded

        if self.cancelled():
            raise TaskCancelled("task stopped")
        ensure_safe_content("\0".join(argv))
        relative = "." if cwd in {"", "."} else normalize_changed_path(cwd)
        directory = (self.root / relative).resolve()
        if not directory.is_relative_to(self.root) or not directory.is_dir():
            raise ValueError("process cwd is not a directory in the private workspace")
        if self.candidates():
            raise ValueError(
                "adopt pending private source before starting a managed process"
            )
        run_directory = run_root.resolve() / process_id
        run_directory.mkdir(mode=0o700, parents=True)
        home = run_directory / "home"
        home.mkdir(mode=0o700)
        (home / "tmp").mkdir(mode=0o700)
        try:
            environment = self.environment() if self.environment is not None else None
            # Output redaction keeps every private value; the durable source
            # guard keeps only the credential-like ones (see source_guarded).
            sensitive_values, source_values = private_value_sets(
                self.root,
                tuple(sorted(self.runtime_files)),
                source_paths=tuple(sorted(self.sensitive_paths)),
                strict_private=True,
            )
            env = self._environment(home)
            if environment is not None:
                values, protected = environment.capture(
                    self.root,
                    runtime_root=self.root,
                    runtime_paths=self.runtime_files,
                )
                overrides = {
                    name: value
                    for name, value in env.items()
                    if name in SANDBOX_VARIABLES
                }
                env.update(values)
                env.update(overrides)
                sensitive_values += protected
                # Credential-named variables and URL passwords.
                source_values += tuple(
                    value for value in protected if source_guarded(value, named=True)
                )
            ipc = (
                self.process_socket_directory()
                if self.process_socket_directory
                else None
            )
            if ipc is not None:
                env["LOUPE_PROCESS_SOCKET_DIR"] = str(ipc)
            public_argv, public_cwd = list(argv), relative
            for value in sorted(set(sensitive_values), key=len, reverse=True):
                if value:
                    public_argv = [
                        arg.replace(value, "[private value]") for arg in public_argv
                    ]
                    public_cwd = public_cwd.replace(value, "[private value]")
            policy = SandboxPolicy(
                writable=(self.root, home, *((ipc,) if ipc is not None else ())),
                protected=self.protected,
            )
            return PreparedProcess(
                process_id=process_id,
                argv=tuple(wrap(self.sandbox, policy, argv, cwd=directory)),
                cwd=directory,
                env=env,
                run_directory=run_directory,
                public_command=" ".join(public_argv),
                public_cwd=public_cwd,
                sensitive_values=sensitive_values,
                source_values=source_values,
                reaper=uses_reaper(self.sandbox),
            )
        except Exception:
            shutil.rmtree(run_directory)
            raise

    def run_hook(
        self,
        argv: list[str],
        timeout: int,
        *,
        hook_input: object = None,
        read_back: Sequence[str] = (),
    ) -> HookRun:
        """Run a user hook in a snapshot without showing its output.

        ``hook_input`` is written as JSON to a file named by the
        ``LOUPE_HOOK_INPUT`` variable. The contents of ``read_back`` paths are
        returned as they were when the hook finished.
        """

        if self.cancelled():
            raise TaskCancelled("task stopped")
        state, exit_code, output, clipped, _, files = self._execute(
            argv, ".", timeout, quiet=True, hook_input=hook_input, read_back=read_back
        )
        if clipped:
            output += "\n[output was capped or withheld]"
        return HookRun(state, exit_code, output, files)

    def _execute(
        self,
        argv: list[str],
        relative_cwd: str,
        timeout: int,
        *,
        quiet: bool,
        hook_input: object = None,
        read_back: Sequence[str] = (),
    ) -> tuple[str, int | None, str, bool, float, dict[str, bytes | None]]:
        emit = (lambda kind, payload: None) if quiet else self.emit
        run_id = new_id("command")
        run_directory = self.snapshot_root / run_id
        started = time.monotonic()
        deadline = started + min(timeout, max(0, self.deadline_at - time.time()))
        output = ""
        clipped = False
        state, exit_code = "error", None
        files: dict[str, bytes | None] = {}
        environment = None
        sensitive_values = cached_source_private_values(self.root)
        try:
            environment = self.environment() if self.environment is not None else None
            if environment is not None:
                sensitive_values += environment.sensitive_values
            public_argv = list(argv)
            public_cwd = relative_cwd
            for value in sorted(sensitive_values, key=len, reverse=True):
                public_argv = [
                    arg.replace(value, "[private value]") for arg in public_argv
                ]
                public_cwd = public_cwd.replace(value, "[private value]")
            emit(
                "command.started",
                {
                    "run_id": run_id,
                    "argv": public_argv,
                    "cwd": public_cwd,
                    "timeout": timeout,
                    "sandbox": self.sandbox,
                },
            )
            source = run_directory / "source"
            home = run_directory / "home"
            source.mkdir(parents=True)
            home.mkdir(mode=0o700)
            (home / "tmp").mkdir()
            screened = self._capture(source)
            if self.runtime_files:
                copy_runtime_files(self.root, source, self.runtime_files)
            readable = () if self.runtime_files else self._link_dependencies(source)
            from llm_cli.workspace.runtime import private_output_values

            sensitive_values += private_output_values(
                source,
                tuple(sorted(self.runtime_files)),
                source_paths=tuple(sorted(set(self.sensitive_paths) | screened)),
            )
            source = source.resolve()
            home = home.resolve()
            directory = (source / relative_cwd).resolve()
            if not directory.is_relative_to(source) or not directory.is_dir():
                raise ValueError(
                    f"{relative_cwd} is not a directory in the checkout snapshot"
                )
            env = self._environment(home)
            if environment is not None:
                overrides = {
                    name: value
                    for name, value in env.items()
                    if name in SANDBOX_VARIABLES
                }
                session_values, session_secrets = environment.capture(
                    source, readable_roots=readable
                )
                env.update(session_values)
                env.update(overrides)
                sensitive_values += session_secrets
            if hook_input is not None:
                input_file = home / "hook-input.json"
                input_file.write_text(json.dumps(hook_input), encoding="utf-8")
                env["LOUPE_HOOK_INPUT"] = str(input_file)
            ipc = (
                self.process_socket_directory()
                if self.process_socket_directory
                else None
            )
            if ipc is not None:
                env["LOUPE_PROCESS_SOCKET_DIR"] = str(ipc)
            policy = SandboxPolicy(
                writable=(source, home, *((ipc,) if ipc is not None else ())),
                protected=(self.root, *self.protected),
                readable=readable,
            )
            exit_code, output, clipped, stopped = supervised_run(
                wrap(self.sandbox, policy, argv, cwd=directory),
                cwd=directory,
                env=env,
                deadline=deadline,
                remaining=_CAPTURE_BYTES,
                cancelled=self.cancelled,
                sensitive_values=sensitive_values,
                on_output=(
                    (lambda text: None)
                    if self.suppress_output
                    else lambda text: emit(
                        "command.output", {"run_id": run_id, "text": text}
                    )
                ),
                reaper=uses_reaper(self.sandbox),
            )
            if environment is not None:
                environment.require()
            # "error" from the supervisor means output was withheld for secret
            # material; the command itself still ran to completion.
            state = "completed" if stopped is None or stopped == "error" else stopped
            if state == "completed" and not self.suppress_output:
                captured = {path: _read_back(source, path) for path in read_back}
                for body in captured.values():
                    if body is not None:
                        ensure_safe_content(body)
                        if any(value.encode() in body for value in sensitive_values):
                            raise ValueError(
                                "Hook return contained private runtime values."
                            )
                files = captured
        except (OSError, ValueError, RuntimeError, LlmCoordError) as exc:
            state = "cancelled" if self.cancelled() else "error"
            message = str(exc)
            for value in sorted(sensitive_values, key=len, reverse=True):
                message = message.replace(value, "[private value]")
            output += "\n" + message
        finally:
            with suppress(OSError):
                shutil.rmtree(run_directory)
            duration = time.monotonic() - started
            emit(
                "command.finished",
                {
                    "run_id": run_id,
                    "state": state,
                    "exit_code": exit_code,
                    "duration": duration,
                    "truncated": clipped,
                },
            )
        if self.suppress_output:
            output = "Output withheld: command had access to private runtime files."
            files = {}
        if self.cancelled():
            raise TaskCancelled("task stopped")
        return state, exit_code, output, clipped, duration, files

    def _capture(self, target: Path) -> set[str]:
        """Copy the checkout's source and apply pending edits on top."""

        with self.lock:
            files = self.candidates()
            modes: dict[str, str] = {}
            screened: set[str] = set()
            _, bodies = source_snapshot(
                self.root, contents=True, _modes=modes, _screened=screened
            )
        for path, body in bodies.items():
            if body is not None:
                materialize_snapshot_file(target, path, body, modes[path])
        for file in sorted(
            files,
            key=lambda item: (
                0 if item.mode == DIRECTORY_MODE else 1,
                item.relative_path,
            ),
        ):
            materialize_snapshot_file(
                target, file.relative_path, file.content, file.mode
            )

        return screened

    def _link_dependencies(self, source: Path) -> tuple[Path, ...]:
        """Expose ignored dependency folders read-only at their usual paths."""

        readable: list[Path] = []
        for raw_relative in self.dependency_paths:
            try:
                relative = normalize_changed_path(raw_relative)
            except ValueError:
                continue
            if relative != raw_relative or relative in {"", "."}:
                continue
            parts = Path(relative).parts
            if any(part.casefold() == ".git" for part in parts):
                continue
            step = self.root
            link_step = source
            traverses_symlink = False
            for part in parts:
                step = step / part
                link_step = link_step / part
                if step.is_symlink() or link_step.is_symlink():
                    traverses_symlink = True
                    break
            if traverses_symlink:
                continue
            original = self.root / relative
            link = source / relative
            if not original.is_dir() or link.exists() or link.is_symlink():
                continue
            resolved = original.resolve()
            if resolved == self.root or not resolved.is_relative_to(self.root):
                continue
            if any(
                (resolved == protected or resolved.is_relative_to(protected))
                and not self.root.is_relative_to(protected)
                for protected in self.protected
            ):
                continue
            ignored = run_git(
                self.root, ["check-ignore", "-q", "--", relative], check=False
            )
            if ignored.returncode != 0:
                continue
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(original, target_is_directory=True)
            readable.append(resolved)
        return tuple(readable)

    def _environment(self, home: Path) -> dict[str, str]:
        # Only the search path is inherited. Credentials in the daemon's
        # environment never reach a model-chosen command.
        return {
            "PATH": self.search_path or os.defpath,
            "HOME": str(home),
            "TMPDIR": str(home / "tmp"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        }


def cleanup_command_snapshots(snapshot_root: Path) -> None:
    """Remove snapshots left by an earlier daemon; none can still be running."""

    if not snapshot_root.is_dir() or snapshot_root.is_symlink():
        return
    for entry in snapshot_root.iterdir():
        if entry.name.startswith("command_") and not entry.is_symlink():
            with suppress(OSError):
                shutil.rmtree(entry)


def _read_back(source: Path, relative: str) -> bytes | None:
    """A snapshot file's contents, or None if the hook removed it.

    Symlinks, directories, and oversized files raise ValueError, so the hook's
    result for that path is not used.
    """

    target = candidate_target(source, relative)
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError(f"{relative} is no longer a regular file")
    if not target.exists():
        return None
    if target.stat().st_size > _MAX_READ_BACK_BYTES:
        raise ValueError(f"{relative} grew too large to read back")
    return target.read_bytes()


def _result(
    state: str, exit_code: int | None, duration: float, output: str, clipped: bool
) -> str:
    status = {
        "completed": f"exit {exit_code}",
        "timed_out": "timed out",
        "cancelled": "cancelled",
    }.get(state, "could not run")
    header = (
        f"{status} after {duration:.1f}s "
        "(sandboxed copy with your pending edits; its changes were discarded)"
    )
    encoded = output.encode("utf-8")
    if len(encoded) > _RESULT_HEAD_BYTES + _RESULT_TAIL_BYTES:
        omitted = len(encoded) - _RESULT_HEAD_BYTES - _RESULT_TAIL_BYTES
        output = (
            encoded[:_RESULT_HEAD_BYTES].decode("utf-8", errors="ignore")
            + f"\n[... {omitted} bytes of output omitted ...]\n"
            + encoded[-_RESULT_TAIL_BYTES:].decode("utf-8", errors="ignore")
        )
    if clipped:
        output += "\n[output was capped or withheld]"
    return header + ("\n" + output if output.strip() else "\n(no output)")


__all__ = [
    "DEPENDENCY_PATHS",
    "CommandRunner",
    "CommandSettings",
    "HookRun",
    "cleanup_command_snapshots",
]
