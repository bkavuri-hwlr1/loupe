"""Commit export intents are an additive migration (35) over schema 34."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_migrations import _legacy_repository

from llm_cli.storage.connection import connect_control
from llm_cli.storage.migrations import (
    CONTROL_MIGRATIONS,
    apply_migrations,
    current_schema_version,
)


def _seed_v34_export(connection: sqlite3.Connection) -> None:
    key = "f" * 64
    connection.execute(
        "INSERT INTO repository_heads("
        "repo_key,last_effective_time,created_at,updated_at) VALUES (?,1,1,1)",
        (key,),
    )
    connection.execute(
        "INSERT INTO checkouts(checkout_id,repository_id,repo_key,canonical_path,"
        "git_common_dir,path_case_insensitive,created_at,updated_at) "
        "VALUES ('co_1','repo_legacy',?,'/tmp/x','/tmp/x/.git',0,1,1)",
        (key,),
    )
    connection.execute(
        "INSERT INTO workspaces(workspace_id,checkout_id,kind,mode,state,"
        "canonical_path,created_at,updated_at) "
        "VALUES ('ws_1','co_1','shared_checkout','shared','active','/tmp/x',1,1)"
    )
    connection.execute(
        "INSERT INTO sessions(session_id,checkout_id,workspace_id,workspace_mode,"
        "resume_token_hash,provider,model,state,conversation_json,opened_at,"
        "last_heartbeat_at,updated_at) "
        "VALUES ('sess_1','co_1','ws_1','shared',?,'openai','gpt-5.3-codex',"
        "'active','{\"input\":[]}',1,1,1)",
        ("a" * 64,),
    )
    connection.execute(
        "INSERT INTO export_intents_v2("
        "export_intent_id,idempotency_key,canonical_request_hash,checkout_id,"
        "session_id,source_workspace_id,source_kind,source_id,source_attempt,"
        "source_root,runtime_paths_json,source_manifest_json,strategy,"
        "destination,into_checkout,state,created_at,updated_at) "
        "VALUES ('file-intent','file-intent',?,'co_1','sess_1','ws_1','batch',"
        "'batch_1',NULL,'/tmp/x','[]','[]','patch','/tmp/out.patch',0,"
        "'requested',1,1)",
        ("b" * 64,),
    )
    connection.commit()


def test_migration_35_preserves_file_exports_and_creates_commit_table(
    tmp_path: Path,
) -> None:
    database = tmp_path / "control.sqlite3"
    _legacy_repository(database, through_version=34)
    with closing(connect_control(database)) as connection:
        assert current_schema_version(connection) == 34
        _seed_v34_export(connection)
        before = [
            tuple(row)
            for row in connection.execute(
                "SELECT version,name,checksum FROM schema_migrations ORDER BY version"
            )
        ]
        assert apply_migrations(connection) == CONTROL_MIGRATIONS[-1].version
        assert current_schema_version(connection) >= 35
        after = [
            tuple(row)
            for row in connection.execute(
                "SELECT version,name,checksum FROM schema_migrations "
                "WHERE version<=34 ORDER BY version"
            )
        ]
        assert before == after
        # Existing C22 file-export row is untouched.
        file_row = connection.execute(
            "SELECT export_intent_id,strategy,destination FROM export_intents_v2 "
            "WHERE export_intent_id='file-intent'"
        ).fetchone()
        assert tuple(file_row) == ("file-intent", "patch", "/tmp/out.patch")

        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(commit_export_intents)")
        }
        assert {
            "export_intent_id",
            "canonical_request_hash",
            "parent_oid",
            "branch_name",
            "target_ref",
            "author_name",
            "author_email",
            "committer_name",
            "committer_email",
            "commit_timestamp",
            "commit_message",
            "tree_oid",
            "commit_oid",
            "state",
        } <= columns
        assert not {"body", "content", "patch", "bundle"} & columns
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert tuple(connection.execute("PRAGMA integrity_check").fetchone()) == ("ok",)


def test_commit_export_triggers_and_constraints_enforce_immutability(
    tmp_path: Path,
) -> None:
    database = tmp_path / "control.sqlite3"
    _legacy_repository(database, through_version=34)
    with closing(connect_control(database)) as connection:
        _seed_v34_export(connection)
        apply_migrations(connection)
        connection.execute(
            "INSERT INTO commit_export_intents("
            "export_intent_id,idempotency_key,canonical_request_hash,checkout_id,"
            "session_id,source_workspace_id,source_kind,source_id,source_attempt,"
            "source_root,runtime_paths_json,source_manifest_json,onto_rev,"
            "parent_oid,branch_name,target_ref,author_name,author_email,"
            "committer_name,committer_email,commit_timestamp,commit_message,"
            "state,created_at,updated_at) VALUES ("
            "'ci_1','ci_1',?,'co_1','sess_1','ws_1','batch','b1',NULL,'/tmp/x',"
            "'[]','[]',NULL,?,'feat','refs/heads/feat','Ada','ada@example.invalid',"
            "'Ada','ada@example.invalid','1700000000 +0000','Export batch b1\n',"
            "'requested',1,1)",
            ("c" * 64, "1" * 40),
        )
        # Immutable request fields cannot be updated.
        for column, value in (
            ("parent_oid", "2" * 40),
            ("commit_timestamp", "1700000001 +0000"),
            ("commit_message", "Tampered\n"),
            ("target_ref", "refs/heads/other"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                connection.execute(
                    f"UPDATE commit_export_intents SET {column}=? "
                    "WHERE export_intent_id='ci_1'",
                    (value,),
                )
        # Setting tree_oid and commit_oid once is allowed; mutating afterwards is not.
        connection.execute(
            "UPDATE commit_export_intents SET state='tree_ready',tree_oid=? "
            "WHERE export_intent_id='ci_1'",
            ("3" * 40,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE commit_export_intents SET tree_oid=? "
                "WHERE export_intent_id='ci_1'",
                ("4" * 40,),
            )
        connection.execute(
            "UPDATE commit_export_intents SET state='commit_ready',commit_oid=? "
            "WHERE export_intent_id='ci_1'",
            ("5" * 40,),
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE commit_export_intents SET commit_oid=? "
                "WHERE export_intent_id='ci_1'",
                ("6" * 40,),
            )
        # Mismatched branch_name and target_ref is refused.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO commit_export_intents("
                "export_intent_id,idempotency_key,canonical_request_hash,checkout_id,"
                "session_id,source_workspace_id,source_kind,source_id,source_attempt,"
                "source_root,runtime_paths_json,source_manifest_json,onto_rev,"
                "parent_oid,branch_name,target_ref,author_name,author_email,"
                "committer_name,committer_email,commit_timestamp,commit_message,"
                "state,created_at,updated_at) VALUES ("
                "'ci_bad','ci_bad',?,'co_1','sess_1','ws_1','batch','b1',NULL,'/tmp/x',"
                "'[]','[]',NULL,?,'feat','refs/heads/wrong','Ada','ada@example.invalid',"
                "'Ada','ada@example.invalid','1700000000 +0000','Export\n',"
                "'requested',1,1)",
                ("d" * 64, "1" * 40),
            )
