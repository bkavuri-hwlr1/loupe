#!/usr/bin/env python3
"""Exercise real local daemons with a deterministic, credential-free provider.

Run from an all-extras development environment: python scripts/soak.py
--duration 3600 --output /tmp/soak.json. All repositories, profile state and
physical authority are disposable; no configured user provider is constructed.

E5 adds pressure options for ADR 0011's rollout evidence (G8): a checkout cut
over to ``workspace`` next to the legacy one (``--cutover-checkout``), a
brand-new checkout initialized via G7's claim-free first registration
(``--first-registration-checkout``), native watchers with outside-edit bursts
(``--watchers``), an isolated process workspace writing build output
(``--isolated-process``) and ownership loss through idle releases and a second
disposable profile (``--ownership-loss``). ``--all-pressures`` enables all five.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from llm_cli.errors import LlmCoordError
from llm_cli.paths import AppPaths
from llm_cli.protocol.client import DaemonClient
from llm_cli.providers.base import ModelTurn, ToolCallRequest, ToolCallResult
from llm_cli.workspace.installation import private_write

MAIN_PROFILE = "soak"
PEER_PROFILE = "soak-peer"
# Every build output carries this prefix, so one search finds any cycle's.
BUILD_MARKER = "LOUPE-SOAK-BUILD-"
WATCHED_FILES = 24
PROCESS_ACTIVE_STATES = frozenset({"starting", "running", "stopping"})


class InvariantFailure(RuntimeError):
    """The run observed an incorrect result or exceeded a recorded bound."""


@dataclass(frozen=True)
class Bounds:
    database_bytes: int = 128 * 1024 * 1024
    candidate_bytes: int = 128 * 1024 * 1024
    open_files: int = 256
    threads: int = 48
    memory_bytes: int = 768 * 1024 * 1024
    rpc_p99_ms: float = 5000


def positive(value: str) -> float:
    result = float(value)
    if not 0 < result < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return result


def positive_count(value: str) -> int:
    result = int(value)
    if result < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


@dataclass(frozen=True)
class Work:
    label: str
    path: str
    content: str
    previous: str | None
    held: bool
    lane: str = ""
    build_nonce: str | None = None


@dataclass(frozen=True)
class Lane:
    """One long-lived conversation that edits, publishes, applies and undoes."""

    name: str
    checkout: str
    mode: str
    process: bool = False


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument(
        "--duration", type=positive, default=1800, help="seconds (default: 1800)"
    )
    result.add_argument("--seed", type=int, default=20261022)
    result.add_argument("--restart-interval", type=positive, default=120)
    result.add_argument("--cycle-interval", type=positive, default=10)
    result.add_argument("--output", type=Path, default=Path("soak-result.json"))
    result.add_argument(
        "--samples",
        type=Path,
        help="resource-curve JSON lines, appended every cycle "
        "(default: OUTPUT with a .samples.jsonl suffix)",
    )
    result.add_argument(
        "--max-cycles",
        type=positive_count,
        help="stop after at most this many completed cycles",
    )
    result.add_argument(
        "--growing-paths",
        action="store_true",
        help="stress retained manifests by adding fresh paths each cycle",
    )
    result.add_argument(
        "--keep", action="store_true", help="retain disposable evidence"
    )
    pressure = result.add_argument_group("E5 pressure options")
    pressure.add_argument(
        "--cutover-checkout",
        action="store_true",
        help="add a second checkout cut over to the workspace regime, next to "
        "the legacy one, with its own shared conversation",
    )
    pressure.add_argument(
        "--first-registration-checkout",
        action="store_true",
        help="enable [workspace] claim_free_first_registration = true after "
        "legacy/cutover setup and open a third checkout via G7's "
        "first-registration path (v3 marker, shared + isolated + one-shot)",
    )
    pressure.add_argument(
        "--watchers",
        action="store_true",
        help="run native file watchers and burst outside edits each cycle into "
        "files a shared conversation read",
    )
    pressure.add_argument("--watch-burst", type=positive_count, default=6)
    pressure.add_argument(
        "--watch-report-timeout",
        type=positive,
        default=30,
        help="seconds an outside edit may take to reach its session",
    )
    pressure.add_argument(
        "--isolated-process",
        action="store_true",
        help="an isolated conversation starts a managed process that writes "
        "ignored build output each cycle",
    )
    pressure.add_argument(
        "--ownership-loss",
        action="store_true",
        help="idle releases and a second disposable profile taking a checkout "
        "over and handing it back",
    )
    pressure.add_argument(
        "--idle-every",
        type=positive_count,
        default=20,
        help="cycles between idle releases (default: 20)",
    )
    pressure.add_argument(
        "--takeover-every",
        type=positive_count,
        default=40,
        help="cycles between second-profile takeovers (default: 40)",
    )
    pressure.add_argument(
        "--idle-release-seconds",
        type=positive,
        help="harness-only override of the 30-second idle release, for short "
        "test runs; the 24-hour run keeps the product value",
    )
    pressure.add_argument(
        "--all-pressures",
        action="store_true",
        help="enable --cutover-checkout, --first-registration-checkout, "
        "--watchers, --isolated-process and --ownership-loss",
    )
    power = result.add_argument_group("power and sleep evidence")
    power.add_argument(
        "--power-log",
        choices=("auto", "off"),
        default="auto",
        help="on macOS, record AC power, sleep assertions and the run's "
        "pmset -g log sleep/wake events (default: auto)",
    )
    power.add_argument(
        "--pmset-log",
        type=Path,
        help="attach sleep/wake events from a saved 'pmset -g log' file instead "
        "of running pmset",
    )
    power.add_argument(
        "--require-ac-power",
        action="store_true",
        help="on macOS, refuse to start unless the Mac draws AC power",
    )
    control = result.add_argument_group("negative controls (each must fail)")
    control.add_argument(
        "--inject-lost-write",
        action="store_true",
        help="negative control: delete one published file",
    )
    control.add_argument(
        "--inject-regime-change",
        action="store_true",
        help="negative control: cut the legacy checkout over mid-run",
    )
    control.add_argument(
        "--inject-first-registration-fallback",
        action="store_true",
        help="negative control (with --first-registration-checkout): "
        "downgrades the first-registration marker and provenance mid-run",
    )
    control.add_argument(
        "--inject-missed-watch-event",
        action="store_true",
        help="negative control (with --watchers): the daemon drops watcher "
        "events for watched files",
    )
    control.add_argument(
        "--inject-build-leak",
        action="store_true",
        help="negative control (with --isolated-process): the scripted model "
        "copies build output into its published source",
    )
    control.add_argument(
        "--inject-ownership-hold",
        action="store_true",
        help="negative control (with --ownership-loss): the second profile keeps "
        "a running task, so it never hands the checkout back",
    )
    return result


def normalize(options: argparse.Namespace) -> argparse.Namespace:
    """Apply --all-pressures and refuse controls without their pressure."""
    if options.all_pressures:
        options.cutover_checkout = True
        options.first_registration_checkout = True
        options.watchers = True
        options.isolated_process = True
        options.ownership_loss = True
    for control, pressure in (
        ("inject_first_registration_fallback", "first_registration_checkout"),
        ("inject_missed_watch_event", "watchers"),
        ("inject_build_leak", "isolated_process"),
        ("inject_ownership_hold", "ownership_loss"),
    ):
        if getattr(options, control) and not getattr(options, pressure):
            raise SystemExit(
                f"--{control.replace('_', '-')} needs --{pressure.replace('_', '-')}"
            )
    return options


def lanes(options: argparse.Namespace) -> list[Lane]:
    result = [
        Lane("shared", "legacy", "shared"),
        Lane("isolated", "legacy", "isolated"),
    ]
    if options.cutover_checkout:
        result.append(Lane("workspace-shared", "workspace", "shared"))
    if options.first_registration_checkout:
        result.append(Lane("first-reg-shared", "first_registration", "shared"))
        result.append(Lane("first-reg-isolated", "first_registration", "isolated"))
    if options.isolated_process:
        result = [
            dataclasses.replace(lane, process=True) if lane.name == "isolated" else lane
            for lane in result
        ]
    return result


def git(root: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        },
        timeout=30,
    ).stdout.strip()


def wait(
    predicate: Callable[[], Any], timeout: float = 60, what: str = "operation"
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.05)
    raise InvariantFailure(f"{what} did not settle before its {timeout:g}-second bound")


def verify_files(repository: Path, expected: Mapping[str, str | None]) -> None:
    for relative, content in expected.items():
        target = repository / relative
        actual = target.read_text() if target.exists() else None
        if actual != content:
            raise InvariantFailure(f"published change lost or corrupted: {relative}")


def percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))]


def check_bounds(sample: Mapping[str, float | int], bounds: Bounds) -> None:
    for name, maximum in asdict(bounds).items():
        if name not in sample:
            raise InvariantFailure(f"resource metric missing: {name}")
        if sample[name] > maximum:
            raise InvariantFailure(
                f"resource bound exceeded: {name}={sample[name]} > {maximum}"
            )


def check_regime(
    name: str, expected: Mapping[str, Any], observed: Mapping[str, Any]
) -> None:
    """No checkout's regime, origin or regime generation changes unexpectedly."""
    changed = {
        key: (expected[key], observed.get(key))
        for key in expected
        if observed.get(key) != expected[key]
    }
    if changed:
        raise InvariantFailure(
            f"regime or origin changed unexpectedly for {name}: "
            + ", ".join(
                f"{key} {before!r} -> {after!r}"
                for key, (before, after) in sorted(changed.items())
            )
        )


def find_build_leaks(
    repository: Path, published: Iterable[tuple[str, bytes | None]]
) -> list[str]:
    """Build output must never reach a publication or the primary checkout.

    ``published`` yields each published path and candidate body. Any path
    under ``build/`` or any body carrying a build marker is a leak, as is a
    primary checkout file that carries one.
    """
    marker = BUILD_MARKER.encode()
    leaks = [
        f"published {relative}"
        for relative, body in published
        if relative == "build"
        or relative.startswith("build/")
        or (body is not None and marker in body)
    ]
    if (repository / "build").exists():
        leaks.append(f"primary checkout {repository.name}/build")
    for path in sorted(repository.rglob("*")):
        if ".git" in path.relative_to(repository).parts or not path.is_file():
            continue
        if path.is_symlink():
            continue
        if marker in path.read_bytes():
            leaks.append(f"primary checkout {path.relative_to(repository)}")
    return leaks


def watch_window_healthy(
    health: Mapping[str, Any] | None, root: Path, since: float
) -> bool:
    """Native watchers answered for ``root`` and reported no loss since ``since``."""
    if not health:
        return False
    entry = health.get(str(root))
    if entry is None:
        return False
    return (
        float(entry.get("last_unhealthy_at", 0)) < since
        and int(entry.get("narrowed", 0)) + int(entry.get("full", 0)) > 0
    )


_PMSET_LINE = re.compile(
    r"^(?P<when>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{4})\s+"
    r"(?P<kind>Sleep|Wake|DarkWake|Start|Shutdown|Restart)\s+(?P<detail>.*)$"
)


def parse_pmset_log(
    text: str, started: datetime, finished: datetime, *, margin: float = 60
) -> list[dict[str, str]]:
    """Return sleep/wake/boot events from ``pmset -g log`` within the run."""
    low = started - timedelta(seconds=margin)
    high = finished + timedelta(seconds=margin)
    events = []
    for line in text.splitlines():
        match = _PMSET_LINE.match(line.strip())
        if match is None:
            continue
        when = datetime.strptime(match["when"], "%Y-%m-%d %H:%M:%S %z")
        if low <= when <= high:
            events.append(
                {
                    "at": when.astimezone(UTC).isoformat(),
                    "kind": match["kind"],
                    "detail": match["detail"].strip()[:240],
                }
            )
    return events


def _command(*argv: str) -> str | None:
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, check=False, timeout=60
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def power_snapshot() -> dict[str, Any]:
    """AC power and sleep-prevention assertions at the start of a macOS run."""
    battery = _command("pmset", "-g", "batt") or ""
    assertions = _command("pmset", "-g", "assertions") or ""
    return {
        "power_source": next(
            (
                line.split("'")[1]
                for line in battery.splitlines()
                if "drawing from" in line and line.count("'") >= 2
            ),
            None,
        ),
        "sleep_assertions": [
            line.strip()
            for line in assertions.splitlines()
            if "caffeinate" in line or "PreventUserIdleSystemSleep" in line
        ][:20],
    }


def _tool(name: str, call: str = "", **arguments: object) -> ToolCallRequest:
    return ToolCallRequest(
        call_id=f"{name}-{call or arguments.get('path', '')}",
        name=name,
        arguments=arguments,
    )


class SoakProvider:
    """Durable read/write/finish script, paused after editing for crash replay.

    A process request starts a managed process after the read, waits for it
    to exit, then writes. The durable snapshot lets a restarted daemon resume
    the script exactly where the killed one stopped.
    """

    name = "soak-scripted"

    def __init__(self, model: str) -> None:
        self.model = model
        self.step = "read"
        self.request: dict[str, Any] = {}
        self.process_id: str | None = None
        self.polls = 0

    def session(
        self,
        *,
        system: str,
        tools: Sequence[Mapping[str, object]],
        state: Mapping[str, object] | None = None,
    ) -> SoakProvider:
        if state:
            self.step = str(state["step"])
            self.request = dict(state["request"])  # type: ignore[call-overload]
            process = state.get("process_id")
            self.process_id = None if process is None else str(process)
            self.polls = int(state.get("polls", 0))  # type: ignore[call-overload]
        return self

    def snapshot(self) -> Mapping[str, object]:
        return {
            "step": self.step,
            "request": self.request,
            "process_id": self.process_id,
            "polls": self.polls,
        }

    def send_user(self, text: str) -> ModelTurn:
        self.step, self.process_id, self.polls = "read", None, 0
        self.request, _ = json.JSONDecoder().raw_decode(text.split("SOAK ", 1)[1])
        return ModelTurn(
            text="", tool_calls=(_tool("read_file", path=self.request["path"]),)
        )

    def _write(self) -> ModelTurn:
        self.step = "write"
        content = self.request["content"]
        process = self.request.get("process")
        if process and process.get("leak"):
            # Negative control: build output copied into published source.
            content += f"copied build output {process['nonce']}\n"
        return ModelTurn(
            text="",
            tool_calls=(
                _tool("write_file", path=self.request["path"], content=content),
            ),
        )

    def send_tool_results(self, results: Sequence[ToolCallResult]) -> ModelTurn:
        # A new file may legitimately be absent at the first read. Every later
        # tool result must succeed, including the source read on following turns.
        if self.step != "read" and any(item.is_error for item in results):
            raise InvariantFailure(
                f"scripted tool failed: {[item.content for item in results]}"
            )
        process = self.request.get("process")
        if self.step == "read":
            if not process:
                return self._write()
            self.step = "process_start"
            return ModelTurn(
                text="",
                tool_calls=(
                    _tool(
                        "start_process",
                        call=self.request["label"],
                        argv=list(process["argv"]),
                        cwd=".",
                    ),
                ),
            )
        if self.step in {"process_start", "process_poll"}:
            info, _ = json.JSONDecoder().raw_decode(results[0].content.lstrip())
            self.process_id = str(info["process_id"])
            if self.step == "process_poll" and info.get("state") not in (
                PROCESS_ACTIVE_STATES
            ):
                if info.get("exit_code") != 0:
                    raise InvariantFailure(f"build process failed: {info}")
                return self._write()
            self.step = "process_poll"
            self.polls += 1
            if self.polls > 600:
                raise InvariantFailure("build process did not exit within 60 seconds")
            if self.polls > 1:
                time.sleep(0.1)
            return ModelTurn(
                text="",
                tool_calls=(
                    _tool(
                        "process_output",
                        call=f"{self.request['label']}-{self.polls}",
                        process_id=self.process_id,
                    ),
                ),
            )
        if self.step == "write":
            self.step = "finish"
            signals = Path(os.environ["LOUPE_SOAK_ROOT"]) / "signals"
            (signals / (self.request["label"] + ".ready")).write_text(str(os.getpid()))
            wait(
                lambda: (signals / (self.request["label"] + ".release")).exists(),
                what="scripted release",
            )
            return ModelTurn(
                text="",
                tool_calls=(
                    _tool("finish_task", answer="Soak edit complete", summary="soak"),
                ),
            )
        raise InvariantFailure("finish was refused; no scripted retry can hide it")

    def record_tool_results(self, results: Sequence[ToolCallResult]) -> None:
        if any(item.is_error for item in results):
            raise InvariantFailure("terminal scripted tool failed")


def _instrument_watchers(
    soak_root: Path, profile: str, drop: str | None
) -> Callable[[Path, str], None]:
    """Record watcher health for the driver; optionally drop events (control).

    Only this disposable daemon process is patched. ``drop`` names a path
    prefix whose watcher events are discarded, a deliberately injected lost
    wake-up that the outside-edit invariant must catch.
    """
    from llm_cli.workspace import watchers

    health = soak_root / "signals" / f"watch-health-{profile}.json"
    lock = threading.Lock()
    try:
        state: dict[str, dict[str, Any]] = dict(json.loads(health.read_text()))
    except (OSError, ValueError):
        state = {}

    def note(where: Path, outcome: str, unhealthy: bool, reason: str | None) -> None:
        with lock:
            entry = state.setdefault(
                str(Path(where).resolve()),
                {
                    "narrowed": 0,
                    "full": 0,
                    "polling": 0,
                    "losses": 0,
                    "last_unhealthy_at": 0.0,
                    "last_reason": None,
                },
            )
            entry[outcome] += 1
            if reason is not None:
                entry["last_reason"] = reason[:200]
            if unhealthy:
                entry["last_unhealthy_at"] = time.time()
            temporary = health.with_suffix(".tmp")
            temporary.write_text(json.dumps(state))
            os.replace(temporary, health)

    original = watchers.WatchRegistry.changes

    def changes(
        self: watchers.WatchRegistry,
        root: Path,
        cursor: watchers.Cursor | None,
    ) -> watchers.Changes | None:  # pragma: no cover - runs in the daemon
        result = original(self, root, cursor)
        if result is None:
            note(root, "polling", True, "no native watcher for this checkout")
        elif result.full is not None:
            note(root, "full", False, result.full)
        else:
            note(root, "narrowed", False, None)
            if drop is not None:

                def kept(item: str) -> bool:
                    return item != drop.rstrip("/") and not item.startswith(drop)

                result = dataclasses.replace(
                    result,
                    paths={k: v for k, v in result.paths.items() if kept(k)},
                    spellings={k: v for k, v in result.spellings.items() if kept(k)},
                )
        return result

    watchers.WatchRegistry.changes = changes  # type: ignore[method-assign]

    def on_loss(where: Path, reason: str) -> None:
        note(where, "losses", True, reason)

    return on_loss


def daemon_entry(root: Path, profile: str = MAIN_PROFILE) -> None:
    """Inject a disposable authority at construction, never via product config."""
    from llm_cli.daemon import main
    from llm_cli.daemon.service import DaemonService
    from llm_cli.workspace import authority

    harness_file = root / "harness.json"
    harness = json.loads(harness_file.read_text()) if harness_file.exists() else {}
    if harness.get("idle_release_seconds") is not None:
        # Harness-only: short test runs cannot wait the product's 30 seconds.
        authority.IDLE_SECONDS = float(harness["idle_release_seconds"])
    on_watch_lost: Callable[[Path, str], None] | None = None
    if harness.get("watch_health"):
        on_watch_lost = _instrument_watchers(
            root, profile, harness.get("drop_watch_prefix")
        )

    class Service(DaemonService):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["authority_root"] = root / "physical-authority" / "v1"
            super().__init__(*args, **kwargs)
            self.providers.register(
                SoakProvider.name, lambda model: SoakProvider(str(model))
            )

        def _watch_lost(self, root: Path, reason: str) -> None:
            if on_watch_lost is not None:
                on_watch_lost(root, reason)
            super()._watch_lost(root, reason)

    main.DaemonService = Service  # type: ignore[attr-defined]
    main.main(["--profile", profile])


JOURNAL_CHECKS = {
    "workspace_batches": "state IN ('applying','operator_attention')",
    "workspace_publications": "operation_state IN ('prepared','operator_attention')",
    "isolated_sync_journal": "state='prepared'",
    "isolated_runtime_journal": "1",
    "authority_journals": "state <> 'confirmed'",
    "tasks": "state NOT IN ('completed','cancelled','failed')",
}


@contextmanager
def _connect(database: Path) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection and deterministically close it on exit."""
    connection = sqlite3.connect(database)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def check_journals(database: Path) -> None:
    with _connect(database) as connection:
        for table, condition in JOURNAL_CHECKS.items():
            count = connection.execute(
                f"SELECT count(*) FROM {table} WHERE {condition}"
            ).fetchone()[0]
            if count:
                raise InvariantFailure(
                    f"unrecovered journal or stuck task: {table}={count}"
                )


def make_repository(path: Path, lane_names: Iterable[str]) -> None:
    path.mkdir()
    (path / "docs").mkdir()
    (path / "docs/base.txt").write_text("base\n")
    for name in lane_names:
        (path / f"docs/{name}.txt").write_text(f"base {name}\n")
    (path / "watched").mkdir()
    for number in range(WATCHED_FILES):
        (path / f"watched/w-{number:02}.txt").write_text(f"watched {number}\n")
    (path / ".gitignore").write_text(".env\nbuild/\n")
    (path / ".env").write_text("SOAK_VALUE=private-soak-runtime-value\n")
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Loupe soak")
    git(path, "config", "user.email", "soak@example.invalid")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "soak base")
    git(path, "branch", "peer")


class Daemon:
    """One disposable profile's daemon process and its control database."""

    def __init__(self, root: Path, profile: str, env: Mapping[str, str]) -> None:
        self.root, self.profile, self.env = root, profile, dict(env)
        self.paths = AppPaths.resolve(profile, environ=self.env, home=root / "home")
        self.paths.ensure()
        self.client = DaemonClient(self.paths)  # Real default five-second RPC cap.
        self.latencies: list[float] = []
        self.restarts = 0
        self.process: subprocess.Popen[bytes] | None = None
        suffix = "" if profile == MAIN_PROFILE else f"-{profile}"
        self.log = (root / f"daemon-console{suffix}.log").open("ab")
        self.daemon_script = root / "frozen-soak.py"
        try:
            self.start()
        except BaseException:
            self.close()
            raise

    def rpc(self, method: str, **params: Any) -> Any:
        before = time.monotonic()
        try:
            return self.client.call(method, params, autostart=False)
        finally:
            self.latencies.append(1000 * (time.monotonic() - before))

    def start(self) -> None:
        self.process = subprocess.Popen(
            [
                sys.executable,
                str(self.daemon_script),
                "--_daemon",
                str(self.root),
                self.profile,
            ],
            env=self.env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

        def available() -> bool:
            if self.process is None or self.process.poll() is not None:
                raise InvariantFailure(f"{self.profile} daemon exited during startup")
            try:
                self.rpc("system.ping")
            except LlmCoordError:
                return False
            return True

        wait(available, what=f"{self.profile} daemon startup")

    def crash_restart(self) -> None:
        assert self.process is not None
        self.process.kill()
        self.process.wait(timeout=10)
        self.restarts += 1
        self.start()

    def task_state(self, task_id: str) -> str:
        with _connect(self.paths.control_db) as connection:
            row = connection.execute(
                "SELECT CASE WHEN w.status='awaiting_review' THEN w.status "
                "ELSE t.state END FROM tasks t LEFT JOIN task_workflows w "
                "USING(task_id) WHERE t.task_id=?",
                (task_id,),
            ).fetchone()
            return str(row[0]) if row else "missing"

    def settled(self, task_id: str, held: bool) -> None:
        def done() -> bool:
            state = self.task_state(task_id)
            if state in {"failed", "cancelled"}:
                with _connect(self.paths.control_db) as connection:
                    events = connection.execute(
                        "SELECT event_type,payload_json FROM task_events "
                        "WHERE task_id=? "
                        "ORDER BY sequence DESC LIMIT 5",
                        (task_id,),
                    ).fetchall()
                raise InvariantFailure(f"task {task_id} {state}: {events}")
            return state in {"completed", "awaiting_review"}

        wait(done, what=f"task {task_id}")
        expected = "awaiting_review" if held else "completed"
        if self.task_state(task_id) != expected:
            raise InvariantFailure(f"task {task_id} did not reach {expected}")

    def authority(self, repository: Path) -> dict[str, Any]:
        return dict(self.rpc("workspace.status", path=str(repository))["authority"])

    def handoffs(self, repository: Path) -> list[dict[str, Any]]:
        with _connect(self.paths.control_db) as connection:
            rows = connection.execute(
                "SELECT e.payload_json FROM checkout_events e JOIN checkouts c "
                "USING(checkout_id) WHERE c.canonical_path=? AND "
                "e.event_type='checkout.authority_handoff' ORDER BY e.sequence",
                (str(repository),),
            ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def process_metrics(self) -> dict[str, int]:
        assert self.process is not None
        pid = self.process.pid
        ps = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=True,
        )
        memory = int(ps.stdout.strip()) * 1024
        if sys.platform == "darwin":
            output = subprocess.run(
                ["ps", "-M", "-p", str(pid)], capture_output=True, text=True, check=True
            ).stdout
            threads = max(0, len(output.splitlines()) - 1)
            output = subprocess.run(
                ["lsof", "-a", "-p", str(pid), "-Ff"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            open_files = sum(
                line.startswith("f") and line[1:].isdigit()
                for line in output.splitlines()
            )
        else:
            threads = len(list(Path(f"/proc/{pid}/task").iterdir()))
            open_files = len(list(Path(f"/proc/{pid}/fd").iterdir()))
        return {"open_files": open_files, "threads": threads, "memory_bytes": memory}

    def published(self, seen: set[str]) -> list[tuple[str, bytes | None]]:
        """Paths and candidate bodies of publications not checked before."""
        result: list[tuple[str, bytes | None]] = []
        with _connect(self.paths.control_db) as connection:
            rows = connection.execute(
                "SELECT batch_id,request_json FROM workspace_batches "
                "WHERE state='published'"
            ).fetchall()
        for batch_id, request in rows:
            if batch_id in seen:
                continue
            seen.add(batch_id)
            for entry in json.loads(request).get("files", []):
                digest = entry.get("content_hash")
                body = None
                if digest:
                    candidate = self.paths.candidate_dir / digest
                    body = candidate.read_bytes() if candidate.is_file() else None
                result.append((str(entry["relative_path"]), body))
        return result

    def restart(self) -> None:
        """Cleanly restart the daemon so updated config.toml takes effect."""
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.start()

    def close(self) -> None:
        try:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        finally:
            self.log.close()


def build_soak_config(
    *,
    watchers: bool,
    isolated_process: bool,
    claim_free_first_registration: bool,
) -> str:
    """Build valid config.toml contents with at most one [workspace] section."""
    lines: list[str] = []
    workspace_lines: list[str] = []
    if watchers:
        workspace_lines.append('watchers = "auto"')
    if claim_free_first_registration:
        workspace_lines.append("claim_free_first_registration = true")
    if workspace_lines:
        lines.append("[workspace]")
        lines.extend(workspace_lines)
    if isolated_process:
        lines.append("[agent]")
        lines.append('commands = "allow"')
    return "\n".join(lines) + ("\n" if lines else "")


def write_profile_config(
    root: Path, profile: str, env: Mapping[str, str], config: str
) -> None:
    paths = AppPaths.resolve(profile, environ=env, home=root / "home")
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    if config:
        paths.config_file.write_text(config)
    elif paths.config_file.exists():
        paths.config_file.unlink()


class Cluster(Daemon):
    def __init__(
        self,
        root: Path,
        bounds: Bounds,
        *,
        lane_list: Sequence[Lane] = (),
        harness: Mapping[str, Any] | None = None,
        config: str = "",
    ) -> None:
        self.bounds = bounds
        lane_list = list(lane_list) or [
            Lane("shared", "legacy", "shared"),
            Lane("isolated", "legacy", "isolated"),
        ]
        self.repository = root / "repository"
        self.repositories = {"legacy": self.repository}
        if any(lane.checkout == "workspace" for lane in lane_list):
            self.repositories["workspace"] = root / "repository-workspace"
        for name, path in self.repositories.items():
            make_repository(
                path, [lane.name for lane in lane_list if lane.checkout == name]
            )
        (root / "signals").mkdir()
        (root / "harness.json").write_text(json.dumps(dict(harness or {})))
        env = {
            **os.environ,
            "LOUPE_SOAK_ROOT": str(root),
            "LLM_COORD_CONFIG_HOME": str(root / "config"),
            "LLM_COORD_DATA_HOME": str(root / "data"),
            "LLM_COORD_STATE_HOME": str(root / "state"),
            "LLM_COORD_RUNTIME_DIR": str(root / "run"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        (root / "frozen-soak.py").write_bytes(Path(__file__).read_bytes())
        if config:
            write_profile_config(root, MAIN_PROFILE, env, config)
        self.samples: list[dict[str, float | int]] = []
        super().__init__(root, MAIN_PROFILE, env)
        try:
            for path in self.repositories.values():
                self.rpc("repo.add", path=str(path))
        except BaseException:
            self.close()
            raise

    def invariants(
        self,
        expected: Mapping[str, str | None] | Mapping[Path, Mapping[str, str | None]],
        *,
        final: bool = False,
    ) -> None:
        if all(isinstance(key, Path) for key in expected):
            for repository, repo_files in expected.items():
                verify_files(repository, repo_files)  # type: ignore[arg-type]
        else:
            verify_files(self.repository, expected)  # type: ignore[arg-type]
        check_journals(self.paths.control_db)
        if final:
            with _connect(self.paths.control_db) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM workspaces "
                    "WHERE mode='isolated' AND state='active'"
                ).fetchone()[0]
            if count:
                raise InvariantFailure(f"active private workspaces left over: {count}")
        for marker_path in (self.root / "physical-authority").rglob("marker.json"):
            if json.loads(marker_path.read_text())["state"] != "clean":
                raise InvariantFailure("ownership marker is not clean")
        if final:
            for repository in self.repositories.values():
                if (
                    len(
                        git(repository, "worktree", "list", "--porcelain").split(
                            "worktree "
                        )
                    )
                    != 2
                ):
                    raise InvariantFailure("a private linked worktree remains")
            for name in (
                "worktrees",
                "check-worktrees",
                "runtime",
            ):
                directory = self.paths.data_dir / name
                if directory.exists() and any(
                    path.is_file() for path in directory.rglob("*")
                ):
                    raise InvariantFailure(f"private runtime files remain in {name}")
            # Closed workspaces can retain source-only recovery evidence. That
            # is distinct from a live private tree or a copied runtime value.
            private_root = self.paths.data_dir / "isolated-worktrees"
            for child in private_root.iterdir() if private_root.exists() else ():
                child_files = [path for path in child.rglob("*") if path.is_file()]
                if not child.name.startswith(".recovery-") and child_files:
                    raise InvariantFailure(
                        "private worktree or runtime generation remains"
                    )
                if child.name.startswith(".recovery-"):
                    owner = json.loads((child / "owner.json").read_text())
                    for relative in owner["private_paths"]:
                        if (child / "files" / relative).exists():
                            raise InvariantFailure(
                                "private runtime remains in recovery archive"
                            )
                    for path in child_files:
                        body = path.read_bytes()
                        if b"private-soak-runtime-value" in body:
                            raise InvariantFailure(
                                "private runtime value remains in recovery archive"
                            )
                        if BUILD_MARKER.encode() in body:
                            raise InvariantFailure(
                                "build output remains in recovery archive"
                            )

    def sample(self) -> dict[str, float | int]:
        sample: dict[str, float | int] = {
            "database_bytes": sum(
                path.stat().st_size for path in self.paths.data_dir.glob("*.sqlite3*")
            ),
            "candidate_bytes": sum(
                path.stat().st_size
                for path in self.paths.candidate_dir.rglob("*")
                if path.is_file()
            ),
            **self.process_metrics(),
            "rpc_p99_ms": percentile(self.latencies, 0.99),
        }
        check_bounds(sample, self.bounds)
        self.samples.append(sample)
        return sample

    def private_build_output(self, nonce: str) -> bool:
        root = self.paths.data_dir / "isolated-worktrees"
        return any(
            path.read_text() == nonce
            for path in root.glob("*/build/output.txt")
            if path.is_file()
        )


class OutsideEditor:
    """Edits an unrelated source file every 0.7 seconds; can pause for handoffs."""

    def __init__(self, repositories: Sequence[Path], stop: threading.Event) -> None:
        self.repositories = list(repositories)
        self.stop = stop
        self.errors: list[str] = []
        self._lock = threading.Lock()
        self._paused = False
        self.thread = threading.Thread(
            target=self._run, name="soak-outside-editor", daemon=True
        )

    def _run(self) -> None:
        number = 0
        while not self.stop.wait(0.7):
            with self._lock:
                if self._paused:
                    continue
                try:
                    number += 1
                    for repository in self.repositories:
                        (repository / "outside.txt").write_text(f"outside-{number}\n")
                except OSError as exc:
                    self.errors.append(str(exc))
                    return

    def pause(self) -> None:
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._paused = False


@dataclass
class Counters:
    regime_checks: int = 0
    watch_bursts: int = 0
    watch_edits: int = 0
    watch_reported: int = 0
    watch_unhealthy_skips: int = 0
    watch_unverified_reads: int = 0
    watch_report_seconds_max: float = 0.0
    build_outputs: int = 0
    build_publications_checked: int = 0
    idle_releases: int = 0
    idle_release_seconds_max: float = 0.0
    takeovers: int = 0
    handbacks: int = 0
    handoff_notices: int = 0
    peer_publications: int = 0
    first_registration_oneshots: int = 0
    clock_gaps: list[dict[str, Any]] = field(default_factory=list)


class Soak:
    """One run's mutable state, so each pressure is a small reviewable step."""

    def __init__(self, options: argparse.Namespace, root: Path, bounds: Bounds) -> None:
        self.options = options
        self.root = root
        self.bounds = bounds
        self.lanes = lanes(options)
        self.rng = random.Random(options.seed)
        self.counters = Counters()
        self.expected: dict[Path, dict[str, str | None]] = {}
        self.credentials: dict[str, dict[str, str]] = {}
        self.regimes: dict[str, dict[str, Any]] = {}
        self.published_seen: set[str] = set()
        self.peer_published_seen: set[str] = set()
        self.pending_releases: set[str] = set()
        self.peer: Daemon | None = None
        self.peer_credentials: dict[str, dict[str, str]] = {}
        self.stop = threading.Event()
        config = build_soak_config(
            watchers=bool(options.watchers),
            isolated_process=bool(options.isolated_process),
            claim_free_first_registration=False,
        )
        harness: dict[str, Any] = {
            "idle_release_seconds": options.idle_release_seconds,
            "watch_health": bool(options.watchers),
            "drop_watch_prefix": (
                "watched/" if options.inject_missed_watch_event else None
            ),
        }
        self.cluster = Cluster(
            root, bounds, lane_list=self.lanes, harness=harness, config=config
        )
        self.editor = OutsideEditor(list(self.cluster.repositories.values()), self.stop)

    @property
    def idle_seconds(self) -> float:
        return float(self.options.idle_release_seconds or 30.0)

    def repository(self, lane: Lane) -> Path:
        return self.cluster.repositories[lane.checkout]

    def _open_lane_session(self, lane: Lane) -> None:
        cluster = self.cluster
        files = self.expected.setdefault(self.repository(lane), {})
        if not self.options.growing_paths:
            files[f"docs/{lane.name}.txt"] = f"base {lane.name}\n"
        secret = "disposable-" + lane.name
        creds = {"session_id": "session-" + lane.name, "resume_secret": secret}
        opened = cluster.rpc(
            "session.open",
            path=str(self.repository(lane)),
            session_id=creds["session_id"],
            resume_token_hash=hashlib.sha256(secret.encode()).hexdigest(),
            provider=SoakProvider.name,
            model=lane.mode,
            workspace=lane.mode,
            **({"approved_runtime_files": [".env"]} if lane.mode == "isolated" else {}),
        )
        cluster.rpc("session.ack", **creds, sequence=opened["bootstrap_sequence"])
        self.credentials[lane.name] = creds

    def setup(self) -> None:
        cluster = self.cluster
        if "workspace" in cluster.repositories:
            self.cutover(cluster.repositories["workspace"], "soak-cutover")
        # Open the long-lived conversations before the outside writer starts.
        # Opening a new private checkout deliberately requires a stable creation
        # snapshot; this workload measures concurrent use of open conversations.
        for lane in self.lanes:
            if lane.checkout != "first_registration":
                self._open_lane_session(lane)
        if self.options.ownership_loss:
            self.peer = Daemon(self.root, PEER_PROFILE, cluster.env)
            for repository in cluster.repositories.values():
                self.peer.rpc("repo.add", path=str(repository))
        if self.options.first_registration_checkout:
            # Verify legacy and cutover checkouts kept their authentic regimes
            # with claim_free_first_registration = false before enabling it.
            legacy_reg = self.observed_regime(cluster.repositories["legacy"])
            if legacy_reg["regime"] != "legacy" or legacy_reg["marker_version"] != 1:
                raise InvariantFailure(f"legacy checkout started {legacy_reg}")
            if "workspace" in cluster.repositories:
                ws_reg = self.observed_regime(cluster.repositories["workspace"])
                if (
                    ws_reg["regime"],
                    ws_reg["regime_origin"],
                    ws_reg["marker_version"],
                ) != ("workspace", "cutover", 2):
                    raise InvariantFailure(f"cutover checkout is {ws_reg}")
            enabled_config = build_soak_config(
                watchers=bool(self.options.watchers),
                isolated_process=bool(self.options.isolated_process),
                claim_free_first_registration=True,
            )
            write_profile_config(self.root, MAIN_PROFILE, cluster.env, enabled_config)
            cluster.restart()
            for creds in self.credentials.values():
                cluster.rpc("session.resume", **creds)
            if self.peer is not None:
                self.peer.restart()
            first_reg_repo = self.root / "repository-first-registration"
            make_repository(
                first_reg_repo,
                [
                    lane.name
                    for lane in self.lanes
                    if lane.checkout == "first_registration"
                ],
            )
            cluster.repositories["first_registration"] = first_reg_repo
            self.editor.repositories.append(first_reg_repo)
            cluster.rpc("repo.add", path=str(first_reg_repo))
            if self.peer is not None:
                self.peer.rpc("repo.add", path=str(first_reg_repo))
            for lane in self.lanes:
                if lane.checkout == "first_registration":
                    self._open_lane_session(lane)
        for name, repository in cluster.repositories.items():
            self.regimes[name] = self.observed_regime(repository)
        if self.regimes["legacy"]["regime"] != "legacy":
            raise InvariantFailure(f"legacy checkout started {self.regimes['legacy']}")
        if "workspace" in self.regimes and (
            self.regimes["workspace"]["regime"],
            self.regimes["workspace"]["regime_origin"],
        ) != ("workspace", "cutover"):
            raise InvariantFailure(f"cutover checkout is {self.regimes['workspace']}")
        if "first_registration" in self.regimes:
            fr = self.regimes["first_registration"]
            first_reg_id = fr.get("first_registration_id")
            if (
                fr.get("regime") != "workspace"
                or fr.get("regime_origin") != "first_registration"
                or fr.get("marker_version") != 3
                or not isinstance(first_reg_id, str)
                or not first_reg_id
                or fr.get("provenance_origin") != "first_registration"
                or fr.get("db_provenance_origin") != "first_registration"
                or fr.get("provenance_first_registration_id") != first_reg_id
                or fr.get("db_provenance_first_registration_id") != first_reg_id
            ):
                raise InvariantFailure(f"first_registration checkout is {fr}")
            self.check_first_registration_claims()
        self.editor.thread.start()

    def cutover(self, repository: Path, intent: str) -> None:
        plan = self.cluster.rpc("workspace.cutover.plan", path=str(repository))
        if not plan.get("ready"):
            raise InvariantFailure(f"cutover plan not ready: {plan.get('blockers')}")
        self.cluster.rpc(
            "workspace.cutover.apply",
            path=str(repository),
            checkpoint=plan["checkpoint"],
            intent_id=intent,
            dispositions={},
        )

    def observed_regime(
        self, repository: Path, name: str | None = None
    ) -> dict[str, Any]:
        """Regime evidence from the daemon's marker view and durable provenance."""
        label = name or repository.name
        try:
            status = self.cluster.authority(repository)
        except LlmCoordError as exc:
            raise InvariantFailure(
                f"regime or origin changed unexpectedly for {label}: {exc}"
            ) from exc
        physical_key = status.get("physical_key")
        if not isinstance(physical_key, str) or not physical_key:
            raise InvariantFailure(
                f"regime or origin changed unexpectedly for {label}: {status}"
            )
        marker_file = (
            self.root
            / "physical-authority"
            / "v1"
            / "checkouts"
            / physical_key
            / "marker.json"
        )
        marker = json.loads(marker_file.read_text()) if marker_file.exists() else {}
        marker_ver = marker.get("version")
        if marker_ver == 1:
            marker_origin: str | None = "legacy"
        elif marker_ver == 2:
            marker_origin = "cutover"
        elif marker_ver == 3:
            marker_origin = marker.get("regime_origin")
        else:
            marker_origin = None
        provenance_file = (
            self.root
            / "physical-authority"
            / "v1"
            / "provenance"
            / f"{physical_key}.json"
        )
        provenance = (
            json.loads(provenance_file.read_text()) if provenance_file.exists() else {}
        )
        with _connect(self.cluster.paths.control_db) as connection:
            db_row = connection.execute(
                "SELECT regime, regime_origin, regime_generation, marker_version, "
                "first_registration_id FROM checkout_registration_provenance "
                "WHERE physical_key=?",
                (physical_key,),
            ).fetchone()
        return {
            "regime": status.get("regime"),
            "regime_origin": status.get("regime_origin"),
            "generation": status.get("generation"),
            "execution_contract": status.get("execution_contract"),
            "first_registration_id": status.get("first_registration_id"),
            "marker_version": marker_ver,
            "marker_origin": marker_origin,
            "marker_first_registration_id": marker.get("first_registration_id"),
            "provenance_regime": provenance.get("regime"),
            "provenance_origin": provenance.get("regime_origin"),
            "provenance_generation": provenance.get("regime_generation"),
            "provenance_marker_version": provenance.get("marker_version"),
            "provenance_first_registration_id": provenance.get("first_registration_id"),
            "db_provenance_regime": db_row[0] if db_row else None,
            "db_provenance_origin": db_row[1] if db_row else None,
            "db_provenance_generation": db_row[2] if db_row else None,
            "db_provenance_marker_version": db_row[3] if db_row else None,
            "db_provenance_first_registration_id": db_row[4] if db_row else None,
        }

    def check_first_registration_claims(self) -> None:
        if "first_registration" not in self.cluster.repositories:
            return
        repository = self.cluster.repositories["first_registration"]
        if self.cluster.rpc("claim.list", path=str(repository)):
            raise InvariantFailure(
                "legacy claim returned for first_registration checkout"
            )
        for daemon in (self.cluster, self.peer):
            if daemon is None:
                continue
            with _connect(daemon.paths.control_db) as connection:
                count = connection.execute(
                    "SELECT count(*) FROM claims cl "
                    "JOIN checkouts ch ON ch.repo_key = cl.repo_key "
                    "WHERE ch.canonical_path = ?",
                    (str(repository),),
                ).fetchone()[0]
            if count:
                raise InvariantFailure(
                    f"legacy claim row recorded in {daemon.profile} for "
                    f"first_registration checkout: {count}"
                )

    def check_regimes(self) -> None:
        for name, repository in self.cluster.repositories.items():
            check_regime(
                name, self.regimes[name], self.observed_regime(repository, name=name)
            )
            self.counters.regime_checks += 1
        self.check_first_registration_claims()

    def check_first_registration_final(self) -> None:
        if "first_registration" not in self.cluster.repositories:
            return
        repository = self.cluster.repositories["first_registration"]
        status = self.cluster.authority(repository)
        physical_key = str(status["physical_key"])
        marker_file = (
            self.root
            / "physical-authority"
            / "v1"
            / "checkouts"
            / physical_key
            / "marker.json"
        )
        marker = json.loads(marker_file.read_text())
        expected = self.regimes["first_registration"]
        if (
            marker.get("version") != 3
            or marker.get("state") != "clean"
            or marker.get("regime") != "workspace"
            or marker.get("regime_origin") != "first_registration"
            or marker.get("first_registration_id") != expected["first_registration_id"]
        ):
            raise InvariantFailure(
                f"first_registration v3 marker invalid at end of run: {marker}"
            )
        self.check_regimes()

    def _inject_first_registration_fallback(self) -> None:
        """Negative control: downgrade the first_registration marker & provenance."""
        self.editor.pause()
        try:
            repository = self.cluster.repositories["first_registration"]
            physical_key = str(self.cluster.authority(repository)["physical_key"])
            marker_file = (
                self.root
                / "physical-authority"
                / "v1"
                / "checkouts"
                / physical_key
                / "marker.json"
            )
            marker = json.loads(marker_file.read_text())
            downgraded_marker = {
                "version": 1,
                "physical_key": marker["physical_key"],
                "binding": marker["binding"],
                "generation": marker["generation"],
                "state": marker["state"],
                "execution_contract": "claim_backed_v1",
                "owner_profile": marker["owner_profile"],
                "database_instance_id": marker["database_instance_id"],
                "daemon_boot": marker["daemon_boot"],
                "checkout_id": marker.get("checkout_id"),
                "journal_id": marker.get("journal_id"),
                "journal_kind": marker.get("journal_kind"),
            }
            private_write(marker_file, downgraded_marker)
            provenance_file = (
                self.root
                / "physical-authority"
                / "v1"
                / "provenance"
                / f"{physical_key}.json"
            )
            provenance = json.loads(provenance_file.read_text())
            provenance["regime"] = "legacy"
            provenance["regime_origin"] = "legacy"
            provenance["regime_generation"] = 0
            provenance["marker_version"] = 1
            provenance["first_registration_id"] = None
            private_write(provenance_file, provenance)
        finally:
            self.editor.resume()

    def ensure_owned(self) -> None:
        """Cleanly reacquire any checkout that idle-released (e.g. after sleep)."""
        cluster = self.cluster
        unowned = [
            name
            for name, repository in cluster.repositories.items()
            if cluster.authority(repository).get("state") == "observed_only"
        ]
        if not unowned:
            return
        self.editor.pause()
        try:
            for name in unowned:
                lane = next(
                    item
                    for item in self.lanes
                    if item.checkout == name and item.mode == "shared"
                )
                creds = self.credentials[lane.name]
                repository = cluster.repositories[name]

                def acquired(
                    session: Mapping[str, str] = creds, repo: Path = repository
                ) -> bool:
                    try:
                        cluster.rpc(
                            "workspace.read_file",
                            **session,
                            relative_path="docs/base.txt",
                        )
                    except LlmCoordError:
                        return False
                    return cluster.authority(repo).get("state") == "owned"

                wait(acquired, 30, what=f"reacquire {name}")
        finally:
            self.editor.resume()

    def run_cycle(self, completed: int, last_restart: float) -> float:
        cluster, options = self.cluster, self.options
        self.ensure_owned()
        sessions: list[Work] = []
        for lane in self.lanes:
            label = f"cycle-{completed}-{lane.name}"
            creds = self.credentials[lane.name]
            held = (completed + (lane.mode == "isolated")) % 2 == 0
            relative = (
                f"docs/{label}.txt"
                if options.growing_paths
                else f"docs/{lane.name}.txt"
            )
            content = (
                f"published seed {options.seed} cycle {completed} {lane.name} "
                f"nonce {self.rng.randrange(1 << 32)}\n"
            )
            request: dict[str, Any] = {
                "label": label,
                "path": relative,
                "content": content,
            }
            nonce = None
            if lane.process:
                nonce = f"{BUILD_MARKER}{completed}-{self.rng.randrange(1 << 64):016x}"
                request["process"] = {
                    "nonce": nonce,
                    "leak": bool(options.inject_build_leak),
                    "argv": [
                        "/bin/sh",
                        "-c",
                        'mkdir -p build/obj && printf %s "$1" > build/output.txt'
                        ' && printf %s "$1" > build/obj/artifact.o',
                        "soak-build",
                        nonce,
                    ],
                }
            cluster.rpc("session.set_mode", **creds, mode="normal" if held else "auto")
            cluster.rpc(
                "task.run",
                **creds,
                path=str(self.repository(lane)),
                task_id=label,
                scopes=["docs/"],
                title="SOAK " + json.dumps(request),
            )
            self.pending_releases.add(label)
            files = self.expected.setdefault(self.repository(lane), {})
            sessions.append(
                Work(
                    label,
                    relative,
                    content,
                    files.get(relative),
                    held,
                    lane.name,
                    nonce,
                )
            )
        signals = self.root / "signals"

        def ready_for(label: str) -> Callable[[], bool]:
            def check() -> bool:
                if (signals / (label + ".ready")).exists():
                    return True
                state = cluster.task_state(label)
                if state in {"failed", "cancelled"}:
                    cluster.settled(label, held=False)
                return False

            return check

        def resumed_for(label: str) -> Callable[[], bool]:
            def check() -> bool:
                if (signals / (label + ".ready")).read_text() == str(
                    cluster.process.pid if cluster.process else ""
                ):
                    return True
                state = cluster.task_state(label)
                if state in {"failed", "cancelled"}:
                    cluster.settled(label, held=False)
                return False

            return check

        for work in sessions:
            wait(ready_for(work.label), what=f"{work.label} edit")
        # Ordinary commits and same-tree branch switches run while every
        # model execution holds private edits, never overwriting their paths.
        if completed % 5 == 0:
            for repository in cluster.repositories.values():
                git(repository, "add", "-A")
                git(
                    repository,
                    "commit",
                    "--allow-empty",
                    "-qm",
                    f"outside checkpoint {completed}",
                )
                branch = (
                    "peer"
                    if git(repository, "branch", "--show-current") == "main"
                    else "main"
                )
                git(repository, "branch", "-f", branch, "HEAD")
                git(repository, "switch", "-q", branch)
        if time.monotonic() - last_restart >= options.restart_interval:
            # Clean authority handoff on startup requires source edits to settle.
            self.editor.pause()
            try:
                cluster.crash_restart()
                for creds in self.credentials.values():
                    cluster.rpc("session.resume", **creds)
            finally:
                self.editor.resume()
            last_restart = time.monotonic()
            for work in sessions:
                wait(resumed_for(work.label), what=f"{work.label} resumed edit")
        for work in sessions:
            (signals / (work.label + ".release")).touch()
            self.pending_releases.discard(work.label)
        lane_by_name = {lane.name: lane for lane in self.lanes}
        for work in sessions:
            repository = self.repository(lane_by_name[work.lane])
            files = self.expected[repository]
            cluster.settled(work.label, work.held)
            if work.build_nonce is not None:
                if not cluster.private_build_output(work.build_nonce):
                    raise InvariantFailure(
                        f"{work.label}: build output missing from the private worktree"
                    )
                self.counters.build_outputs += 1
            if not work.held:
                # Reused paths are already in the ledger. Accept the auto
                # publication before checking/applying the held peer.
                if options.isolated_process:
                    self.check_build_output()
                files[work.path] = work.content
                verify_files(repository, files)
        for work in sessions:
            repository = self.repository(lane_by_name[work.lane])
            files = self.expected[repository]
            if work.held:
                result = cluster.rpc("task.apply", task_id=work.label)
                if result["state"] != "published":
                    raise InvariantFailure(f"apply did not publish: {result}")
                if options.isolated_process:
                    self.check_build_output()
                files[work.path] = work.content
            verify_files(repository, files)
            if options.inject_lost_write:
                (repository / work.path).unlink()
                verify_files(repository, files)
            if completed % 3 == 1:
                result = cluster.rpc("task.undo", task_id=work.label)
                if result["state"] != "published":
                    raise InvariantFailure(f"undo did not publish: {result}")
                files[work.path] = work.previous
                verify_files(repository, files)
        if options.first_registration_checkout:
            first_reg_repo = cluster.repositories["first_registration"]
            oneshot_label = f"oneshot-{completed}"
            oneshot_rel = (
                f"docs/{oneshot_label}.txt"
                if options.growing_paths
                else "docs/first-reg-oneshot.txt"
            )
            oneshot_content = (
                f"oneshot seed {options.seed} cycle {completed} "
                f"nonce {self.rng.randrange(1 << 32)}\n"
            )
            cluster.rpc(
                "task.run",
                path=str(first_reg_repo),
                task_id=oneshot_label,
                scopes=["docs/"],
                provider=SoakProvider.name,
                model="one-shot",
                title="SOAK "
                + json.dumps(
                    {
                        "label": oneshot_label,
                        "path": oneshot_rel,
                        "content": oneshot_content,
                    }
                ),
            )
            self.pending_releases.add(oneshot_label)
            wait(ready_for(oneshot_label), what=f"{oneshot_label} edit")
            (signals / (oneshot_label + ".release")).touch()
            self.pending_releases.discard(oneshot_label)
            cluster.settled(oneshot_label, held=False)
            self.expected[first_reg_repo][oneshot_rel] = oneshot_content
            verify_files(first_reg_repo, self.expected[first_reg_repo])

            def oneshot_closed() -> bool:
                with _connect(cluster.paths.control_db) as connection:
                    row = connection.execute(
                        "SELECT s.session_id, s.state FROM tasks t "
                        "JOIN sessions s USING(session_id) WHERE t.task_id=?",
                        (oneshot_label,),
                    ).fetchone()
                return (
                    row is not None
                    and str(row[0]).startswith("oneshot_")
                    and str(row[1]) == "closed"
                )

            wait(oneshot_closed, 30, what=f"one-shot {oneshot_label} session close")
            self.counters.first_registration_oneshots += 1
        if options.isolated_process:
            self.check_build_output()
        if options.watchers:
            self.watch_burst(completed)
        if options.inject_regime_change and completed == 0:
            # Negative control: a real cutover the harness did not plan.
            self.editor.pause()
            try:
                self.cutover(cluster.repository, "soak-unexpected-cutover")
            finally:
                self.editor.resume()
        if options.inject_first_registration_fallback and completed == 0:
            # Negative control: downgrade the first_registration marker & provenance.
            self._inject_first_registration_fallback()
        self.check_regimes()
        return last_restart

    def check_build_output(self) -> None:
        published = self.cluster.published(self.published_seen)
        if self.peer is not None:
            published.extend(self.peer.published(self.peer_published_seen))
        self.counters.build_publications_checked += len(published)
        for index, repository in enumerate(self.cluster.repositories.values()):
            leaks = find_build_leaks(repository, published if index == 0 else ())
            if leaks:
                raise InvariantFailure(
                    "build output reached a publication: " + ", ".join(leaks[:5])
                )

    def watch_health(self) -> dict[str, Any] | None:
        path = self.root / "signals" / f"watch-health-{MAIN_PROFILE}.json"
        try:
            return dict(json.loads(path.read_text()))
        except (OSError, ValueError):
            return None

    def watch_burst(self, completed: int) -> None:
        """Outside edits to files a session read are reported to that session."""
        cluster = self.cluster
        shared_lanes = [lane for lane in self.lanes if lane.mode == "shared"]
        if not shared_lanes:
            return
        self.ensure_owned()
        bursts: list[tuple[Lane, Path, dict[str, str], list[str]]] = []
        for lane in shared_lanes:
            repository = self.repository(lane)
            session = self.credentials[lane.name]
            chosen = sorted(
                self.rng.sample(
                    [f"watched/w-{n:02}.txt" for n in range(WATCHED_FILES)],
                    min(self.options.watch_burst, WATCHED_FILES),
                )
            )
            for relative in chosen:
                cluster.rpc("workspace.read_file", **session, relative_path=relative)
            bursts.append((lane, repository, session, chosen))

        def all_verified() -> bool:
            with _connect(cluster.paths.control_db) as connection:
                for lane, _repo, _session, paths in bursts:
                    count = connection.execute(
                        "SELECT count(*) FROM workspace_external_observations "
                        "WHERE session_id=? AND identity_json IS NOT NULL AND "
                        f"relative_path IN ({','.join('?' * len(paths))})",
                        ("session-" + lane.name, *paths),
                    ).fetchone()[0]
                    if count != len(paths):
                        return False
            return True

        try:
            # Edit only after a scan verified each read, so the report has
            # to come from a watcher event rather than a first verification.
            wait(all_verified, 30, what="read verification")
        except InvariantFailure:
            self.counters.watch_unverified_reads += len(bursts)
        # Refresh checkout ownership activity so a short test idle timeout
        # does not release a checkout before the 2-second scan reports edits.
        self.ensure_owned()
        for _lane, _repo, session, _paths in bursts:
            cluster.rpc("workspace.read_file", **session, relative_path="docs/base.txt")
        before_by_lane: dict[str, int] = {}
        with _connect(cluster.paths.control_db) as connection:
            for lane, repository, _session, _paths in bursts:
                before_by_lane[lane.name] = connection.execute(
                    "SELECT coalesce(max(e.sequence),0) FROM checkout_events e JOIN "
                    "checkouts c USING(checkout_id) WHERE c.canonical_path=?",
                    (str(repository),),
                ).fetchone()[0]
        started_wall, started = time.time(), time.monotonic()
        for _lane, repository, _session, chosen in bursts:
            for relative in chosen:
                (repository / relative).write_text(
                    f"outside burst seed {self.options.seed} cycle {completed} "
                    f"{relative} nonce {self.rng.randrange(1 << 32)}\n"
                )
            self.counters.watch_bursts += 1
            self.counters.watch_edits += len(chosen)

        def missing_for(
            lane: Lane,
            repository: Path,
            session: Mapping[str, str],
            paths: Sequence[str],
        ) -> set[str]:
            with _connect(cluster.paths.control_db) as connection:
                rows = connection.execute(
                    "SELECT e.payload_json FROM checkout_events e JOIN checkouts c"
                    " USING(checkout_id) WHERE c.canonical_path=? AND "
                    "e.sequence>? AND e.event_type='workspace.external_changed'",
                    (str(repository), before_by_lane[lane.name]),
                ).fetchall()
            found = set()
            for (payload,) in rows:
                data = json.loads(payload)
                if data.get("affected_session_id") == session["session_id"]:
                    found.add(str(data.get("path")))
            return set(paths) - found

        deadline = started + self.options.watch_report_timeout
        pending = {
            lane.name: missing_for(lane, repository, session, chosen)
            for lane, repository, session, chosen in bursts
        }
        while any(pending.values()) and time.monotonic() < deadline:
            time.sleep(0.1)
            for lane, repository, session, chosen in bursts:
                if pending[lane.name]:
                    pending[lane.name] = missing_for(lane, repository, session, chosen)
        finished = time.monotonic()
        for lane, repository, session, chosen in bursts:
            missing = pending[lane.name]
            if missing:
                if watch_window_healthy(
                    self.watch_health(), repository.resolve(), started_wall
                ):
                    raise InvariantFailure(
                        f"outside edit not reported to {session['session_id']} "
                        f"within {self.options.watch_report_timeout:g}s while "
                        f"watchers were healthy: {sorted(missing)}"
                    )
                self.counters.watch_unhealthy_skips += 1
            else:
                self.counters.watch_reported += len(chosen)
                self.counters.watch_report_seconds_max = max(
                    self.counters.watch_report_seconds_max,
                    finished - started,
                )

    def wait_released(self, daemon: Daemon, repository: Path, bound: float) -> float:
        started = time.monotonic()

        def released() -> bool:
            return daemon.authority(repository).get("state") == "observed_only"

        wait(
            released,
            bound,
            what=f"{daemon.profile} idle release of {repository.name}",
        )
        if repository == self.cluster.repositories.get("first_registration"):
            expected = self.regimes["first_registration"]
            physical_key = str(daemon.authority(repository)["physical_key"])
            marker = json.loads(
                (
                    self.root
                    / "physical-authority"
                    / "v1"
                    / "checkouts"
                    / physical_key
                    / "marker.json"
                ).read_text()
            )
            if (
                marker.get("version") != 3
                or marker.get("state") != "clean"
                or marker.get("regime_origin") != "first_registration"
                or marker.get("first_registration_id")
                != expected["first_registration_id"]
            ):
                raise InvariantFailure(
                    f"first_registration marker dirty or downgraded on release: "
                    f"{marker}"
                )
        return time.monotonic() - started

    def reacquire(self, previous_by_checkout: Mapping[str, str]) -> None:
        """Main regains each checkout and is told about the ownership gap."""
        cluster = self.cluster
        for name, repository in cluster.repositories.items():
            previous_profile = previous_by_checkout[name]
            before = len(cluster.handoffs(repository))
            lane = next(
                lane
                for lane in self.lanes
                if lane.checkout == name and lane.mode == "shared"
            )

            def acquired(
                creds: Mapping[str, str] = self.credentials[lane.name],
                repo: Path = repository,
            ) -> bool:
                try:
                    cluster.rpc(
                        "workspace.read_file", **creds, relative_path="docs/base.txt"
                    )
                except LlmCoordError:
                    return False
                return cluster.authority(repo).get("state") == "owned"

            wait(acquired, self.idle_seconds + 30, what=f"reacquire {name}")
            notices = cluster.handoffs(repository)[before:]
            if not any(
                notice.get("history_gap")
                and notice.get("previous_profile") == previous_profile
                for notice in notices
            ):
                raise InvariantFailure(
                    f"ownership gap after {previous_profile} was not reported "
                    f"for {name}: {notices}"
                )
            self.counters.handoff_notices += 1
        self.check_regimes()

    def idle_release(self) -> None:
        """Every checkout's clean owner releases after it goes idle."""
        self.editor.pause()
        try:
            for repository in self.cluster.repositories.values():
                elapsed = self.wait_released(
                    self.cluster, repository, self.idle_seconds + 60
                )
                self.counters.idle_release_seconds_max = max(
                    self.counters.idle_release_seconds_max, elapsed
                )
            self.counters.idle_releases += 1
            self.reacquire({name: MAIN_PROFILE for name in self.cluster.repositories})
        finally:
            self.editor.resume()

    def takeover(self, number: int) -> None:
        """A second profile takes a checkout over, publishes, and hands it back."""
        assert self.peer is not None
        peer, cluster = self.peer, self.cluster
        names = sorted(cluster.repositories)
        name = names[number % len(names)]
        repository = cluster.repositories[name]
        self.editor.pause()
        try:
            for each in cluster.repositories.values():
                self.wait_released(cluster, each, self.idle_seconds + 60)

            def acquire() -> Any:
                try:
                    if name not in self.peer_credentials:
                        secret = f"disposable-peer-{name}"
                        opened = peer.rpc(
                            "session.open",
                            path=str(repository),
                            session_id=f"peer-{name}",
                            resume_token_hash=hashlib.sha256(
                                secret.encode()
                            ).hexdigest(),
                            provider=SoakProvider.name,
                            model="peer",
                            workspace="shared",
                        )
                        made = {"session_id": f"peer-{name}", "resume_secret": secret}
                        peer.rpc(
                            "session.ack", **made, sequence=opened["bootstrap_sequence"]
                        )
                        self.peer_credentials[name] = made
                    peer.rpc(
                        "session.set_mode",
                        **self.peer_credentials[name],
                        mode="auto",
                    )
                except LlmCoordError:
                    return False
                return True

            wait(acquire, 60, what=f"{PEER_PROFILE} takeover of {name}")
            label = f"peer-{number}-{name}"
            content = (
                f"peer seed {self.options.seed} takeover {number} "
                f"nonce {self.rng.randrange(1 << 32)}\n"
            )
            peer.rpc(
                "task.run",
                **self.peer_credentials[name],
                path=str(repository),
                task_id=label,
                scopes=["docs/"],
                title="SOAK "
                + json.dumps(
                    {"label": label, "path": "docs/peer.txt", "content": content}
                ),
            )
            self.pending_releases.add(label)
            signals = self.root / "signals"
            wait(lambda: (signals / (label + ".ready")).exists(), what=f"{label} edit")
            if peer.authority(repository).get("state") != "owned":
                raise InvariantFailure(f"{PEER_PROFILE} did not own {name}")
            self.counters.takeovers += 1
            if not self.options.inject_ownership_hold:
                (signals / (label + ".release")).touch()
                self.pending_releases.discard(label)
                peer.settled(label, held=False)
                self.expected[repository]["docs/peer.txt"] = content
                verify_files(repository, self.expected[repository])
                self.counters.peer_publications += 1
            # Negative control: a held peer task keeps its pin, never handing back.
            handback_bound = self.idle_seconds + (
                min(20.0, max(5.0, self.idle_seconds))
                if self.options.inject_ownership_hold
                else 30.0
            )
            try:
                self.wait_released(peer, repository, handback_bound)
            except InvariantFailure as exc:
                raise InvariantFailure(
                    f"ownership was not handed back by {PEER_PROFILE}: {exc}"
                ) from exc
            self.counters.handbacks += 1
            check_journals(peer.paths.control_db)
            self.reacquire(
                {
                    checkout: PEER_PROFILE if checkout == name else MAIN_PROFILE
                    for checkout in cluster.repositories
                }
            )
        finally:
            self.editor.resume()

    def ownership(self, completed: int) -> None:
        if not self.options.ownership_loss:
            return
        if (
            completed % self.options.takeover_every == 0
            or self.options.inject_ownership_hold
        ):
            self.takeover(max(0, completed // self.options.takeover_every - 1))
        elif completed % self.options.idle_every == 0:
            self.idle_release()

    def close_sessions(self) -> None:
        for creds in self.credentials.values():
            self.cluster.rpc("session.close", **creds)
        if self.peer is not None:
            for creds in self.peer_credentials.values():
                self.peer.rpc("session.close", **creds)
            check_journals(self.peer.paths.control_db)

    def release_all(self) -> None:
        for label in self.pending_releases:
            (self.root / "signals" / (label + ".release")).touch()


def append_jsonl(path: Path, entry: Mapping[str, Any]) -> None:
    with path.open("a") as output:
        output.write(json.dumps(entry, sort_keys=True) + "\n")


def run(options: argparse.Namespace) -> dict[str, Any]:
    options = normalize(options)
    root = Path(
        tempfile.mkdtemp(
            prefix="loupe-soak-",
            dir="/private/tmp" if sys.platform == "darwin" else None,
        )
    ).resolve()
    os.chmod(root, 0o700)
    bounds = Bounds()
    started = time.monotonic()
    started_wall = datetime.now(UTC)
    samples_path = options.samples or options.output.with_suffix(".samples.jsonl")
    harness_files = sorted(Path(__file__).resolve().parent.glob("soak*.py"))
    record: dict[str, Any] = {
        "seed": options.seed,
        "requested_seconds": options.duration,
        "max_cycles": options.max_cycles,
        "workload": "growing_paths" if options.growing_paths else "bounded_paths",
        "lanes": [lane.name for lane in lanes(options)],
        "pressures": {
            "cutover_checkout": bool(options.cutover_checkout),
            "first_registration": bool(options.first_registration_checkout),
            "watchers": bool(options.watchers),
            "isolated_process": bool(options.isolated_process),
            "ownership_loss": bool(options.ownership_loss),
        },
        "injected": sorted(
            name
            for name in (
                "inject_lost_write",
                "inject_regime_change",
                "inject_first_registration_fallback",
                "inject_missed_watch_event",
                "inject_build_leak",
                "inject_ownership_hold",
            )
            if getattr(options, name)
        ),
        "intervals": {
            "restart_seconds": options.restart_interval,
            "cycle_seconds": options.cycle_interval,
            "idle_every_cycles": options.idle_every,
            "takeover_every_cycles": options.takeover_every,
            "idle_release_seconds": options.idle_release_seconds or 30.0,
            "watch_burst": options.watch_burst,
            "watch_report_timeout_seconds": options.watch_report_timeout,
        },
        "argv": sys.argv[1:],
        "bounds": asdict(bounds),
        "status": "failed",
        "root": str(root),
        "samples_file": str(samples_path),
        "started_at": started_wall.isoformat(),
        "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "harness_files_sha256": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in harness_files
        },
        "source_sha256": {
            str(path.relative_to(Path(__file__).resolve().parents[1])): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in sorted(
                (Path(__file__).resolve().parents[1] / "src/llm_cli").rglob("*.py")
            )
        },
        "python": sys.version,
        "platform": sys.platform,
    }
    power = options.power_log == "auto" and sys.platform == "darwin"
    if power:
        record["power_at_start"] = power_snapshot()
    soak: Soak | None = None
    completed = 0
    try:
        if (
            options.require_ac_power
            and sys.platform == "darwin"
            and record.get("power_at_start", {}).get("power_source") != "AC Power"
        ):
            raise InvariantFailure("the Mac is not drawing AC power")
        samples_path.parent.mkdir(parents=True, exist_ok=True)
        samples_path.write_text("")
        soak = Soak(options, root, bounds)
        cluster = soak.cluster
        soak.setup()
        last_restart = started
        last_wall, last_mono = time.time(), time.monotonic()
        while (time.monotonic() - started < options.duration or completed == 0) and (
            options.max_cycles is None or completed < options.max_cycles
        ):
            before = time.monotonic()
            last_restart = soak.run_cycle(completed, last_restart)
            completed += 1
            cluster.invariants(soak.expected)
            soak.ownership(completed)
            sample = cluster.sample()
            if soak.editor.errors:
                raise InvariantFailure(
                    "outside edit worker failed: " + soak.editor.errors[0]
                )
            wall, mono = time.time(), time.monotonic()
            # macOS pauses the monotonic clock during sleep; a wall-clock gap
            # beyond the cycle's monotonic time is a sleep, not a stall.
            if (wall - last_wall) - (mono - last_mono) > 5:
                soak.counters.clock_gaps.append(
                    {
                        "cycle": completed,
                        "at": datetime.now(UTC).isoformat(),
                        "wall_gap_seconds": round(
                            (wall - last_wall) - (mono - last_mono), 1
                        ),
                    }
                )
            last_wall, last_mono = wall, mono
            append_jsonl(
                samples_path,
                {
                    "cycle": completed,
                    "elapsed_seconds": round(mono - started, 2),
                    "cycle_seconds": round(mono - before, 2),
                    "wall_time": datetime.now(UTC).isoformat(),
                    "restarts": cluster.restarts,
                    **sample,
                },
            )
            record.update(
                cycles=completed,
                restarts=cluster.restarts,
                elapsed_seconds=time.monotonic() - started,
                counters=asdict(soak.counters),
            )
            options.output.parent.mkdir(parents=True, exist_ok=True)
            options.output.write_text(
                json.dumps({**record, "status": "running"}, indent=2) + "\n"
            )
            print(
                json.dumps(
                    {
                        "cycle": completed,
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                        "restarts": cluster.restarts,
                    }
                ),
                flush=True,
            )
            soak.stop.wait(
                max(
                    0,
                    min(
                        options.cycle_interval - (time.monotonic() - before),
                        options.duration - (time.monotonic() - started),
                    ),
                )
            )
        soak.stop.set()
        soak.editor.thread.join(timeout=5)
        if options.isolated_process:
            soak.check_build_output()
        soak.check_regimes()
        soak.close_sessions()
        cluster.invariants(soak.expected, final=True)
        soak.check_first_registration_final()
        final_sample = cluster.sample()
        append_jsonl(
            samples_path,
            {
                "cycle": completed,
                "final": True,
                "elapsed_seconds": round(time.monotonic() - started, 2),
                "wall_time": datetime.now(UTC).isoformat(),
                "restarts": cluster.restarts,
                **final_sample,
            },
        )
        record["accepted_paths"] = sum(len(files) for files in soak.expected.values())
        record["final_accepted_hashes"] = {
            f"{repository.name}/{path}": hashlib.sha256(content.encode()).hexdigest()
            if content is not None
            else None
            for repository, files in soak.expected.items()
            for path, content in files.items()
        }
        record["status"] = "passed"
    except Exception as exc:
        record["failure"] = f"{type(exc).__name__}: {exc}"
    finally:
        if soak is not None:
            soak.stop.set()
            soak.release_all()
            if soak.editor.thread.is_alive():
                soak.editor.thread.join(timeout=5)
            cluster = soak.cluster
            try:
                record.update(
                    restarts=cluster.restarts,
                    counters=asdict(soak.counters),
                    regimes=soak.regimes,
                    samples=cluster.samples,
                    rpc_latency_ms={
                        "count": len(cluster.latencies),
                        "p50": percentile(cluster.latencies, 0.5),
                        "p95": percentile(cluster.latencies, 0.95),
                        "p99": percentile(cluster.latencies, 0.99),
                        "max": max(cluster.latencies, default=0),
                    },
                )
                if options.watchers:
                    record["watch_health"] = soak.watch_health()
                if soak.peer is not None:
                    with_peer = soak.peer
                    record["peer_rpc_latency_ms"] = {
                        "count": len(with_peer.latencies),
                        "p99": percentile(with_peer.latencies, 0.99),
                        "max": max(with_peer.latencies, default=0),
                    }
            finally:
                try:
                    if soak.peer is not None:
                        soak.peer.close()
                finally:
                    cluster.close()
        finished_wall = datetime.now(UTC)
        record.update(
            cycles=completed,
            elapsed_seconds=time.monotonic() - started,
            wall_seconds=(finished_wall - started_wall).total_seconds(),
            finished_at=finished_wall.isoformat(),
        )
        if options.pmset_log is not None:
            record["power_events"] = parse_pmset_log(
                options.pmset_log.read_text(errors="replace"),
                started_wall,
                finished_wall,
            )
        elif power:
            text = _command("pmset", "-g", "log")
            record["power_events"] = (
                parse_pmset_log(text, started_wall, finished_wall)
                if text is not None
                else "pmset -g log unavailable"
            )
        if record["status"] == "passed" and not options.keep:
            shutil.rmtree(root)
            record["disposable_root_removed"] = not root.exists()
        options.output.parent.mkdir(parents=True, exist_ok=True)
        options.output.write_text(json.dumps(record, indent=2) + "\n")
    return record


def main() -> int:
    if sys.argv[1:2] == ["--_daemon"]:
        daemon_entry(
            Path(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else MAIN_PROFILE
        )
        return 0
    options = parser().parse_args()
    result = run(options)
    print(
        json.dumps(
            {
                key: value
                for key, value in result.items()
                if key not in {"samples", "bounds", "source_sha256"}
            },
            indent=2,
        )
    )
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
