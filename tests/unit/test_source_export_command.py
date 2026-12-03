"""Source export CLI sends only explicit frozen-source metadata."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from llm_cli.cli import app
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.paths import AppPaths


class ExportClient:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.error: LlmCoordError | None = None

    def call(self, method: str, params: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append((method, params, kwargs))
        if self.error:
            raise self.error
        if params.get("format") == "commit":
            result: dict[str, Any] = {
                "state": "exported",
                "export_intent_id": params["export_intent_id"],
                "format": "commit",
                "commit_oid": "a" * 40,
                "parent_oid": "b" * 40,
                "tree_oid": "c" * 40,
                "ref": (
                    f"refs/heads/{params['branch']}"
                    if params.get("branch")
                    else f"refs/llm-coord/exports/{params['export_intent_id']}"
                ),
                "files": 2,
            }
            if params.get("branch"):
                result["branch"] = params["branch"]
            return result
        return {
            "state": "exported",
            "export_intent_id": params["export_intent_id"],
            "files": 2,
        }


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ExportClient:
    paths = AppPaths.resolve(
        "test",
        home=tmp_path,
        environ={
            "LLM_COORD_CONFIG_HOME": str(tmp_path / "config"),
            "LLM_COORD_DATA_HOME": str(tmp_path / "data"),
            "LLM_COORD_STATE_HOME": str(tmp_path / "state"),
            "LLM_COORD_RUNTIME_DIR": str(tmp_path / "run"),
        },
    )
    value = ExportClient(paths)
    monkeypatch.setattr(app.AppPaths, "resolve", lambda *args, **kwargs: paths)
    monkeypatch.setattr(app, "DaemonClient", lambda paths: value)
    return value


@pytest.mark.parametrize("kind", [None, "proposal", "candidate", "batch"])
@pytest.mark.parametrize("format", ["patch", "bundle"])
def test_each_source_and_format_sends_one_idempotent_rpc(
    client: ExportClient,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str | None,
    format: str,
) -> None:
    destination = tmp_path / "exported-artifact"
    arguments = [
        "--json",
        "change",
        "export",
        "source-id",
        "--format",
        format,
        "--to",
        str(destination),
        "--intent",
        "stable-export",
    ]
    if kind:
        arguments.extend(["--kind", kind])
    app.main(arguments)
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "state": "exported",
        "export_intent_id": "stable-export",
        "files": 2,
    }
    assert len(client.calls) == 1
    method, params, options = client.calls[0]
    assert method == "change.export"
    assert params == {
        "identifier": "source-id",
        "kind": kind,
        "format": format,
        "destination": str(destination),
        "export_intent_id": "stable-export",
        "into_checkout": False,
    }
    assert options["idempotency_key"] == "stable-export"


def test_destination_parent_alias_is_resolved_without_following_existing_leaf(
    client: ExportClient,
    tmp_path: Path,
) -> None:
    physical = tmp_path / "physical"
    physical.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(physical, target_is_directory=True)
    app.main(
        [
            "--json",
            "change",
            "export",
            "source",
            "--to",
            str(alias / "patch"),
            "--into-checkout",
        ]
    )
    params = client.calls[0][1]
    assert params["destination"] == str(physical / "patch")
    assert params["into_checkout"] is True
    assert params["export_intent_id"].startswith("export_")


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--format", "tar"],
        ["--kind", "live"],
        ["--intent", ""],
        ["--intent", "x" * 129],
    ],
)
def test_invalid_cli_options_do_not_contact_daemon(
    client: ExportClient,
    tmp_path: Path,
    flags: list[str],
) -> None:
    arguments = ["--json", "change", "export", "source"]
    if flags:
        arguments.extend(["--to", str(tmp_path / "out"), *flags])
    with pytest.raises(SystemExit) as caught:
        app.main(arguments)
    assert caught.value.code == 2
    assert client.calls == []


def test_missing_destination_parent_is_refused_before_rpc(
    client: ExportClient, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as caught:
        app.main(
            [
                "--json",
                "change",
                "export",
                "source",
                "--to",
                str(tmp_path / "missing" / "out"),
            ]
        )
    assert caught.value.code == 2
    assert not client.calls


def test_retryable_refusal_preserves_exit_code_and_exact_intent(
    client: ExportClient,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client.error = LlmCoordError(
        ErrorCode.CHECKOUT_OWNED_BY_OTHER_PROFILE, "checkout is busy"
    )
    with pytest.raises(SystemExit) as caught:
        app.main(
            [
                "--json",
                "change",
                "export",
                "source",
                "--to",
                str(tmp_path / "out"),
                "--intent",
                "retry-same",
            ]
        )
    assert caught.value.code == 75
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["details"]["export_intent_id"] == "retry-same"
    assert "--intent retry-same" in error["message"]


@pytest.mark.parametrize("kind", [None, "proposal", "candidate", "batch"])
@pytest.mark.parametrize("as_json", [True, False])
def test_commit_export_sends_one_idempotent_rpc_and_prints_commit_id(
    client: ExportClient,
    capsys: pytest.CaptureFixture[str],
    kind: str | None,
    as_json: bool,
) -> None:
    arguments = []
    if as_json:
        arguments.append("--json")
    else:
        arguments.append("--plain")
    arguments.extend(
        [
            "change",
            "export",
            "source-id",
            "--format",
            "commit",
            "--branch",
            "feature/export",
            "--onto",
            "HEAD~1",
            "--message",
            "Export fix",
            "--intent",
            "commit-intent",
        ]
    )
    if kind:
        arguments.extend(["--kind", kind])
    app.main(arguments)
    output = capsys.readouterr().out
    if as_json:
        payload = json.loads(output)
        assert payload["commit_oid"] == "a" * 40
        assert payload["ref"] == "refs/heads/feature/export"
        assert payload["branch"] == "feature/export"
    else:
        assert "a" * 40 in output
        assert "refs/heads/feature/export" in output
    assert len(client.calls) == 1
    method, params, options = client.calls[0]
    assert method == "change.export"
    assert params == {
        "identifier": "source-id",
        "kind": kind,
        "format": "commit",
        "export_intent_id": "commit-intent",
        "branch": "feature/export",
        "onto": "HEAD~1",
        "message": "Export fix",
    }
    assert options["idempotency_key"] == "commit-intent"


def test_commit_export_without_branch_or_optional_flags(
    client: ExportClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app.main(["--json", "change", "export", "source-id", "--format", "commit"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["commit_oid"] == "a" * 40
    assert payload["ref"].startswith("refs/llm-coord/exports/export_")
    assert "branch" not in payload
    params = client.calls[0][1]
    assert params["branch"] is None
    assert params["onto"] is None
    assert params["message"] is None
    assert "destination" not in params


@pytest.mark.parametrize(
    "flags",
    [
        ["--format", "commit", "--to", "PLACEHOLDER"],
        ["--format", "commit", "--into-checkout"],
        ["--format", "commit", "--branch", "   "],
        ["--format", "commit", "--branch=-flag"],
        ["--format", "commit", "--onto", "   "],
        ["--format", "commit", "--onto=-flag"],
        ["--format", "commit", "--message", "   "],
        ["--format", "patch", "--to", "PLACEHOLDER", "--branch", "feat"],
        ["--format", "patch", "--to", "PLACEHOLDER", "--onto", "HEAD"],
        ["--format", "patch", "--to", "PLACEHOLDER", "--message", "msg"],
        ["--format", "bundle", "--to", "PLACEHOLDER", "--branch", "feat"],
        ["--format", "bundle", "--to", "PLACEHOLDER", "--onto", "HEAD"],
        ["--format", "bundle", "--to", "PLACEHOLDER", "--message", "msg"],
    ],
)
def test_mismatched_file_and_commit_flags_are_refused_before_rpc(
    client: ExportClient,
    tmp_path: Path,
    flags: list[str],
) -> None:
    resolved = [
        str(tmp_path / "out") if item == "PLACEHOLDER" else item for item in flags
    ]
    with pytest.raises(SystemExit) as caught:
        app.main(["--json", "change", "export", "source", *resolved])
    assert caught.value.code == 2
    assert client.calls == []
