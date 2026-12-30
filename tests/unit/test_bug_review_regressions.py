"""Targeted regression tests for the codebase bug review fixes."""

from __future__ import annotations

import threading
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from llm_cli.agent.limits import ExecutionLimits
from llm_cli.agent.reviewer import Reviewer
from llm_cli.agent.tools import ToolBroker
from llm_cli.config.loader import load_settings
from llm_cli.config.operations import set_config_value
from llm_cli.coordination.scopes import ScopeValidationError, normalize_changed_path
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.execution.commands import CommandRunner
from llm_cli.execution.sandbox import SEATBELT, SandboxPolicy, wrap
from llm_cli.knowledge.parsers import parse
from llm_cli.providers import anthropic_provider
from llm_cli.providers.anthropic_provider import AnthropicProvider
from llm_cli.web.fetch import WebFetchError, public_addresses
from llm_cli.workspace import authority as authority_module
from llm_cli.workspace import gitstate, watchers
from llm_cli.workspace.batches import BatchFile
from llm_cli.workspace.commit_exports import build_export_tree
from llm_cli.workspace.identity import ABSENT, DIRECTORY_MODE, REGULAR_MODE


def test_c1_commit_export_allows_implicit_new_subdirectory_and_rejects_empty_dir(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
    git_run: Callable[..., str],
) -> None:
    repo = repository_factory(tmp_path, {"README.md": "hello\n"})
    head = git_run(repo, "rev-parse", "HEAD")

    files_with_new_dir = (
        BatchFile(
            relative_path="newpkg",
            base=ABSENT,
            content=b"",
            mode=DIRECTORY_MODE,
        ),
        BatchFile(
            relative_path="newpkg/mod.py",
            base=ABSENT,
            content=b"VALUE = 1\n",
            mode=REGULAR_MODE,
        ),
    )
    tree_oid = build_export_tree(
        repo,
        head,
        files_with_new_dir,
        source_root=repo,
        runtime_paths=(),
    )
    listed = git_run(repo, "ls-tree", "-r", "--name-only", tree_oid).splitlines()
    assert listed == ["README.md", "newpkg/mod.py"]

    empty_dir_only = (
        BatchFile(
            relative_path="emptydir",
            base=ABSENT,
            content=b"",
            mode=DIRECTORY_MODE,
        ),
    )
    with pytest.raises(LlmCoordError) as exc_info:
        build_export_tree(
            repo,
            head,
            empty_dir_only,
            source_root=repo,
            runtime_paths=(),
        )
    assert exc_info.value.code is ErrorCode.CONFIG_INVALID


def test_c2_anthropic_tools_disabled_session_synthesizes_historical_tool_stubs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        anthropic_provider,
        "_load_sdk",
        lambda: SimpleNamespace(
            BadRequestError=Exception,
            APIStatusError=Exception,
            APIConnectionError=Exception,
        ),
    )
    calls: list[dict[str, Any]] = []

    class _Stream:
        def __enter__(self) -> Any:
            return SimpleNamespace(
                get_final_message=lambda: SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            type="text",
                            text="compacted summary",
                            model_dump=lambda *, mode: {
                                "type": "text",
                                "text": "compacted summary",
                            },
                        )
                    ],
                    stop_reason="end_turn",
                    usage=SimpleNamespace(input_tokens=10, output_tokens=4),
                )
            )

        def __exit__(self, *args: object) -> None:
            return None

    fake_client = SimpleNamespace(
        api_key="sk-ant-test",
        auth_token=None,
        messages=SimpleNamespace(
            stream=lambda **kwargs: (calls.append(kwargs), _Stream())[1]
        ),
    )
    provider = AnthropicProvider(model="claude-sonnet-4-6", client=fake_client)
    prior_state = {
        "messages": [
            {"role": "user", "content": "check a.py"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "read_file",
                        "input": {"path": "a.py"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "print(1)\n",
                    }
                ],
            },
        ]
    }
    session = provider.session(
        system="Summarize prior conversation.",
        tools=(),
        state=prior_state,
    )
    turn = session.send_user("Compact now.")
    assert turn.text == "compacted summary"
    assert len(calls) == 1
    sent = calls[0]
    assert sent["tool_choice"] == {"type": "none"}
    assert [tool["name"] for tool in sent["tools"]] == ["read_file"]


def test_c5_linux_mountinfo_single_pass_unescape_and_overmount_tiebreak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mountinfo_text = (
        "\n".join(
            [
                "20 1 0:19 / / ext4 rw,relatime - ext4 /dev/sda1 rw",
                "41 20 0:35 / /mnt/work\\134040dir autofs rw - autofs systemd-1 rw",
                (
                    "42 41 8:17 / /mnt/work\\134040dir "
                    "ext4 rw,relatime - ext4 /dev/sdb1 rw"
                ),
            ]
        )
        + "\n"
    )
    original_read_text = Path.read_text

    def fake_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if str(self) == "/proc/self/mountinfo":
            return mountinfo_text
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(authority_module.sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_text", fake_read_text)
    target = Path("/mnt/work\\040dir/repo")
    assert authority_module._filesystem(target) == "ext4"


def test_h1_web_fetch_rejects_nat64_and_honors_uppercase_no_proxy_when_lowercase_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from llm_cli.web import fetch as fetch_module

    for nat64_addr in ("64:ff9b::a00:1", "64:ff9b:1::c0a8:101", "2002:0a00:0001::1"):
        monkeypatch.setattr(
            "llm_cli.web.fetch.socket.getaddrinfo",
            lambda host, port, *args, addr=nat64_addr, **kwargs: [
                (0, 0, 0, "", (addr, port, 0, 0))
            ],
        )
        with pytest.raises(WebFetchError):
            public_addresses("nat64.example", 443)

    assert (
        fetch_module._proxy_for(
            "https",
            "example.com",
            443,
            "http://127.0.0.1:8080",
            {"no_proxy": "", "NO_PROXY": "example.com"},
        )
        is None
    )


def test_h2_command_runner_skips_symlink_deps_and_seatbelt_masks_nested_protected(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    outside = tmp_path / "outside-secrets"
    outside.mkdir()
    (outside / "token.txt").write_text("secret\n", encoding="utf-8")

    repo = repository_factory(tmp_path, {".gitignore": ".venv/\n", "app.py": "x = 1\n"})
    (repo / ".venv").symlink_to(outside, target_is_directory=True)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()

    runner = CommandRunner(
        root=repo,
        sandbox=SEATBELT,
        snapshot_root=tmp_path,
        candidates=lambda: (),
        cancelled=lambda: False,
        emit=lambda kind, payload: None,
        lock=threading.RLock(),
        protected=(outside,),
    )
    linked = runner._link_dependencies(snapshot)
    assert linked == ()
    assert not (snapshot / ".venv").exists()
    assert not (snapshot / ".venv").is_symlink()

    policy = SandboxPolicy(
        writable=(snapshot,),
        protected=(Path("/Users/alice/.ssh"),),
        readable=(Path("/Users/alice"),),
    )
    wrapped = wrap(SEATBELT, policy, ["/usr/bin/true"], cwd=snapshot)
    profile = wrapped[2]
    read_allow_pos = profile.index("(allow file-read*")
    nested_deny_pos = profile.index("PROTECTED_NESTED_0")
    assert nested_deny_pos > read_allow_pos


def test_h13_reviewer_skips_cleanly_when_five_or_fewer_tool_calls_remain(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    repo = repository_factory(tmp_path, {"a.py": "x = 1\n"})
    limits = ExecutionLimits(max_tool_calls=5)
    broker = ToolBroker(worktree=repo, scopes=("*",), limits=limits)
    reviewer = Reviewer(
        provider=SimpleNamespace(model="unused"),  # type: ignore[arg-type]
        broker=broker,
        effort_ceiling=None,
        deadline=time.time() + 60.0,
    )
    outcome = reviewer.review(
        task="Update a.py",
        context={"diff": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"},
    )
    assert outcome.failure == "not enough tool-call budget remained for review"


def test_h14_fsevents_map_handles_nfc_nfd_and_casefold_length_differences() -> None:
    registry = watchers.WatchRegistry("off")
    nfc_base = "/Volumes/Data/caf\u00e9"
    nfd_event = "/Volumes/Data/cafe\u0301/.gitignore"
    state = watchers._Root(
        weakref.ref(registry),
        Path(nfc_base),
        nfc_base,
        (0, 0),
        None,
        None,
        frozenset(),
    )
    assert watchers._FSEvents._map(state, nfd_event) == ("tree", ".gitignore")

    eszet_base = "/Volumes/Data/stra\u00dfe"
    ss_event = "/Volumes/Data/strasse/src/main.py"
    state_ss = watchers._Root(
        weakref.ref(registry),
        Path(eszet_base),
        eszet_base,
        (0, 0),
        None,
        None,
        frozenset(),
    )
    assert watchers._FSEvents._map(state_ss, ss_event) == ("tree", "src/main.py")


def test_h16_gitstate_stamp_tolerates_directory_replaced_by_regular_file(
    tmp_path: Path,
    repository_factory: Callable[[Path, dict[str, str]], Path],
) -> None:
    repo = repository_factory(tmp_path, {"pkg/mod.py": "x = 1\n"})
    (repo / "pkg" / "mod.py").unlink()
    (repo / "pkg").rmdir()
    (repo / "pkg").write_bytes(b"replaced directory with file\n")
    assert gitstate._stamp(repo, "pkg/mod.py") is None


def test_m7_javascript_parser_handles_jsx_closing_tags_and_ts_non_null_division() -> (
    None
):
    result = parse(
        "web/App.tsx",
        """import React from 'react';
import { helper } from './helper';

export function App(props: { count?: number }) {
    const ratio = props.count! / 2;
    const label = `ratio=${ `${ratio}` }`;
    return <div data-label={label}><span>{ratio}</span></div>;
}
""",
    )
    assert result.error is None
    assert {edge.target for edge in result.edges if edge.kind == "imports"} == {
        "javascript-package:react",
        "javascript:web/helper",
    }


def test_m18_and_l2_config_and_changed_path_validation(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    inline_secret = (
        '{ url = "https://mcp.example/sse", '
        'headers = { Authorization = "Basic dXNlcjpwYXNz" } }'
    )
    with pytest.raises(LlmCoordError) as exc_info:
        set_config_value(
            config_path,
            profile_id="test",
            key="mcp.servers.demo",
            value=inline_secret,
        )
    assert exc_info.value.code is ErrorCode.CONFIG_INVALID

    bad_config = tmp_path / "bad.toml"
    bad_config.write_text('[core]\ncoordination_mode = ["enforce"]\n', encoding="utf-8")
    with pytest.raises(LlmCoordError) as load_exc:
        load_settings(bad_config)
    assert load_exc.value.code is ErrorCode.CONFIG_INVALID

    for non_canonical in ("src\\file.py", "  src/file.py", "src/file.py ", "a.py\n"):
        with pytest.raises(ScopeValidationError):
            normalize_changed_path(non_canonical)
