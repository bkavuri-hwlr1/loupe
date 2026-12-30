"""The non-live soak must detect lost writes and exercise real crash recovery."""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def load_script(name: str) -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"loupe_{name}_script", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def soak() -> ModuleType:
    return load_script("soak")


def test_default_duration_and_seed_are_reproducible(soak: ModuleType) -> None:
    args = soak.parser().parse_args([])
    assert args.duration == 1800
    assert args.seed == 20261022
    assert args.restart_interval == 120
    assert not args.inject_lost_write
    assert not args.growing_paths
    assert args.max_cycles is None
    assert soak.parser().parse_args(["--growing-paths"]).growing_paths


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf"])
def test_duration_must_be_finite_and_positive(soak: ModuleType, value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        soak.positive(value)


def test_ledger_detects_later_loss_and_accepts_explicit_undo(
    soak: ModuleType, tmp_path: Path
) -> None:
    target = tmp_path / "published.txt"
    expected = {target.name: "accepted bytes\n"}
    target.write_text(expected[target.name])
    soak.verify_files(tmp_path, expected)
    target.write_text("an outside writer replaced the published change\n")
    with pytest.raises(soak.InvariantFailure, match="published change lost"):
        soak.verify_files(tmp_path, expected)
    target.unlink()
    with pytest.raises(soak.InvariantFailure, match="published change lost"):
        soak.verify_files(tmp_path, expected)
    soak.verify_files(tmp_path, {target.name: None})


@pytest.mark.parametrize("metric", list(asdict(load_script("soak").Bounds())))
def test_every_recorded_resource_limit_is_enforced(
    soak: ModuleType, metric: str
) -> None:
    bounds = soak.Bounds()
    maximum = asdict(bounds)[metric]
    with pytest.raises(soak.InvariantFailure, match=metric):
        soak.check_bounds({**asdict(bounds), metric: maximum + 1}, bounds)


def options(soak: ModuleType, tmp_path: Path, *extra: str) -> Any:
    return soak.parser().parse_args(
        [
            "--duration",
            "0.01",
            "--restart-interval",
            "0.01",
            "--cycle-interval",
            "0.01",
            "--output",
            str(tmp_path / "result.json"),
            *extra,
        ]
    )


def test_scripted_mixed_sessions_survive_kill_and_cleanup(
    soak: ModuleType, tmp_path: Path
) -> None:
    result = soak.run(options(soak, tmp_path))
    assert result["status"] == "passed", result
    assert result["cycles"] == 1
    assert result["restarts"] == 1
    assert result["disposable_root_removed"]
    assert not Path(result["root"]).exists()
    # Every sample contains exactly the declared bound names.
    assert result["samples"]
    assert all(set(sample) == set(result["bounds"]) for sample in result["samples"])
    assert result["rpc_latency_ms"]["count"] > 20


def test_injected_lost_publication_fails_the_real_non_live_soak(
    soak: ModuleType, tmp_path: Path
) -> None:
    result = soak.run(options(soak, tmp_path, "--inject-lost-write"))
    try:
        assert result["status"] == "failed"
        assert "published change lost or corrupted" in result["failure"]
        assert result["restarts"] == 1
        assert result["cycles"] == 0
    finally:
        shutil.rmtree(result["root"])


def test_missing_resource_measurement_fails_closed(soak: ModuleType) -> None:
    bounds = soak.Bounds()
    sample = asdict(bounds)
    del sample["open_files"]
    with pytest.raises(soak.InvariantFailure, match="metric missing: open_files"):
        soak.check_bounds(sample, bounds)


def test_scan_scale_measures_actual_scanners_without_a_provider_request() -> None:
    import asyncio

    scan = load_script("scan_scale")
    result = asyncio.run(scan.measure(20, 1))
    assert result["outside_observed_paths"] == 20
    assert result["outside_cold"]["result"] == 0
    assert result["outside_one_change"]["result"] == 1
    assert result["isolated_capture_cold"]["result"] == {
        "captured_paths": 20,
        "deferred_paths": 0,
    }
    assert result["isolated"] == {"status": "complete", "scanned_paths": 20}
    assert result["isolated_one_change"]["result"]["applied"] == 1


def test_scan_scale_growth_uses_real_post_admission_source_changes() -> None:
    import asyncio

    scan = load_script("scan_scale")
    result = asyncio.run(scan.measure_growth(20, 1, initial_files=2))
    assert result["status"] == "complete", result
    assert result["growth_steps"] == 1
    assert result["accepted_manifest_paths"] == 20
    assert result["accepted_manifest_entries"] >= 20
    assert result["full_safe_point_warm"]["result"]["applied"] == 0
    assert result["full_safe_point_one_change"]["result"]["applied"] == 1


@pytest.mark.parametrize("value", ["0", "-1"])
def test_max_cycles_must_be_positive(soak: ModuleType, value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        soak.positive_count(value)


@pytest.mark.parametrize("growing", [False, True])
def test_repeated_updates_and_undo_retain_previous_accepted_bytes(
    soak: ModuleType, tmp_path: Path, growing: bool
) -> None:
    args = options(
        soak,
        tmp_path,
        "--keep",
        "--max-cycles",
        "2",
        *(["--growing-paths"] if growing else []),
    )
    args.duration = 60
    result = soak.run(args)
    root = Path(result["root"])
    try:
        assert result["status"] == "passed", result
        assert result["cycles"] == 2 and result["restarts"] == 2
        assert result["workload"] == ("growing_paths" if growing else "bounded_paths")
        data = root / "data/llm-coord/profiles/soak"
        with closing(sqlite3.connect(data / "control.sqlite3")) as connection:
            requests = [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT request_json FROM workspace_batches WHERE state='published'"
                )
            ]
        for mode in ("shared", "isolated"):
            relative = f"docs/{mode}.txt"
            if growing:
                assert not (root / "repository" / f"docs/cycle-1-{mode}.txt").exists()
                assert (
                    f"cycle 0 {mode}"
                    in (root / "repository" / f"docs/cycle-0-{mode}.txt").read_text()
                )
            else:
                # The second accepted update was published, then undo restores
                # cycle zero's accepted content, rather than deleting the file.
                assert f"cycle 0 {mode}" in (root / "repository" / relative).read_text()
                bodies = [
                    (data / "candidates" / entry["content_hash"]).read_text()
                    for request in requests
                    for entry in request["files"]
                    if entry["relative_path"] == relative and entry["content_hash"]
                ]
                assert any(f"cycle 0 {mode}" in body for body in bodies)
                assert any(f"cycle 1 {mode}" in body for body in bodies)
        assert result["accepted_paths"] == (4 if growing else 2)
    finally:
        shutil.rmtree(root)


def test_all_pressures_and_negative_control_requirements(soak: ModuleType) -> None:
    args = soak.normalize(soak.parser().parse_args(["--all-pressures"]))
    assert args.cutover_checkout
    assert args.first_registration_checkout
    assert args.watchers
    assert args.isolated_process
    assert args.ownership_loss
    lane_list = soak.lanes(args)
    assert [
        (lane.name, lane.checkout, lane.mode, lane.process) for lane in lane_list
    ] == [
        ("shared", "legacy", "shared", False),
        ("isolated", "legacy", "isolated", True),
        ("workspace-shared", "workspace", "shared", False),
        ("first-reg-shared", "first_registration", "shared", False),
        ("first-reg-isolated", "first_registration", "isolated", False),
    ]
    for flag in (
        "--inject-first-registration-fallback",
        "--inject-missed-watch-event",
        "--inject-build-leak",
        "--inject-ownership-hold",
    ):
        with pytest.raises(SystemExit):
            soak.normalize(soak.parser().parse_args([flag]))


@pytest.mark.parametrize(
    "field,changed",
    [
        ("regime", "workspace"),
        ("regime_origin", "cutover"),
        ("generation", 2),
        ("execution_contract", "workspace_v1"),
        ("provenance_regime", "workspace"),
        ("provenance_origin", "cutover"),
        ("provenance_generation", 2),
    ],
)
def test_regime_invariant_detects_unexpected_change(
    soak: ModuleType, field: str, changed: Any
) -> None:
    baseline = {
        "regime": "legacy",
        "regime_origin": "legacy",
        "generation": 0,
        "execution_contract": "claim_backed_v1",
        "provenance_regime": "legacy",
        "provenance_origin": "legacy",
        "provenance_generation": 0,
    }
    soak.check_regime("legacy", baseline, dict(baseline))
    mutated = {**baseline, field: changed}
    with pytest.raises(
        soak.InvariantFailure, match=f"regime or origin changed unexpectedly.*{field}"
    ):
        soak.check_regime("legacy", baseline, mutated)


def test_build_leak_detector_catches_paths_and_markers(
    soak: ModuleType, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs/a.txt").write_text("clean source\n")
    assert soak.find_build_leaks(repo, [("docs/a.txt", b"clean source\n")]) == []
    assert soak.find_build_leaks(repo, [("build/output.txt", b"ok")]) == [
        "published build/output.txt"
    ]
    assert soak.find_build_leaks(
        repo, [("docs/a.txt", f"x {soak.BUILD_MARKER}1\n".encode())]
    ) == ["published docs/a.txt"]
    (repo / "docs/leak.txt").write_text(f"leaked {soak.BUILD_MARKER}2\n")
    assert soak.find_build_leaks(repo, []) == ["primary checkout docs/leak.txt"]
    (repo / "docs/leak.txt").unlink()
    (repo / "build").mkdir()
    assert soak.find_build_leaks(repo, []) == ["primary checkout repo/build"]


def test_watch_window_health_requires_native_activity_without_recent_loss(
    soak: ModuleType, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    assert not soak.watch_window_healthy(None, root, 100.0)
    assert not soak.watch_window_healthy({}, root, 100.0)
    assert not soak.watch_window_healthy(
        {str(root): {"narrowed": 0, "full": 0, "last_unhealthy_at": 0.0}}, root, 100.0
    )
    assert not soak.watch_window_healthy(
        {str(root): {"narrowed": 5, "full": 1, "last_unhealthy_at": 100.5}},
        root,
        100.0,
    )
    assert soak.watch_window_healthy(
        {str(root): {"narrowed": 5, "full": 1, "last_unhealthy_at": 50.0}},
        root,
        100.0,
    )


def test_pmset_log_parser_extracts_sleep_wake_events_within_window(
    soak: ModuleType,
) -> None:
    sample_log = "\n".join(
        [
            "2026-12-04 07:00:00 -0800 Sleep    Entering Sleep state ('Idle Sleep')",
            "2026-12-04 08:15:00 -0800 Sleep    Entering Sleep ('Clamshell Sleep')",
            "2026-12-04 08:18:30 -0800 Wake     Wake from Deep Idle [CDNVA]",
            "2026-12-04 08:19:00 -0800 Assertions PID 123(caffeinate) PreventSleep",
            "2026-12-04 08:25:00 -0800 DarkWake DarkWake from Normal Sleep",
            "2026-12-04 12:00:00 -0800 Wake     Outside run window",
        ]
    )
    started = datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    events = soak.parse_pmset_log(sample_log, started, finished)
    assert [event["kind"] for event in events] == ["Sleep", "Wake", "DarkWake"]
    assert events[0]["at"] == "2026-12-04T16:15:00+00:00"
    assert "Clamshell Sleep" in events[0]["detail"]


def test_e5_all_pressures_and_pmset_attachment_pass_end_to_end(
    soak: ModuleType, tmp_path: Path
) -> None:
    from llm_cli.execution.sandbox import available_sandbox

    if available_sandbox() is None:
        pytest.skip("working command sandbox required")
    pmset_file = tmp_path / "pmset.log"
    now_utc = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    pmset_file.write_text(f"{now_utc} Wake     Synthetic wake during test\n")
    args = options(
        soak,
        tmp_path,
        "--all-pressures",
        "--max-cycles",
        "2",
        "--idle-every",
        "1",
        "--takeover-every",
        "2",
        "--idle-release-seconds",
        "8",
        "--watch-burst",
        "3",
        "--watch-report-timeout",
        "30",
        "--pmset-log",
        str(pmset_file),
    )
    args.duration = 600
    result = soak.run(args)
    assert result["status"] == "passed", result
    assert result["cycles"] == 2
    assert result["restarts"] == 2
    assert result["disposable_root_removed"]
    assert not Path(result["root"]).exists()
    assert result["pressures"]["cutover_checkout"]
    assert result["pressures"]["first_registration"]
    assert result["pressures"]["watchers"]
    assert result["pressures"]["isolated_process"]
    assert result["pressures"]["ownership_loss"]
    assert result["regimes"]["legacy"]["regime"] == "legacy"
    assert result["regimes"]["workspace"]["regime"] == "workspace"
    assert result["regimes"]["workspace"]["regime_origin"] == "cutover"
    first_reg = result["regimes"]["first_registration"]
    assert first_reg["regime"] == "workspace"
    assert first_reg["regime_origin"] == "first_registration"
    assert first_reg["marker_version"] == 3
    assert first_reg["first_registration_id"]
    assert first_reg["provenance_origin"] == "first_registration"
    assert first_reg["db_provenance_origin"] == "first_registration"
    counters = result["counters"]
    assert counters["regime_checks"] >= 9
    assert counters["first_registration_oneshots"] == 2
    assert counters["watch_bursts"] == 6
    assert counters["watch_edits"] == 18
    assert counters["watch_reported"] == 18
    assert counters["build_outputs"] == 2
    assert counters["build_publications_checked"] >= 4
    assert counters["idle_releases"] == 1
    assert counters["takeovers"] == 1
    assert counters["handbacks"] == 1
    assert counters["handoff_notices"] >= 6
    assert counters["peer_publications"] == 1
    assert any(event["kind"] == "Wake" for event in result["power_events"])
    samples_lines = [
        json.loads(line)
        for line in Path(result["samples_file"]).read_text().splitlines()
        if line.strip()
    ]
    assert len(samples_lines) == 3
    assert samples_lines[-1]["final"] is True


def test_first_registration_checkout_passes_end_to_end(
    soak: ModuleType, tmp_path: Path
) -> None:
    args = options(
        soak,
        tmp_path,
        "--first-registration-checkout",
        "--max-cycles",
        "2",
    )
    args.duration = 600
    result = soak.run(args)
    assert result["status"] == "passed", result
    assert result["cycles"] == 2
    assert result["restarts"] == 2
    assert result["disposable_root_removed"]
    assert result["pressures"] == {
        "cutover_checkout": False,
        "first_registration": True,
        "watchers": False,
        "isolated_process": False,
        "ownership_loss": False,
    }
    assert result["regimes"]["legacy"]["regime"] == "legacy"
    assert result["regimes"]["legacy"]["marker_version"] == 1
    first_reg = result["regimes"]["first_registration"]
    assert first_reg["regime"] == "workspace"
    assert first_reg["regime_origin"] == "first_registration"
    assert first_reg["marker_version"] == 3
    assert first_reg["first_registration_id"]
    assert first_reg["provenance_origin"] == "first_registration"
    assert first_reg["db_provenance_origin"] == "first_registration"
    assert result["counters"]["first_registration_oneshots"] == 2


def test_injected_regime_change_fails_soak(soak: ModuleType, tmp_path: Path) -> None:
    result = soak.run(
        options(soak, tmp_path, "--cutover-checkout", "--inject-regime-change")
    )
    try:
        assert result["status"] == "failed", result
        assert "regime or origin changed unexpectedly" in result["failure"]
    finally:
        shutil.rmtree(result["root"])


def test_injected_first_registration_fallback_fails_soak(
    soak: ModuleType, tmp_path: Path
) -> None:
    result = soak.run(
        options(
            soak,
            tmp_path,
            "--first-registration-checkout",
            "--inject-first-registration-fallback",
        )
    )
    try:
        assert result["status"] == "failed", result
        assert "regime or origin changed unexpectedly" in result["failure"]
        assert "first_registration" in result["failure"]
    finally:
        shutil.rmtree(result["root"])


def test_injected_missed_watch_event_fails_soak(
    soak: ModuleType, tmp_path: Path
) -> None:
    result = soak.run(
        options(
            soak,
            tmp_path,
            "--watchers",
            "--watch-burst",
            "2",
            "--watch-report-timeout",
            "5",
            "--inject-missed-watch-event",
        )
    )
    try:
        assert result["status"] == "failed", result
        assert "outside edit not reported" in result["failure"]
        assert "while watchers were healthy" in result["failure"]
    finally:
        shutil.rmtree(result["root"])


def test_injected_build_leak_fails_soak(soak: ModuleType, tmp_path: Path) -> None:
    from llm_cli.execution.sandbox import available_sandbox

    if available_sandbox() is None:
        pytest.skip("working command sandbox required")
    result = soak.run(
        options(soak, tmp_path, "--isolated-process", "--inject-build-leak")
    )
    try:
        assert result["status"] == "failed", result
        assert "build output reached a publication" in result["failure"]
    finally:
        shutil.rmtree(result["root"])


def test_injected_ownership_hold_fails_soak(soak: ModuleType, tmp_path: Path) -> None:
    result = soak.run(
        options(
            soak,
            tmp_path,
            "--ownership-loss",
            "--idle-release-seconds",
            "1",
            "--inject-ownership-hold",
        )
    )
    try:
        assert result["status"] == "failed", result
        assert "ownership was not handed back by soak-peer" in result["failure"]
    finally:
        shutil.rmtree(result["root"])
