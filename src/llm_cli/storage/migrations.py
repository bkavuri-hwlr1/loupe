"""Numbered, checksummed SQLite schema migrations."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from typing import Final

from llm_cli.storage.connection import immediate_transaction


class MigrationError(RuntimeError):
    """The on-disk schema cannot safely be migrated by this build."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


_MIGRATION_TABLE_SQL: Final = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY CHECK (version > 0),
    name TEXT NOT NULL,
    checksum TEXT NOT NULL CHECK (length(checksum) = 64),
    applied_at INTEGER NOT NULL CHECK (applied_at >= 0)
)
"""


CONTROL_MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(
        1,
        "repositories_tasks_and_heads",
        """
CREATE TABLE repositories (
    repository_id TEXT PRIMARY KEY,
    repo_key TEXT NOT NULL UNIQUE CHECK (length(repo_key) = 64),
    profile_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    git_common_dir TEXT NOT NULL,
    main_worktree_path TEXT NOT NULL,
    remote_identity TEXT,
    target_ref TEXT NOT NULL,
    object_format TEXT NOT NULL DEFAULT 'sha1'
        CHECK (object_format IN ('sha1', 'sha256')),
    integration_adapter TEXT NOT NULL DEFAULT 'local',
    coordination_mode TEXT NOT NULL DEFAULT 'enforce'
        CHECK (coordination_mode IN ('off', 'observe', 'enforce')),
    index_mode TEXT NOT NULL DEFAULT 'manual',
    trust_mode TEXT NOT NULL DEFAULT 'local',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);

CREATE INDEX repositories_common_dir_idx
    ON repositories(git_common_dir);
CREATE INDEX repositories_remote_target_idx
    ON repositories(remote_identity, target_ref);

CREATE TABLE repository_heads (
    repo_key TEXT PRIMARY KEY
        REFERENCES repositories(repo_key) ON DELETE RESTRICT,
    next_queue_sequence INTEGER NOT NULL DEFAULT 0
        CHECK (next_queue_sequence >= 0),
    next_fencing_token INTEGER NOT NULL DEFAULT 0
        CHECK (next_fencing_token >= 0),
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    last_effective_time INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY,
    repository_id TEXT NOT NULL
        REFERENCES repositories(repository_id) ON DELETE RESTRICT,
    repo_key TEXT NOT NULL
        REFERENCES repository_heads(repo_key) ON DELETE RESTRICT,
    parent_task_id TEXT REFERENCES tasks(task_id) ON DELETE SET NULL,
    group_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'created' CHECK (state IN (
        'created', 'planning', 'waiting_for_repository', 'queued',
        'preparing', 'running', 'awaiting_clarification', 'reviewing',
        'ready_for_integration', 'integrating', 'integration_pending',
        'operator_attention', 'completed', 'failed', 'cancelled'
    )),
    coordination_mode TEXT NOT NULL DEFAULT 'enforce'
        CHECK (coordination_mode IN ('off', 'observe', 'enforce')),
    coordination_state TEXT NOT NULL DEFAULT 'unclaimed' CHECK (
        coordination_state IN (
            'unclaimed', 'queued', 'active_work', 'publishing',
            'active_integration', 'released', 'expired', 'cancelled'
        )
    ),
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt > 0),
    current_claim_id TEXT,
    current_fencing_token INTEGER,
    base_revision TEXT,
    result_revision TEXT,
    failure_code TEXT,
    created_at INTEGER NOT NULL,
    queued_at INTEGER,
    started_at INTEGER,
    finished_at INTEGER,
    updated_at INTEGER NOT NULL
);

CREATE INDEX tasks_state_created_idx ON tasks(state, created_at);
CREATE INDEX tasks_repo_state_idx ON tasks(repo_key, state);
CREATE INDEX tasks_parent_idx ON tasks(parent_task_id, created_at);
CREATE INDEX tasks_group_idx ON tasks(group_id, created_at);
""",
    ),
    Migration(
        2,
        "root_claims_scopes_and_blockers",
        """
CREATE TABLE claims (
    claim_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_attempt INTEGER NOT NULL CHECK (task_attempt > 0),
    repo_key TEXT NOT NULL
        REFERENCES repository_heads(repo_key) ON DELETE RESTRICT,
    kind TEXT NOT NULL DEFAULT 'root' CHECK (kind = 'root'),
    state TEXT NOT NULL CHECK (state IN (
        'queued', 'active_work', 'publishing', 'active_integration',
        'released', 'expired', 'cancelled'
    )),
    queue_sequence INTEGER NOT NULL CHECK (queue_sequence > 0),
    fencing_token INTEGER CHECK (fencing_token > 0),
    lease_expires_at INTEGER,
    scope_version INTEGER NOT NULL DEFAULT 1 CHECK (scope_version > 0),
    base_revision TEXT,
    publication_patch_hash TEXT,
    publication_tree_id TEXT,
    result_revision TEXT,
    integration_adapter TEXT,
    integration_identity TEXT,
    previous_task_id TEXT,
    release_reason TEXT,
    terminal_expires_at INTEGER,
    created_at INTEGER NOT NULL,
    activated_at INTEGER,
    publication_started_at INTEGER,
    integration_started_at INTEGER,
    released_at INTEGER,
    expired_at INTEGER,
    updated_at INTEGER NOT NULL,
    UNIQUE(repo_key, task_id, task_attempt),
    CHECK (
        (state = 'queued' AND fencing_token IS NULL
            AND lease_expires_at IS NULL AND terminal_expires_at IS NULL)
        OR
        (state = 'active_work' AND fencing_token IS NOT NULL
            AND lease_expires_at IS NOT NULL AND terminal_expires_at IS NULL)
        OR
        (state IN ('publishing', 'active_integration')
            AND fencing_token IS NOT NULL AND lease_expires_at IS NULL
            AND terminal_expires_at IS NULL)
        OR
        (state IN ('released', 'expired', 'cancelled')
            AND lease_expires_at IS NULL AND terminal_expires_at IS NOT NULL)
    )
);

CREATE INDEX claims_repo_queue_idx
    ON claims(repo_key, state, queue_sequence);
CREATE INDEX claims_expiry_idx ON claims(state, lease_expires_at);
CREATE INDEX claims_task_state_idx ON claims(task_id, state);
CREATE INDEX claims_integration_idx
    ON claims(repo_key, integration_adapter, integration_identity, state);
CREATE INDEX claims_terminal_retention_idx
    ON claims(terminal_expires_at);

CREATE TABLE claim_scopes (
    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    scope_type TEXT NOT NULL DEFAULT 'path' CHECK (scope_type = 'path'),
    value TEXT NOT NULL,
    is_directory INTEGER NOT NULL CHECK (is_directory IN (0, 1)),
    source TEXT NOT NULL DEFAULT 'user'
        CHECK (source IN ('user', 'planner', 'fallback', 'policy')),
    confidence REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    PRIMARY KEY (claim_id, ordinal),
    UNIQUE (claim_id, scope_type, value)
);

CREATE INDEX claim_scopes_value_idx
    ON claim_scopes(scope_type, value, claim_id);

CREATE TABLE claim_blockers (
    waiting_claim_id TEXT NOT NULL
        REFERENCES claims(claim_id) ON DELETE CASCADE,
    blocking_claim_id TEXT NOT NULL
        REFERENCES claims(claim_id) ON DELETE CASCADE,
    observed_revision INTEGER NOT NULL CHECK (observed_revision >= 0),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (waiting_claim_id, blocking_claim_id),
    CHECK (waiting_claim_id <> blocking_claim_id)
);

CREATE INDEX claim_blockers_blocking_idx
    ON claim_blockers(blocking_claim_id, waiting_claim_id);
""",
    ),
    Migration(
        3,
        "task_events_and_outbox",
        """
CREATE TABLE task_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    claim_id TEXT REFERENCES claims(claim_id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX task_events_task_sequence_idx
    ON task_events(task_id, sequence);

CREATE TABLE outbox (
    outbox_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'leased', 'processed', 'failed')),
    available_at INTEGER NOT NULL,
    lease_id TEXT,
    lease_expires_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at INTEGER NOT NULL,
    processed_at INTEGER,
    updated_at INTEGER NOT NULL,
    CHECK (
        (state = 'leased' AND lease_id IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR state <> 'leased'
    )
);

CREATE INDEX outbox_ready_idx ON outbox(state, available_at, outbox_id);
CREATE INDEX outbox_lease_idx ON outbox(state, lease_expires_at);
""",
    ),
    Migration(
        4,
        "publication_intents",
        """
CREATE TABLE publication_intents (
    intent_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) = 64),
    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE RESTRICT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_attempt INTEGER NOT NULL CHECK (task_attempt > 0),
    repo_key TEXT NOT NULL
        REFERENCES repository_heads(repo_key) ON DELETE RESTRICT,
    fencing_token INTEGER NOT NULL CHECK (fencing_token > 0),
    patch_hash TEXT NOT NULL CHECK (length(patch_hash) = 64),
    result_tree_id TEXT NOT NULL,
    result_commit_id TEXT,
    strategy TEXT NOT NULL DEFAULT 'branch',
    adapter TEXT NOT NULL DEFAULT 'local',
    expected_old_ref TEXT,
    target_ref TEXT NOT NULL,
    task_ref TEXT,
    operation_state TEXT NOT NULL DEFAULT 'prepared' CHECK (
        operation_state IN (
            'prepared', 'side_effect_unknown', 'confirmed',
            'failed_safe', 'operator_attention'
        )
    ),
    result_hash TEXT,
    started_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    confirmed_at INTEGER,
    UNIQUE (claim_id, result_tree_id)
);

CREATE INDEX publication_intents_state_idx
    ON publication_intents(operation_state, updated_at);
CREATE INDEX publication_intents_repo_idx
    ON publication_intents(repo_key, started_at);

CREATE TABLE publication_paths (
    intent_id TEXT NOT NULL
        REFERENCES publication_intents(intent_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    path TEXT NOT NULL,
    PRIMARY KEY (intent_id, ordinal),
    UNIQUE (intent_id, path)
);
""",
    ),
    Migration(
        5,
        "durable_task_executions",
        """
CREATE TABLE task_executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_attempt INTEGER NOT NULL CHECK (task_attempt > 0),
    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE RESTRICT,
    driver TEXT NOT NULL CHECK (driver IN ('fixture_write')),
    state TEXT NOT NULL CHECK (state IN (
        'preparing', 'worktree_ready', 'running', 'validated', 'publishing',
        'published', 'cleanup_failed', 'failed', 'operator_attention'
    )),
    worktree_path TEXT NOT NULL,
    base_oid TEXT NOT NULL,
    result_tree_id TEXT,
    result_commit_id TEXT,
    patch_hash TEXT CHECK (patch_hash IS NULL OR length(patch_hash) = 64),
    failure_code TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    updated_at INTEGER NOT NULL,
    UNIQUE(task_id, task_attempt)
);

CREATE INDEX task_executions_claim_idx ON task_executions(claim_id);
CREATE INDEX task_executions_state_idx ON task_executions(state, updated_at);
""",
    ),
    Migration(
        6,
        "repository_identity_facts",
        """
-- Rows carried over from an earlier schema were never probed, so they default
-- to case-insensitive.  Over-contending only serializes work that could have
-- run in parallel; under-contending hands two claims the same physical path.
-- A subsequent 'repo add' replaces this with Git's actual answer.
ALTER TABLE repositories ADD COLUMN path_case_insensitive INTEGER NOT NULL
    DEFAULT 1 CHECK (path_case_insensitive IN (0, 1));

ALTER TABLE repositories ADD COLUMN coordinate_by_remote INTEGER NOT NULL
    DEFAULT 1 CHECK (coordinate_by_remote IN (0, 1));
""",
    ),
    Migration(
        7,
        "execution_boot_ownership",
        """
-- Only the daemon boot that started an execution ever advances it, so a row
-- carrying a different boot's identity has no owner: its worker died with the
-- process.  Rows written before this column existed are indistinguishable from
-- that case and are recovered the same way, which is correct because they too
-- predate the current boot.
ALTER TABLE task_executions ADD COLUMN boot_id TEXT;

CREATE INDEX task_executions_boot_idx ON task_executions(boot_id, state);
""",
    ),
    Migration(
        8,
        "pluggable_execution_drivers",
        """
-- SQLite cannot alter a CHECK constraint, so widening the driver column means
-- rebuilding the table.  The replacement constrains the column's *shape* only:
-- which driver names are real is a registry question, and answering it in the
-- schema would mean a migration every time a driver is added.
CREATE TABLE task_executions_rebuilt (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_attempt INTEGER NOT NULL CHECK (task_attempt > 0),
    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE RESTRICT,
    driver TEXT NOT NULL CHECK (length(driver) BETWEEN 1 AND 64),
    state TEXT NOT NULL CHECK (state IN (
        'preparing', 'worktree_ready', 'running', 'validated', 'publishing',
        'published', 'cleanup_failed', 'failed', 'operator_attention'
    )),
    boot_id TEXT,
    worktree_path TEXT NOT NULL,
    base_oid TEXT NOT NULL,
    result_tree_id TEXT,
    result_commit_id TEXT,
    patch_hash TEXT CHECK (patch_hash IS NULL OR length(patch_hash) = 64),
    summary TEXT,
    tool_calls INTEGER NOT NULL DEFAULT 0 CHECK (tool_calls >= 0),
    usage_json TEXT,
    failure_code TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    updated_at INTEGER NOT NULL,
    UNIQUE(task_id, task_attempt)
);

INSERT INTO task_executions_rebuilt(
    execution_id, task_id, task_attempt, claim_id, driver, state, boot_id,
    worktree_path, base_oid, result_tree_id, result_commit_id, patch_hash,
    failure_code, created_at, started_at, finished_at, updated_at
) SELECT
    execution_id, task_id, task_attempt, claim_id, driver, state, boot_id,
    worktree_path, base_oid, result_tree_id, result_commit_id, patch_hash,
    failure_code, created_at, started_at, finished_at, updated_at
FROM task_executions;

DROP TABLE task_executions;

ALTER TABLE task_executions_rebuilt RENAME TO task_executions;

CREATE INDEX task_executions_claim_idx ON task_executions(claim_id);
CREATE INDEX task_executions_state_idx ON task_executions(state, updated_at);
CREATE INDEX task_executions_boot_idx ON task_executions(boot_id, state);
""",
    ),
    Migration(
        9,
        "durable_launches_and_execution_checkpoints",
        """
-- A queued claim has to carry enough immutable intent for the daemon to start
-- it later without asking the CLI session to submit the task again.  The
-- parameters are driver-owned, JSON-safe data; the task title remains the
-- user-visible summary, not the execution protocol.
CREATE TABLE task_execution_launches (
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    task_attempt INTEGER NOT NULL CHECK (task_attempt > 0),
    driver TEXT NOT NULL CHECK (length(driver) BETWEEN 1 AND 64),
    instructions TEXT NOT NULL,
    interactive INTEGER NOT NULL DEFAULT 0 CHECK (interactive IN (0, 1)),
    parameters_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (task_id, task_attempt)
);

CREATE INDEX task_execution_launches_driver_idx
    ON task_execution_launches(driver, created_at);

-- Provider-native session history and neutral harness progress stay opaque to
-- the coordination layer. The driver checkpoints after every response and
-- every tool result, allowing a new daemon boot to continue the exact turn
-- without replaying completed tools. The control database is private local
-- state, so this deliberately retains prompt and tool-result content needed
-- for replay.
CREATE TABLE execution_checkpoints (
    execution_id TEXT PRIMARY KEY
        REFERENCES task_executions(execution_id) ON DELETE CASCADE,
    driver TEXT NOT NULL CHECK (length(driver) BETWEEN 1 AND 64),
    checkpoint_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX execution_checkpoints_driver_idx
    ON execution_checkpoints(driver, updated_at);
""",
    ),
    Migration(
        10,
        "durable_sessions_checkout_events_and_intents",
        """
-- ``repositories`` remains the legacy coordination identity for now.  A
-- checkout is deliberately an additive physical attachment to that identity:
-- two local clones may share a logical repository row but must never share a
-- session event stream merely because they have the same remote.
CREATE TABLE checkouts (
    checkout_id TEXT PRIMARY KEY,
    repository_id TEXT NOT NULL
        REFERENCES repositories(repository_id) ON DELETE RESTRICT,
    repo_key TEXT NOT NULL
        REFERENCES repository_heads(repo_key) ON DELETE RESTRICT,
    canonical_path TEXT NOT NULL,
    git_common_dir TEXT NOT NULL,
    path_case_insensitive INTEGER NOT NULL CHECK (path_case_insensitive IN (0, 1)),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(repository_id, canonical_path)
);

CREATE INDEX checkouts_repo_path_idx
    ON checkouts(repo_key, canonical_path);

CREATE TABLE checkout_heads (
    checkout_id TEXT PRIMARY KEY
        REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    next_event_sequence INTEGER NOT NULL DEFAULT 0
        CHECK (next_event_sequence >= 0),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE checkout_events (
    checkout_id TEXT NOT NULL
        REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    event_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL CHECK (length(event_type) BETWEEN 1 AND 96),
    caused_by_session_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (checkout_id, sequence)
);

CREATE INDEX checkout_events_session_idx
    ON checkout_events(checkout_id, caused_by_session_id, sequence);

-- The raw resume secret is created and retained only by the CLI wrapper in an
-- owner-only profile file.  The daemon keeps its SHA-256 digest solely to
-- authenticate an explicit resume or an editing task submitted by that
-- session.
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    checkout_id TEXT NOT NULL
        REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    resume_token_hash TEXT NOT NULL UNIQUE CHECK (length(resume_token_hash) = 64),
    provider TEXT NOT NULL CHECK (length(provider) BETWEEN 1 AND 64),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 256),
    state TEXT NOT NULL CHECK (state IN (
        'opening', 'active', 'disconnected', 'stale', 'closed'
    )),
    state_version INTEGER NOT NULL DEFAULT 1 CHECK (state_version > 0),
    conversation_json TEXT,
    conversation_revision INTEGER NOT NULL DEFAULT 0
        CHECK (conversation_revision >= 0),
    opened_at INTEGER NOT NULL,
    last_heartbeat_at INTEGER NOT NULL,
    disconnected_at INTEGER,
    closed_at INTEGER,
    close_reason TEXT,
    updated_at INTEGER NOT NULL
);

CREATE INDEX sessions_checkout_state_idx
    ON sessions(checkout_id, state, opened_at);

CREATE TABLE session_cursors (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    transport_received_sequence INTEGER NOT NULL DEFAULT 0
        CHECK (transport_received_sequence >= 0),
    context_consumed_sequence INTEGER NOT NULL DEFAULT 0
        CHECK (context_consumed_sequence >= 0),
    last_delivered_sequence INTEGER NOT NULL DEFAULT 0
        CHECK (last_delivered_sequence >= 0),
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, checkout_id),
    CHECK (context_consumed_sequence <= transport_received_sequence),
    CHECK (transport_received_sequence <= last_delivered_sequence)
);

-- Intents are advisory, never a replacement for the legacy claim authority.
-- Keeping their paths normalized through the same algebra still lets sessions
-- receive useful, correct overlap warnings while the optimistic change-batch
-- publication path is built.
CREATE TABLE session_intents (
    intent_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK (generation > 0),
    summary TEXT NOT NULL DEFAULT '' CHECK (length(summary) <= 1000),
    state TEXT NOT NULL CHECK (state IN ('active', 'cleared')),
    created_at INTEGER NOT NULL,
    cleared_at INTEGER,
    updated_at INTEGER NOT NULL,
    UNIQUE(session_id, generation)
);

CREATE UNIQUE INDEX session_intents_one_active_idx
    ON session_intents(session_id) WHERE state = 'active';
CREATE INDEX session_intents_active_idx
    ON session_intents(state, updated_at);

CREATE TABLE session_intent_paths (
    intent_id TEXT NOT NULL
        REFERENCES session_intents(intent_id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    path TEXT NOT NULL,
    PRIMARY KEY (intent_id, ordinal),
    UNIQUE(intent_id, path)
);

CREATE INDEX session_intent_paths_path_idx
    ON session_intent_paths(path, intent_id);

-- Existing tasks remain valid legacy work. New chat-submitted tasks can carry
-- their durable conversation owner without changing the claim lifecycle.
ALTER TABLE tasks ADD COLUMN session_id TEXT REFERENCES sessions(session_id);
CREATE INDEX tasks_session_created_idx ON tasks(session_id, created_at);
""",
    ),
    Migration(
        11,
        "workspace_records_and_modes",
        """
-- A workspace is the physical place a session's edits are prepared.  Shared
-- mode prepares them outside the visible checkout and publishes into it;
-- isolated mode uses a linked worktree.  The mode is durable on the session as
-- well as the workspace because changing a default must never retroactively
-- move a session that is already running under the old one.
CREATE TABLE workspaces (
    workspace_id TEXT PRIMARY KEY,
    checkout_id TEXT NOT NULL
        REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    kind TEXT NOT NULL CHECK (kind IN ('shared_checkout', 'linked_worktree')),
    mode TEXT NOT NULL CHECK (mode IN ('shared', 'isolated')),
    state TEXT NOT NULL CHECK (state IN (
        'creating', 'active', 'command_running', 'syncing', 'switching',
        'cleaning', 'quarantined', 'removed'
    )),
    state_version INTEGER NOT NULL DEFAULT 1 CHECK (state_version > 0),
    canonical_path TEXT NOT NULL,
    git_dir TEXT,
    source_workspace_id TEXT
        REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    -- The epoch changes on a structural operation that invalidates incremental
    -- assumptions; the revision orders committed batches within an epoch. The
    -- counters are independent and neither may be inferred from the other.
    workspace_epoch INTEGER NOT NULL DEFAULT 1 CHECK (workspace_epoch > 0),
    workspace_revision INTEGER NOT NULL DEFAULT 0
        CHECK (workspace_revision >= 0),
    local_generation INTEGER NOT NULL DEFAULT 0 CHECK (local_generation >= 0),
    incoming_sequence INTEGER NOT NULL DEFAULT 0 CHECK (incoming_sequence >= 0),
    quarantine_reason TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_verified_at INTEGER
);

-- One shared workspace per checkout, and no two live workspaces at one path.
CREATE UNIQUE INDEX workspaces_shared_unique_idx
    ON workspaces(checkout_id) WHERE kind = 'shared_checkout';
CREATE UNIQUE INDEX workspaces_live_path_idx
    ON workspaces(canonical_path) WHERE state <> 'removed';

ALTER TABLE sessions ADD COLUMN workspace_id TEXT
    REFERENCES workspaces(workspace_id) ON DELETE RESTRICT;
ALTER TABLE sessions ADD COLUMN workspace_mode TEXT NOT NULL DEFAULT 'shared'
    CHECK (workspace_mode IN ('shared', 'isolated'));
""",
    ),
    Migration(
        12,
        "shared_workspace_candidates_and_publication_journal",
        """
-- The first shared-workspace writer deliberately handles one complete regular
-- file at a time.  Candidate bytes live in daemon-private, content-addressed
-- storage; this ledger contains only identities and ownership metadata.
CREATE TABLE workspace_read_observations (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    relative_path TEXT NOT NULL,
    observed_kind TEXT NOT NULL CHECK (observed_kind IN (
        'absent', 'regular', 'symlink', 'directory_marker', 'gitlink'
    )),
    observed_mode TEXT NOT NULL,
    observed_digest TEXT NOT NULL CHECK (length(observed_digest) = 64),
    observed_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, relative_path)
);

CREATE INDEX workspace_read_observations_workspace_idx
    ON workspace_read_observations(workspace_id, relative_path);

CREATE TABLE workspace_candidates (
    candidate_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE RESTRICT,
    relative_path TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation > 0),
    base_kind TEXT NOT NULL CHECK (base_kind IN (
        'absent', 'regular', 'symlink', 'directory_marker', 'gitlink'
    )),
    base_mode TEXT NOT NULL,
    base_digest TEXT NOT NULL CHECK (length(base_digest) = 64),
    result_kind TEXT NOT NULL CHECK (result_kind = 'regular'),
    result_mode TEXT NOT NULL CHECK (result_mode IN ('100644', '100755')),
    result_digest TEXT NOT NULL CHECK (length(result_digest) = 64),
    content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
    byte_count INTEGER NOT NULL CHECK (byte_count >= 0),
    state TEXT NOT NULL CHECK (state IN (
        'staged', 'publishing', 'published', 'diverged', 'abandoned'
    )),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    published_at INTEGER,
    diverged_at INTEGER,
    UNIQUE(session_id, relative_path, generation)
);

CREATE INDEX workspace_candidates_workspace_state_idx
    ON workspace_candidates(workspace_id, state, created_at);
CREATE INDEX workspace_candidates_session_path_idx
    ON workspace_candidates(session_id, relative_path, generation);

-- A prepared record is the write-ahead boundary between durable candidate
-- metadata and the atomic filesystem replacement.  Recovery compares the
-- live path with the recorded base/result identities; it never guesses from
-- elapsed time or deletes a candidate to make a journal disappear.
CREATE TABLE workspace_publications (
    publication_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL UNIQUE
        REFERENCES workspace_candidates(candidate_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    operation_state TEXT NOT NULL CHECK (operation_state IN (
        'prepared', 'confirmed', 'rolled_back', 'diverged', 'operator_attention'
    )),
    workspace_revision INTEGER CHECK (workspace_revision >= 0),
    checkout_event_sequence INTEGER CHECK (checkout_event_sequence > 0),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    confirmed_at INTEGER,
    CHECK (
        (operation_state = 'confirmed' AND workspace_revision IS NOT NULL
            AND checkout_event_sequence IS NOT NULL AND confirmed_at IS NOT NULL)
        OR operation_state <> 'confirmed'
    )
);

CREATE INDEX workspace_publications_recovery_idx
    ON workspace_publications(operation_state, updated_at);

CREATE TABLE workspace_divergences (
    divergence_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL UNIQUE
        REFERENCES workspace_candidates(candidate_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE RESTRICT,
    relative_path TEXT NOT NULL,
    base_kind TEXT NOT NULL,
    base_mode TEXT NOT NULL,
    base_digest TEXT NOT NULL CHECK (length(base_digest) = 64),
    current_kind TEXT NOT NULL,
    current_mode TEXT NOT NULL,
    current_digest TEXT NOT NULL CHECK (length(current_digest) = 64),
    candidate_kind TEXT NOT NULL,
    candidate_mode TEXT NOT NULL,
    candidate_digest TEXT NOT NULL CHECK (length(candidate_digest) = 64),
    state TEXT NOT NULL DEFAULT 'open' CHECK (state = 'open'),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX workspace_divergences_workspace_state_idx
    ON workspace_divergences(workspace_id, state, created_at);
""",
    ),
    Migration(
        13,
        "durable_shared_batches_and_execution_workspaces",
        """
ALTER TABLE task_executions ADD COLUMN workspace_id TEXT
    REFERENCES workspaces(workspace_id) ON DELETE RESTRICT;

-- Candidate bodies are fsynced in private content-addressed storage before
-- this journal becomes visible. request_json retains every base/result
-- identity and the immutable request; observations_json retains divergences.
CREATE TABLE workspace_batches (
    batch_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    canonical_path TEXT NOT NULL,
    git_common_dir TEXT NOT NULL,
    request_json TEXT NOT NULL,
    observations_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL CHECK (state IN (
        'applying', 'published', 'diverged', 'operator_attention'
    )),
    workspace_revision INTEGER CHECK (workspace_revision >= 0),
    checkout_event_sequence INTEGER CHECK (checkout_event_sequence > 0),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK ((state = 'published' AND workspace_revision IS NOT NULL
        AND checkout_event_sequence IS NOT NULL) OR state <> 'published')
);

CREATE UNIQUE INDEX workspace_batches_one_applying_idx
    ON workspace_batches(workspace_id)
    WHERE state IN ('applying', 'operator_attention');
CREATE INDEX workspace_batches_recovery_idx
    ON workspace_batches(state, created_at);
""",
    ),
    Migration(
        14,
        "optimistic_shared_claim_scheduling",
        """
-- Existing claims keep their original exclusive reservation, even if their
-- session now supports shared execution. Only new claims can opt into private
-- preparation with checked shared-batch publication, bound to one workspace.
ALTER TABLE claims ADD COLUMN workspace_id TEXT
    REFERENCES workspaces(workspace_id) ON DELETE RESTRICT;
ALTER TABLE claims ADD COLUMN scheduling_mode TEXT NOT NULL DEFAULT 'exclusive'
    CHECK (scheduling_mode IN ('exclusive', 'optimistic')
        AND (scheduling_mode = 'exclusive' OR workspace_id IS NOT NULL));
""",
    ),
    Migration(
        15,
        "durable_session_effort",
        """
-- Omission preserves the provider's default for existing conversations.
ALTER TABLE sessions ADD COLUMN effort TEXT
    CHECK (effort IS NULL OR effort IN (
        'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'
    ));
""",
    ),
    Migration(
        16,
        "verified_task_workflows",
        """
CREATE TABLE check_configurations (
    checkout_id TEXT PRIMARY KEY REFERENCES checkouts(checkout_id),
    config_json TEXT NOT NULL
);
CREATE TABLE session_publication_policy (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
    mode TEXT NOT NULL CHECK(mode IN ('auto','review'))
);
CREATE TABLE task_workflows (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt INTEGER NOT NULL,
    execution_id TEXT,
    publish_mode TEXT NOT NULL DEFAULT 'auto',
    config_json TEXT NOT NULL DEFAULT '{}',
    proposal_json TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    stop_requested INTEGER NOT NULL DEFAULT 0,
    publication_id TEXT,
    action_task_id TEXT,
    undo_task_id TEXT,
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    PRIMARY KEY(task_id, attempt)
);
CREATE TABLE check_runs (
    run_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    name TEXT NOT NULL,
    state TEXT NOT NULL,
    candidate_digest TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    exit_code INTEGER,
    duration REAL NOT NULL DEFAULT 0,
    output TEXT NOT NULL DEFAULT '',
    truncated INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY(task_id, attempt) REFERENCES task_workflows(task_id, attempt)
);
CREATE INDEX check_runs_task_idx ON check_runs(task_id, attempt, created_at);
""",
    ),
    Migration(
        17,
        "session_agent_modes",
        """
ALTER TABLE sessions ADD COLUMN agent_mode TEXT NOT NULL DEFAULT 'auto'
    CHECK(agent_mode IN ('plan','normal','auto'));
UPDATE sessions SET agent_mode='normal' WHERE session_id IN (
    SELECT session_id FROM session_publication_policy WHERE mode='review'
);
ALTER TABLE task_workflows ADD COLUMN agent_mode TEXT NOT NULL DEFAULT 'auto'
    CHECK(agent_mode IN ('plan','normal','auto'));
UPDATE task_workflows SET agent_mode='normal' WHERE publish_mode='review';
""",
    ),
    Migration(
        18,
        "durable_execution_answers",
        """
-- The answer and its replay events are committed with the finished checkpoint.
-- One attempt accepts one immutable answer, independently of later publication.
CREATE TABLE execution_answers (
    execution_id TEXT PRIMARY KEY
        REFERENCES task_executions(execution_id) ON DELETE CASCADE,
    answer_id TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL CHECK (version = 1),
    payload_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    first_event_sequence INTEGER NOT NULL CHECK (first_event_sequence > 0),
    last_event_sequence INTEGER NOT NULL
        CHECK (last_event_sequence >= first_event_sequence),
    created_at INTEGER NOT NULL
);
""",
    ),
    Migration(
        19,
        "execution_answer_revisions",
        """
-- An explicit response-only retry writes an interrupted answer again. The
-- accepted answer stays immutable; each rewrite is a later revision with its
-- own replay events.
CREATE TABLE execution_answer_revisions (
    execution_id TEXT NOT NULL
        REFERENCES execution_answers(execution_id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK (revision >= 2),
    answer_id TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    first_event_sequence INTEGER NOT NULL CHECK (first_event_sequence > 0),
    last_event_sequence INTEGER NOT NULL
        CHECK (last_event_sequence >= first_event_sequence),
    created_at INTEGER NOT NULL,
    PRIMARY KEY (execution_id, revision)
);
""",
    ),
    Migration(
        20,
        "external_workspace_observations",
        """
CREATE TABLE workspace_external_observations (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    relative_path TEXT NOT NULL,
    generation INTEGER NOT NULL,
    stamp TEXT,
    identity_json TEXT,
    sequence INTEGER NOT NULL CHECK(sequence >= 0),
    PRIMARY KEY(session_id, relative_path)
);
""",
    ),
    Migration(
        21,
        "isolated_workspace_creation",
        """
CREATE TABLE isolated_workspaces (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id),
    session_id TEXT NOT NULL UNIQUE,
    base_oid TEXT NOT NULL,
    source_sequence INTEGER NOT NULL CHECK(source_sequence >= 0),
    source_manifest_json TEXT NOT NULL,
    runtime_paths_json TEXT NOT NULL,
    runtime_files_json TEXT NOT NULL,
    notices_json TEXT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    creation_token TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN (
        'planned', 'registered', 'materialized', 'hydrated', 'ready', 'attention'
    ))
);
""",
    ),
    Migration(
        22,
        "isolated_source_synchronization",
        """
CREATE TABLE isolated_sync_state (
    workspace_id TEXT PRIMARY KEY
        REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    manifest_json TEXT NOT NULL,
    source_sequence INTEGER NOT NULL CHECK(source_sequence >= 0),
    runtime_paths_json TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK(generation >= 0)
);
CREATE TABLE isolated_sync_journal (
    workspace_id TEXT NOT NULL
        REFERENCES isolated_sync_state(workspace_id) ON DELETE RESTRICT,
    sequence INTEGER NOT NULL CHECK(sequence >= 0),
    generation INTEGER NOT NULL CHECK(generation >= 0),
    manifest_json TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared','applied')),
    PRIMARY KEY(workspace_id, generation)
);
""",
    ),
    Migration(
        23,
        "optional_knowledge_projection_outbox",
        """
CREATE TABLE knowledge_subscriptions (
    checkout_id TEXT PRIMARY KEY REFERENCES checkouts(checkout_id),
    source_id TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1))
);
CREATE TABLE knowledge_external_versions (
    version_id TEXT PRIMARY KEY,
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id),
    relative_path TEXT NOT NULL,
    identity_json TEXT,
    content_hash TEXT
);
CREATE TABLE knowledge_outbox (
    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id),
    event_sequence INTEGER NOT NULL,
    batch_id TEXT REFERENCES workspace_batches(batch_id),
    version_id TEXT REFERENCES knowledge_external_versions(version_id),
    created_at INTEGER NOT NULL,
    UNIQUE(checkout_id,event_sequence),
    CHECK ((batch_id IS NULL) <> (version_id IS NULL))
);
CREATE INDEX knowledge_outbox_checkout ON knowledge_outbox(checkout_id,outbox_id);
""",
    ),
    Migration(
        24,
        "physical_checkout_authority",
        """
CREATE TABLE authority_installation (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    database_instance_id TEXT NOT NULL UNIQUE
);
CREATE TABLE authority_checkouts (
    physical_key TEXT PRIMARY KEY,
    checkout_id TEXT,
    binding_json TEXT NOT NULL,
    marker_generation INTEGER NOT NULL CHECK(marker_generation>=0)
);
CREATE TABLE authority_journals (
    journal_id TEXT PRIMARY KEY,
    physical_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('applying','confirmed','attention')),
    created_at INTEGER NOT NULL
);
""",
    ),
    Migration(
        25,
        "isolated_runtime_generations",
        """
CREATE TABLE isolated_runtime_state (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id),
    generation INTEGER NOT NULL CHECK(generation>=0),
    primary_json TEXT NOT NULL,
    private_json TEXT NOT NULL,
    approved_json TEXT NOT NULL,
    noticed_json TEXT NOT NULL
);
CREATE TABLE isolated_runtime_generations (
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    generation INTEGER NOT NULL CHECK(generation>=0),
    paths_json TEXT NOT NULL,
    PRIMARY KEY(workspace_id,generation)
);
CREATE TABLE isolated_runtime_holds (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt INTEGER NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    generation INTEGER NOT NULL,
    PRIMARY KEY(task_id,attempt)
);
CREATE TABLE isolated_runtime_journal (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id),
    generation INTEGER NOT NULL,
    paths_json TEXT NOT NULL,
    before_json TEXT NOT NULL,
    after_json TEXT NOT NULL,
    primary_json TEXT NOT NULL,
    stage_token TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared','installed'))
);
""",
    ),
    Migration(
        26,
        "authority_journal_target_lookup",
        """
CREATE INDEX authority_journals_target
    ON authority_journals(kind,reference_id,physical_key);
""",
    ),
    Migration(
        27,
        "isolated_dependency_rebuilding_stage",
        """
-- Preparation is durable before installers run outside publication locks.
-- Preserve every frozen source/runtime receipt while extending only the stage.
CREATE TABLE isolated_workspaces_rebuilding (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id),
    session_id TEXT NOT NULL UNIQUE,
    base_oid TEXT NOT NULL,
    source_sequence INTEGER NOT NULL CHECK(source_sequence >= 0),
    source_manifest_json TEXT NOT NULL,
    runtime_paths_json TEXT NOT NULL,
    runtime_files_json TEXT NOT NULL,
    notices_json TEXT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    creation_token TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN (
        'planned', 'registered', 'materialized', 'rebuilding', 'hydrated',
        'ready', 'attention'
    ))
);
INSERT INTO isolated_workspaces_rebuilding (
    workspace_id, session_id, base_oid, source_sequence, source_manifest_json,
    runtime_paths_json, runtime_files_json, notices_json, source_fingerprint,
    creation_token, stage
)
SELECT workspace_id, session_id, base_oid, source_sequence, source_manifest_json,
       runtime_paths_json, runtime_files_json, notices_json, source_fingerprint,
       creation_token, stage
FROM isolated_workspaces;
DROP TABLE isolated_workspaces;
ALTER TABLE isolated_workspaces_rebuilding RENAME TO isolated_workspaces;
""",
    ),
    Migration(
        28,
        "explicit_checkout_regime_and_claim_free_executions",
        """
CREATE TABLE repository_registration_provenance (
    registration_id INTEGER PRIMARY KEY AUTOINCREMENT,
    repository_id TEXT NOT NULL REFERENCES repositories(repository_id),
    repo_key TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    git_common_dir TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    integration_adapter TEXT NOT NULL,
    provenance TEXT NOT NULL CHECK(provenance IN ('legacy_snapshot','registration')),
    recorded_at INTEGER NOT NULL
);
INSERT INTO repository_registration_provenance (
    repository_id,repo_key,canonical_path,git_common_dir,target_ref,
    integration_adapter,provenance,recorded_at
)
SELECT repository_id,repo_key,main_worktree_path,git_common_dir,target_ref,
       integration_adapter,'legacy_snapshot',updated_at FROM repositories;
CREATE INDEX repository_registration_mapping_idx
    ON repository_registration_provenance(repo_key,canonical_path);
CREATE TABLE legacy_claim_bindings (
    claim_id TEXT PRIMARY KEY REFERENCES claims(claim_id) ON DELETE RESTRICT,
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id) ON DELETE RESTRICT,
    physical_key TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    integration_adapter TEXT NOT NULL
);
CREATE INDEX legacy_claim_physical_idx ON legacy_claim_bindings(physical_key);
CREATE TRIGGER legacy_claim_binding_immutable BEFORE UPDATE ON legacy_claim_bindings
BEGIN SELECT RAISE(ABORT,'legacy claim physical binding is immutable'); END;
CREATE TRIGGER legacy_claim_binding_retained BEFORE DELETE ON legacy_claim_bindings
BEGIN SELECT RAISE(ABORT,'legacy claim physical binding must be retained'); END;
CREATE TABLE checkout_regimes (
    physical_key TEXT PRIMARY KEY,
    canonical_path TEXT NOT NULL,
    regime TEXT NOT NULL CHECK(regime IN ('legacy','transition','workspace')),
    generation INTEGER NOT NULL CHECK(generation >= 0),
    intent_id TEXT,
    checkpoint TEXT NOT NULL CHECK(length(checkpoint)=64),
    updated_at INTEGER NOT NULL
);
CREATE TRIGGER checkout_regime_monotonic BEFORE UPDATE ON checkout_regimes
WHEN NEW.generation < OLD.generation OR
     CASE NEW.regime WHEN 'legacy' THEN 0 WHEN 'transition' THEN 1 ELSE 2 END <
     CASE OLD.regime WHEN 'legacy' THEN 0 WHEN 'transition' THEN 1 ELSE 2 END
BEGIN SELECT RAISE(ABORT,'checkout regime cannot move backwards'); END;
CREATE TRIGGER checkout_regime_retained BEFORE DELETE ON checkout_regimes
BEGIN SELECT RAISE(ABORT,'checkout regime history must be retained'); END;
CREATE TABLE checkout_regime_mappings (
    mapping_id TEXT PRIMARY KEY,
    physical_key TEXT NOT NULL REFERENCES checkout_regimes(physical_key),
    repo_key TEXT NOT NULL,
    repository_id TEXT NOT NULL REFERENCES repositories(repository_id),
    checkout_id TEXT REFERENCES checkouts(checkout_id),
    target_ref TEXT NOT NULL,
    integration_adapter TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    provenance_json TEXT NOT NULL
);
CREATE INDEX checkout_regime_repo_gate_idx
    ON checkout_regime_mappings(repo_key,physical_key);
CREATE TABLE cutover_intents (
    intent_id TEXT PRIMARY KEY,
    physical_key TEXT NOT NULL REFERENCES checkout_regimes(physical_key),
    checkpoint TEXT NOT NULL CHECK(length(checkpoint)=64),
    plan_json TEXT NOT NULL,
    dispositions_json TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN (
        'prepared','transition','checkpointed','workspace','complete'
    )),
    transition_generation INTEGER NOT NULL CHECK(transition_generation > 0),
    workspace_generation INTEGER NOT NULL CHECK(workspace_generation >
transition_generation),
    settled_checkpoint TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX cutover_one_pending_idx ON cutover_intents(physical_key)
    WHERE stage <> 'complete';
CREATE TRIGGER cutover_intent_identity BEFORE UPDATE ON cutover_intents
WHEN NEW.physical_key <> OLD.physical_key OR NEW.checkpoint <> OLD.checkpoint
    OR NEW.plan_json <> OLD.plan_json OR NEW.dispositions_json <> OLD.dispositions_json
    OR NEW.transition_generation <> OLD.transition_generation
    OR NEW.workspace_generation <> OLD.workspace_generation
BEGIN SELECT RAISE(ABORT,'cutover intent identity is immutable'); END;
CREATE TRIGGER cutover_stage_monotonic BEFORE UPDATE ON cutover_intents
WHEN CASE NEW.stage WHEN 'prepared' THEN 0 WHEN 'transition' THEN 1
        WHEN 'checkpointed' THEN 2 WHEN 'workspace' THEN 3 ELSE 4 END <
     CASE OLD.stage WHEN 'prepared' THEN 0 WHEN 'transition' THEN 1
        WHEN 'checkpointed' THEN 2 WHEN 'workspace' THEN 3 ELSE 4 END
BEGIN SELECT RAISE(ABORT,'cutover stage cannot move backwards'); END;
CREATE TRIGGER cutover_intent_retained BEFORE DELETE ON cutover_intents
BEGIN SELECT RAISE(ABORT,'cutover evidence must be retained'); END;
CREATE TABLE cutover_dispositions (
    intent_id TEXT NOT NULL REFERENCES cutover_intents(intent_id),
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    prior_state TEXT NOT NULL,
    disposition TEXT NOT NULL,
    reason TEXT NOT NULL,
    retained_json TEXT NOT NULL,
    PRIMARY KEY(intent_id,kind,object_id)
);

CREATE TABLE workspace_executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_attempt INTEGER NOT NULL CHECK(task_attempt > 0),
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    scopes_json TEXT NOT NULL,
    physical_key TEXT NOT NULL,
    regime_generation INTEGER NOT NULL CHECK(regime_generation > 0),
    driver TEXT NOT NULL CHECK(length(driver) BETWEEN 1 AND 64),
    state TEXT NOT NULL CHECK(state IN (
        'preparing', 'running', 'validated', 'publishing', 'published',
        'failed', 'operator_attention'
    )),
    boot_id TEXT,
    worktree_path TEXT NOT NULL,
    base_oid TEXT NOT NULL,
    result_tree_id TEXT,
    result_commit_id TEXT,
    patch_hash TEXT CHECK(patch_hash IS NULL OR length(patch_hash) = 64),
    summary TEXT,
    tool_calls INTEGER NOT NULL DEFAULT 0 CHECK(tool_calls >= 0),
    usage_json TEXT,
    failure_code TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    finished_at INTEGER,
    updated_at INTEGER NOT NULL,
    UNIQUE(task_id, task_attempt)
);
CREATE INDEX workspace_executions_state_idx ON workspace_executions(state, updated_at);
CREATE INDEX workspace_executions_boot_idx ON workspace_executions(boot_id, state);
CREATE INDEX workspace_executions_workspace_idx ON workspace_executions(workspace_id,
state);
CREATE TABLE workspace_execution_checkpoints (
    execution_id TEXT PRIMARY KEY REFERENCES workspace_executions(execution_id) ON
DELETE CASCADE,
    driver TEXT NOT NULL CHECK(length(driver) BETWEEN 1 AND 64),
    checkpoint_json TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision > 0),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE workspace_execution_answers (
    execution_id TEXT PRIMARY KEY REFERENCES workspace_executions(execution_id) ON
DELETE CASCADE,
    answer_id TEXT NOT NULL UNIQUE,
    version INTEGER NOT NULL CHECK(version = 1),
    payload_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK(length(content_sha256) = 64),
    first_event_sequence INTEGER NOT NULL CHECK(first_event_sequence > 0),
    last_event_sequence INTEGER NOT NULL CHECK(last_event_sequence >=
first_event_sequence),
    created_at INTEGER NOT NULL
);
CREATE TABLE workspace_execution_answer_revisions (
    execution_id TEXT NOT NULL REFERENCES workspace_execution_answers(execution_id) ON
DELETE CASCADE,
    revision INTEGER NOT NULL CHECK(revision >= 2),
    answer_id TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    content_sha256 TEXT NOT NULL CHECK(length(content_sha256) = 64),
    first_event_sequence INTEGER NOT NULL CHECK(first_event_sequence > 0),
    last_event_sequence INTEGER NOT NULL CHECK(last_event_sequence >=
first_event_sequence),
    created_at INTEGER NOT NULL,
    PRIMARY KEY(execution_id, revision)
);
CREATE TRIGGER workspace_execution_identity BEFORE INSERT ON workspace_executions
WHEN EXISTS(SELECT 1 FROM task_executions WHERE execution_id = NEW.execution_id
    OR (task_id = NEW.task_id AND task_attempt = NEW.task_attempt))
BEGIN SELECT RAISE(ABORT, 'task attempt already has a legacy execution'); END;
CREATE TRIGGER legacy_execution_identity BEFORE INSERT ON task_executions
WHEN EXISTS(SELECT 1 FROM workspace_executions WHERE execution_id = NEW.execution_id
    OR (task_id = NEW.task_id AND task_attempt = NEW.task_attempt))
BEGIN SELECT RAISE(ABORT, 'task attempt already has a workspace execution'); END;
CREATE VIEW all_task_executions AS
SELECT execution_id, task_id, task_attempt, claim_id, driver, state, boot_id,
    worktree_path, base_oid, result_tree_id, result_commit_id, patch_hash, summary,
    tool_calls, usage_json, failure_code, created_at, started_at, finished_at,
    updated_at, workspace_id, NULL AS session_id, NULL AS scopes_json,
    NULL AS physical_key, NULL AS regime_generation, 'legacy' AS execution_contract
FROM task_executions
UNION ALL
SELECT execution_id, task_id, task_attempt, NULL AS claim_id, driver, state, boot_id,
    worktree_path, base_oid, result_tree_id, result_commit_id, patch_hash, summary,
    tool_calls, usage_json, failure_code, created_at, started_at, finished_at,
    updated_at, workspace_id, session_id, scopes_json, physical_key,
    regime_generation, 'workspace_v1' AS execution_contract
FROM workspace_executions;
CREATE VIEW all_execution_checkpoints AS
SELECT * FROM execution_checkpoints UNION ALL SELECT * FROM
workspace_execution_checkpoints;
CREATE VIEW all_execution_answers AS
SELECT * FROM execution_answers UNION ALL SELECT * FROM workspace_execution_answers;
CREATE VIEW all_execution_answer_revisions AS
SELECT * FROM execution_answer_revisions UNION ALL SELECT * FROM
workspace_execution_answer_revisions;
""",
    ),
    Migration(
        29,
        "workspace_git_safety_observations",
        """
CREATE TABLE workspace_git_state (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id) ON DELETE CASCADE,
    head_oid TEXT NOT NULL,
    index_digest TEXT NOT NULL,
    files_json TEXT NOT NULL,
    rescan_required INTEGER NOT NULL DEFAULT 0 CHECK (rescan_required IN (0,1))
);
CREATE TABLE workspace_git_batch_commits (
    batch_id TEXT NOT NULL REFERENCES workspace_batches(batch_id) ON DELETE CASCADE,
    commit_oid TEXT NOT NULL,
    PRIMARY KEY (batch_id,commit_oid)
);
""",
    ),
    Migration(
        30,
        "immutable_cutover_recovery_acknowledgements",
        """
CREATE TABLE cutover_recovery_acknowledgements (
    acknowledgement_id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL REFERENCES cutover_intents(intent_id) ON DELETE RESTRICT,
    original_checkpoint TEXT NOT NULL CHECK(length(original_checkpoint)=64),
    original_history_checkpoint TEXT NOT NULL
        CHECK(length(original_history_checkpoint)=64),
    accepted_history_checkpoint TEXT NOT NULL
        CHECK(length(accepted_history_checkpoint)=64),
    recovery_checkpoint TEXT NOT NULL CHECK(length(recovery_checkpoint)=64),
    mappings_json TEXT NOT NULL,
    dispositions_json TEXT NOT NULL,
    ownership_gaps_json TEXT NOT NULL,
    inventory_json TEXT NOT NULL,
    operator_action TEXT NOT NULL CHECK(operator_action='accept_current_history'),
    created_at INTEGER NOT NULL
);
CREATE INDEX cutover_recovery_intent_idx
    ON cutover_recovery_acknowledgements(intent_id,acknowledgement_id);
CREATE TRIGGER cutover_recovery_acknowledgement_immutable
BEFORE UPDATE ON cutover_recovery_acknowledgements
BEGIN SELECT RAISE(ABORT,'cutover recovery acknowledgement is immutable'); END;
CREATE TRIGGER cutover_recovery_acknowledgement_retained
BEFORE DELETE ON cutover_recovery_acknowledgements
BEGIN SELECT RAISE(ABORT,'cutover recovery evidence must be retained'); END;
""",
    ),
    Migration(
        31,
        "bounded_isolated_sync_journals",
        """
-- Reject unreadable evidence before deleting any history. A missing field must
-- fail the NOT NULL guard, rather than disappear through SQL NULL filtering.
CREATE TEMP TABLE isolated_sync_compaction_guard (
    valid INTEGER NOT NULL CHECK(valid=1)
);
INSERT INTO isolated_sync_compaction_guard
SELECT json_valid(steps_json) AND json_type(steps_json)='array'
FROM isolated_sync_journal WHERE state='applied';
INSERT INTO isolated_sync_compaction_guard
SELECT json_type(step.value)='object'
    AND (SELECT count(*)=count(DISTINCT field.key)
        FROM json_each(step.value) field)
    AND json_type(step.value,'$.path')='text'
    AND length(json_extract(step.value,'$.path')) BETWEEN 1 AND 1000
    AND json_type(step.value,'$.disposition')='text'
    AND json_extract(step.value,'$.disposition') IN
        ('applied','merged','already_current','divergence_preserved')
    AND json_extract(step.value,'$.path')=trim(json_extract(step.value,'$.path'))
    AND json_extract(step.value,'$.path') NOT IN ('*','.')
    AND json_extract(step.value,'$.path') NOT GLOB '[A-Za-z]:*'
    AND json_extract(step.value,'$.path') NOT LIKE '/%'
    AND json_extract(step.value,'$.path') NOT LIKE '~%'
    AND json_extract(step.value,'$.path') NOT LIKE '%/'
    AND instr(json_extract(step.value,'$.path'),char(92))=0
    AND instr(json_extract(step.value,'$.path'),char(0))=0
    AND instr('/'||json_extract(step.value,'$.path')||'/','//')=0
    AND instr('/'||json_extract(step.value,'$.path')||'/','/./')=0
    AND instr('/'||json_extract(step.value,'$.path')||'/','/../')=0
    AND instr('/'||lower(json_extract(step.value,'$.path'))||'/','/.git/')=0
    AND json_type(step.value,'$.before')='object'
    AND json_type(step.value,'$.after')='object'
    AND json_type(step.value,'$.incoming')='object'
FROM isolated_sync_journal journal, json_each(journal.steps_json) step
WHERE journal.state='applied';
INSERT INTO isolated_sync_compaction_guard
SELECT (SELECT count(*)=count(DISTINCT field.key)
        FROM json_each(identity.value) field)
    AND (identity.key='incoming' OR NOT EXISTS (
        SELECT 1 FROM json_each(identity.value) field
        WHERE field.key NOT IN ('kind','mode','digest','size','permissions')
    ))
    AND json_type(identity.value,'$.kind')='text'
    AND json_type(identity.value,'$.mode')='text'
    AND (
        (json_extract(identity.value,'$.kind')='absent'
            AND json_extract(identity.value,'$.mode')='')
        OR (json_extract(identity.value,'$.kind')='regular'
            AND json_extract(identity.value,'$.mode') IN ('100644','100755'))
        OR (json_extract(identity.value,'$.kind')='symlink'
            AND json_extract(identity.value,'$.mode')='120000')
        OR (json_extract(identity.value,'$.kind')='directory_marker'
            AND json_extract(identity.value,'$.mode')='040000')
    )
    AND json_type(identity.value,'$.digest')='text'
    AND length(json_extract(identity.value,'$.digest'))=64
    AND json_extract(identity.value,'$.digest') NOT GLOB '*[^0-9a-f]*'
    AND json_type(identity.value,'$.size')='integer'
    AND json_extract(identity.value,'$.size') BETWEEN 0 AND 262144
    AND (json_extract(identity.value,'$.kind') NOT IN ('absent','directory_marker')
        OR (json_extract(identity.value,'$.size')=0 AND (
            (json_extract(identity.value,'$.kind')='absent'
                AND json_extract(identity.value,'$.digest')=
                    '8d91d29bdf7308efce0c9e5b9b721a5d69af0bb054e82a08d199a17b11a54ebc')
            OR (json_extract(identity.value,'$.kind')='directory_marker'
                AND json_extract(identity.value,'$.digest')=
                    'de6be190fd818de4d20b4e8eddcac58a2f5498a18037f05f1425ed4c19dac743')
        )))
    AND (json_type(identity.value,'$.permissions') IS NULL
        OR json_type(identity.value,'$.permissions')='null'
        OR (json_extract(identity.value,'$.kind')='regular'
            AND json_type(identity.value,'$.permissions')='integer'
            AND json_extract(identity.value,'$.permissions') BETWEEN 0 AND 511))
FROM isolated_sync_journal journal, json_each(journal.steps_json) step,
    json_each(step.value) identity
WHERE journal.state='applied' AND identity.key IN ('before','after','incoming');
CREATE TABLE isolated_sync_conflicts (
    workspace_id TEXT NOT NULL
        REFERENCES isolated_sync_state(workspace_id) ON DELETE RESTRICT,
    path TEXT NOT NULL,
    step_json TEXT NOT NULL,
    PRIMARY KEY(workspace_id,path)
);
-- Replay exactly: the last step wins, including duplicate paths in one row.
-- A later ordinary step clears a prior divergence instead of resurrecting it.
WITH latest AS (
    SELECT journal.workspace_id,step.value AS step_json,
        json_extract(step.value,'$.path') AS path,
        row_number() OVER (
            PARTITION BY journal.workspace_id,json_extract(step.value,'$.path')
            ORDER BY journal.generation DESC,CAST(step.key AS INTEGER) DESC
        ) AS ordinal
    FROM isolated_sync_journal journal,json_each(journal.steps_json) step
    WHERE journal.state='applied'
)
INSERT INTO isolated_sync_conflicts(workspace_id,path,step_json)
SELECT workspace_id,path,step_json FROM latest WHERE ordinal=1
    AND json_extract(step_json,'$.disposition')='divergence_preserved';
-- Keep eight diagnostic rows per workspace; prepared recovery rows are untouched.
WITH applied AS (
    SELECT workspace_id,generation,row_number() OVER (
        PARTITION BY workspace_id ORDER BY generation DESC
    ) AS ordinal FROM isolated_sync_journal WHERE state='applied'
)
DELETE FROM isolated_sync_journal WHERE (workspace_id,generation) IN (
    SELECT workspace_id,generation FROM applied WHERE ordinal>8
);
UPDATE isolated_sync_journal SET manifest_json='{}' WHERE state='applied';
DROP TABLE isolated_sync_compaction_guard;
""",
    ),
    Migration(
        32,
        "durable_workspace_mode_switches",
        """
ALTER TABLE sessions ADD COLUMN workspace_binding_generation INTEGER NOT NULL
    DEFAULT 1 CHECK(workspace_binding_generation > 0);
CREATE TABLE isolated_workspaces_switchable (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id),
    session_id TEXT NOT NULL,
    base_oid TEXT NOT NULL,
    source_sequence INTEGER NOT NULL CHECK(source_sequence >= 0),
    source_manifest_json TEXT NOT NULL,
    runtime_paths_json TEXT NOT NULL,
    runtime_files_json TEXT NOT NULL,
    notices_json TEXT NOT NULL,
    source_fingerprint TEXT NOT NULL,
    creation_token TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN (
        'planned','registered','materialized','rebuilding','hydrated','ready','attention'
    )),
    creation_key TEXT NOT NULL UNIQUE
);
INSERT INTO isolated_workspaces_switchable
SELECT *, 'session:' || session_id FROM isolated_workspaces;
DROP TABLE isolated_workspaces;
ALTER TABLE isolated_workspaces_switchable RENAME TO isolated_workspaces;
CREATE INDEX isolated_workspaces_session_idx ON isolated_workspaces(session_id);
CREATE TABLE mode_switch_intents (
    switch_intent_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE RESTRICT,
    source_workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    target_workspace_id TEXT REFERENCES workspaces(workspace_id),
    source_mode TEXT NOT NULL CHECK(source_mode IN ('shared','isolated')),
    target_mode TEXT NOT NULL CHECK(target_mode IN ('shared','isolated')),
    source_binding_generation INTEGER NOT NULL CHECK(source_binding_generation>0),
    source_scope_json TEXT NOT NULL,
    source_confirmation_scope_json TEXT,
    target_scope_json TEXT,
    request_json TEXT NOT NULL,
    disposition TEXT CHECK(disposition IN (
        'publish','hold','export','retain','discard')),
    classification TEXT NOT NULL,
    files_json TEXT NOT NULL,
    held_json TEXT NOT NULL,
    runtime_summary TEXT NOT NULL DEFAULT '',
    notices_json TEXT NOT NULL DEFAULT '[]',
    proposal_task_id TEXT,
    export_path TEXT,
    bootstrap_sequence INTEGER,
    state TEXT NOT NULL CHECK(state IN (
        'requested','prepared','target_creating','transferring','confirming',
        'confirmed','rollback_pending','rolled_back','attention_required'
    )),
    state_version INTEGER NOT NULL DEFAULT 1 CHECK(state_version>0),
    result_json TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    terminal_at INTEGER,
    CHECK(source_mode <> target_mode),
    CHECK((state NOT IN ('confirming','confirmed')) OR
        (target_workspace_id IS NOT NULL AND target_scope_json IS NOT NULL
         AND bootstrap_sequence IS NOT NULL))
);
CREATE UNIQUE INDEX mode_switch_one_pending_idx ON mode_switch_intents(session_id)
    WHERE state NOT IN ('confirmed','rolled_back');
CREATE INDEX mode_switch_source_idx ON mode_switch_intents(source_workspace_id,state);
CREATE TABLE retained_switch_workspaces (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(workspace_id),
    switch_intent_id TEXT NOT NULL REFERENCES mode_switch_intents(switch_intent_id),
    disposition TEXT NOT NULL,
    retained_at INTEGER NOT NULL
);
CREATE TABLE switch_proposal_bindings (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    attempt INTEGER NOT NULL,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    scopes_json TEXT NOT NULL,
    PRIMARY KEY(task_id,attempt)
);
-- Allocate no new task or retry while an intent freezes this conversation.
-- The exact synthetic proposal identity is the only allowed insertion.
CREATE TRIGGER mode_switch_blocks_task_insert BEFORE INSERT ON tasks
WHEN EXISTS(SELECT 1 FROM mode_switch_intents i WHERE i.session_id=NEW.session_id
    AND i.state NOT IN ('confirmed','rolled_back')
    AND NEW.task_id <> COALESCE(i.proposal_task_id,''))
BEGIN SELECT RAISE(ABORT,'workspace switch requires confirmation or recovery'); END;
CREATE TRIGGER mode_switch_blocks_task_retry BEFORE UPDATE OF attempt ON tasks
WHEN NEW.attempt <> OLD.attempt AND EXISTS(
    SELECT 1 FROM mode_switch_intents i WHERE i.session_id=NEW.session_id
    AND i.state NOT IN ('confirmed','rolled_back'))
BEGIN SELECT RAISE(ABORT,'workspace switch requires confirmation or recovery'); END;
CREATE TRIGGER mode_switch_request_immutable BEFORE UPDATE OF
    session_id,source_workspace_id,source_mode,target_mode,
    source_binding_generation,source_scope_json,request_json,disposition,files_json,held_json
ON mode_switch_intents
BEGIN SELECT RAISE(ABORT,'workspace switch request is immutable'); END;
""",
    ),
    Migration(
        33,
        "managed_background_processes",
        """
CREATE TABLE managed_processes (
    process_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE RESTRICT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id) ON DELETE RESTRICT,
    binding_generation INTEGER NOT NULL CHECK(binding_generation > 0),
    pid INTEGER CHECK(pid IS NULL OR pid > 1),
    start_identity TEXT,
    pgid INTEGER CHECK(pgid IS NULL OR pgid > 1),
    state TEXT NOT NULL CHECK(state IN (
        'starting','running','stopping','stopped','exited','failed','attention_required'
    )),
    command TEXT NOT NULL,
    cwd TEXT NOT NULL,
    exit_code INTEGER,
    screened_output TEXT NOT NULL DEFAULT ''
        CHECK(length(CAST(screened_output AS BLOB)) <= 65536),
    truncated INTEGER NOT NULL DEFAULT 0 CHECK(truncated IN (0,1)),
    error_code TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    CHECK(state <> 'running' OR pid IS NOT NULL),
    CHECK((pid IS NULL AND start_identity IS NULL AND pgid IS NULL)
        OR (pid IS NOT NULL AND start_identity IS NOT NULL AND
            length(start_identity)>0 AND pgid=pid))
);
CREATE INDEX managed_processes_session_idx ON managed_processes(session_id,state);
CREATE INDEX managed_processes_workspace_idx ON managed_processes(workspace_id,state);
""",
    ),
    Migration(
        34,
        "durable_source_export_intents",
        """
CREATE TABLE export_intents_v2 (
    export_intent_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    canonical_request_hash TEXT NOT NULL CHECK(length(canonical_request_hash)=64),
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    source_workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    source_kind TEXT NOT NULL CHECK(source_kind IN ('proposal','candidate','batch')),
    source_id TEXT NOT NULL,
    source_attempt INTEGER,
    source_root TEXT NOT NULL,
    runtime_paths_json TEXT NOT NULL,
    source_manifest_json TEXT NOT NULL,
    strategy TEXT NOT NULL CHECK(strategy IN ('patch','bundle')),
    destination TEXT NOT NULL,
    into_checkout INTEGER NOT NULL CHECK(into_checkout IN (0,1)),
    state TEXT NOT NULL CHECK(state IN (
        'requested','artifact_ready','writing','prepared','exported'
    )),
    state_version INTEGER NOT NULL DEFAULT 1 CHECK(state_version>0),
    artifact_hash TEXT CHECK(artifact_hash IS NULL OR length(artifact_hash)=64),
    artifact_size INTEGER CHECK(artifact_size IS NULL OR artifact_size>=0),
    stage_parent TEXT,
    stage_name TEXT,
    stage_dev INTEGER,
    stage_ino INTEGER,
    parent_dev INTEGER,
    parent_ino INTEGER,
    destination_dev INTEGER,
    destination_ino INTEGER,
    destination_parent_dev INTEGER,
    destination_parent_ino INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    terminal_at INTEGER,
    CHECK((stage_dev IS NULL)=(stage_ino IS NULL)),
    CHECK((parent_dev IS NULL)=(parent_ino IS NULL)),
    CHECK(state<>'exported' OR (
        destination_dev IS NOT NULL AND destination_ino IS NOT NULL
        AND artifact_hash IS NOT NULL AND terminal_at IS NOT NULL
    ))
);
CREATE INDEX export_intents_source_idx
    ON export_intents_v2(source_kind,source_id,source_attempt);
CREATE TRIGGER source_export_request_immutable
BEFORE UPDATE OF idempotency_key,canonical_request_hash,checkout_id,session_id,
    source_workspace_id,source_kind,source_id,source_attempt,source_root,
    runtime_paths_json,source_manifest_json,strategy,destination,into_checkout
ON export_intents_v2
BEGIN SELECT RAISE(ABORT,'source export request is immutable'); END;
""",
    ),
    Migration(
        35,
        "durable_commit_export_intents",
        """
CREATE TABLE commit_export_intents (
    export_intent_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    canonical_request_hash TEXT NOT NULL CHECK(length(canonical_request_hash)=64),
    checkout_id TEXT NOT NULL REFERENCES checkouts(checkout_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    source_workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
    source_kind TEXT NOT NULL CHECK(source_kind IN ('proposal','candidate','batch')),
    source_id TEXT NOT NULL,
    source_attempt INTEGER,
    source_root TEXT NOT NULL,
    runtime_paths_json TEXT NOT NULL,
    source_manifest_json TEXT NOT NULL,
    onto_rev TEXT,
    parent_oid TEXT NOT NULL CHECK(length(parent_oid) IN (40,64)),
    branch_name TEXT,
    target_ref TEXT NOT NULL,
    author_name TEXT NOT NULL CHECK(length(author_name)>0),
    author_email TEXT NOT NULL CHECK(length(author_email)>0),
    committer_name TEXT NOT NULL CHECK(length(committer_name)>0),
    committer_email TEXT NOT NULL CHECK(length(committer_email)>0),
    commit_timestamp TEXT NOT NULL CHECK(length(commit_timestamp)>0),
    commit_message TEXT NOT NULL CHECK(length(commit_message)>0),
    state TEXT NOT NULL CHECK(state IN (
        'requested','tree_ready','commit_ready','publishing_ref','exported'
    )),
    state_version INTEGER NOT NULL DEFAULT 1 CHECK(state_version>0),
    tree_oid TEXT CHECK(tree_oid IS NULL OR length(tree_oid) IN (40,64)),
    commit_oid TEXT CHECK(commit_oid IS NULL OR length(commit_oid) IN (40,64)),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    terminal_at INTEGER,
    CHECK(
        (branch_name IS NULL AND target_ref LIKE 'refs/llm-coord/exports/%')
        OR (branch_name IS NOT NULL AND target_ref = 'refs/heads/' || branch_name)
    ),
    CHECK(state = 'requested' OR tree_oid IS NOT NULL),
    CHECK(state IN ('requested','tree_ready') OR commit_oid IS NOT NULL),
    CHECK(state <> 'exported' OR (
        tree_oid IS NOT NULL AND commit_oid IS NOT NULL AND terminal_at IS NOT NULL
    ))
);
CREATE INDEX commit_export_intents_source_idx
    ON commit_export_intents(source_kind,source_id,source_attempt);
CREATE INDEX commit_export_intents_checkout_ref_idx
    ON commit_export_intents(checkout_id,target_ref);
CREATE TRIGGER commit_export_request_immutable
BEFORE UPDATE OF idempotency_key,canonical_request_hash,checkout_id,session_id,
    source_workspace_id,source_kind,source_id,source_attempt,source_root,
    runtime_paths_json,source_manifest_json,onto_rev,parent_oid,branch_name,
    target_ref,author_name,author_email,committer_name,committer_email,
    commit_timestamp,commit_message
ON commit_export_intents
BEGIN SELECT RAISE(ABORT,'commit export request is immutable'); END;
CREATE TRIGGER commit_export_oid_immutable
BEFORE UPDATE OF tree_oid,commit_oid
ON commit_export_intents
WHEN (OLD.tree_oid IS NOT NULL AND NEW.tree_oid IS NOT OLD.tree_oid)
    OR (OLD.commit_oid IS NOT NULL AND NEW.commit_oid IS NOT OLD.commit_oid)
BEGIN SELECT RAISE(ABORT,'commit export object IDs are immutable'); END;
""",
    ),
    Migration(
        36,
        "checkout_registration_provenance",
        """
ALTER TABLE checkout_regimes ADD COLUMN regime_origin TEXT NOT NULL
    DEFAULT 'legacy' CHECK(regime_origin IN ('legacy','cutover','first_registration'));
ALTER TABLE checkout_regimes ADD COLUMN first_registration_id TEXT;
UPDATE checkout_regimes SET regime_origin='cutover'
    WHERE regime IN ('transition','workspace');
CREATE TRIGGER checkout_regime_origin_valid BEFORE INSERT ON checkout_regimes
WHEN (NEW.regime_origin='first_registration' AND (
        NEW.regime<>'workspace' OR NEW.generation<=0
        OR NEW.first_registration_id IS NULL
        OR length(NEW.first_registration_id)=0
        OR NEW.intent_id IS NOT NULL))
    OR (NEW.regime_origin='cutover' AND (
        NEW.regime NOT IN ('transition','workspace') OR NEW.generation<=0
        OR NEW.first_registration_id IS NOT NULL))
    OR (NEW.regime_origin='legacy' AND (
        NEW.regime<>'legacy' OR NEW.generation<>0
        OR NEW.first_registration_id IS NOT NULL))
BEGIN SELECT RAISE(ABORT,'checkout regime origin does not match regime'); END;
CREATE TRIGGER checkout_regime_origin_monotonic BEFORE UPDATE ON checkout_regimes
WHEN (OLD.regime_origin='cutover' AND NEW.regime_origin<>'cutover')
    OR (OLD.regime_origin='first_registration'
        AND NEW.regime_origin<>'first_registration')
    OR (NEW.regime_origin='first_registration' AND (
        NEW.regime<>'workspace' OR NEW.generation<=0
        OR NEW.first_registration_id IS NULL
        OR length(NEW.first_registration_id)=0
        OR NEW.intent_id IS NOT NULL))
    OR (NEW.regime_origin='cutover' AND (
        NEW.regime NOT IN ('transition','workspace') OR NEW.generation<=0
        OR NEW.first_registration_id IS NOT NULL))
    OR (NEW.regime_origin='legacy' AND (
        NEW.regime<>'legacy' OR NEW.generation<>0
        OR NEW.first_registration_id IS NOT NULL))
BEGIN
    SELECT RAISE(ABORT,'checkout regime origin cannot revert or contradict regime');
END;
CREATE TABLE checkout_registration_provenance (
    physical_key TEXT PRIMARY KEY CHECK(length(physical_key)=64),
    binding_json TEXT,
    ever_registered INTEGER NOT NULL DEFAULT 1 CHECK(ever_registered=1),
    regime TEXT NOT NULL CHECK(regime IN ('legacy','transition','workspace')),
    regime_origin TEXT NOT NULL
        CHECK(regime_origin IN ('legacy','cutover','first_registration')),
    regime_generation INTEGER NOT NULL DEFAULT 0 CHECK(regime_generation>=0),
    marker_version INTEGER
        CHECK(marker_version IS NULL OR marker_version IN (1,2,3)),
    first_registration_id TEXT,
    cutover_intent_id TEXT,
    last_known_path TEXT,
    known_paths_json TEXT NOT NULL DEFAULT '[]',
    first_seen_at INTEGER NOT NULL CHECK(first_seen_at>=0),
    last_seen_at INTEGER NOT NULL CHECK(last_seen_at>=0),
    CHECK(last_seen_at >= first_seen_at),
    CHECK(
        (regime_origin='first_registration'
            AND regime='workspace'
            AND regime_generation>0
            AND (marker_version IS NULL OR marker_version=3)
            AND first_registration_id IS NOT NULL
            AND length(first_registration_id)>0
            AND cutover_intent_id IS NULL)
        OR
        (regime_origin='cutover'
            AND regime IN ('transition','workspace')
            AND regime_generation>0
            AND (marker_version IS NULL OR marker_version=2)
            AND first_registration_id IS NULL)
        OR
        (regime_origin='legacy'
            AND regime='legacy'
            AND regime_generation=0
            AND (marker_version IS NULL OR marker_version=1)
            AND first_registration_id IS NULL
            AND cutover_intent_id IS NULL)
    )
);
CREATE TRIGGER checkout_registration_provenance_monotonic
BEFORE UPDATE ON checkout_registration_provenance
WHEN NEW.regime_generation < OLD.regime_generation
    OR CASE NEW.regime WHEN 'legacy' THEN 0 WHEN 'transition' THEN 1 ELSE 2 END <
       CASE OLD.regime WHEN 'legacy' THEN 0 WHEN 'transition' THEN 1 ELSE 2 END
    OR (OLD.regime_origin='cutover' AND NEW.regime_origin<>'cutover')
    OR (OLD.regime_origin='first_registration'
        AND NEW.regime_origin<>'first_registration')
    OR NEW.first_seen_at > OLD.first_seen_at
BEGIN SELECT RAISE(ABORT,'checkout registration provenance cannot move backwards'); END;
CREATE TRIGGER checkout_registration_provenance_retained
BEFORE DELETE ON checkout_registration_provenance
BEGIN SELECT RAISE(ABORT,'checkout registration provenance must be retained'); END;
INSERT OR IGNORE INTO checkout_registration_provenance (
    physical_key,binding_json,ever_registered,regime,regime_origin,
    regime_generation,marker_version,first_registration_id,cutover_intent_id,
    last_known_path,known_paths_json,first_seen_at,last_seen_at
)
SELECT
    a.physical_key,
    a.binding_json,
    1,
    COALESCE(r.regime,'legacy'),
    CASE
        WHEN r.regime IN ('transition','workspace') THEN 'cutover'
        ELSE 'legacy'
    END,
    CASE
        WHEN r.regime IN ('transition','workspace')
            THEN MAX(COALESCE(r.generation,1),1)
        ELSE 0
    END,
    CASE
        WHEN r.regime IN ('transition','workspace') THEN 2
        WHEN a.marker_generation>0 THEN 1
        ELSE NULL
    END,
    NULL,
    CASE
        WHEN r.regime IN ('transition','workspace') THEN r.intent_id
        ELSE NULL
    END,
    COALESCE(c.canonical_path,r.canonical_path),
    CASE
        WHEN COALESCE(c.canonical_path,r.canonical_path) IS NOT NULL
            THEN json_array(COALESCE(c.canonical_path,r.canonical_path))
        ELSE '[]'
    END,
    MAX(0,COALESCE(c.created_at,r.updated_at,0)),
    MAX(
        0,
        COALESCE(c.created_at,r.updated_at,0),
        COALESCE(r.updated_at,c.updated_at,c.created_at,0)
    )
FROM authority_checkouts a
LEFT JOIN checkouts c ON c.checkout_id=a.checkout_id
LEFT JOIN checkout_regimes r ON r.physical_key=a.physical_key
WHERE length(a.physical_key)=64;
INSERT OR IGNORE INTO checkout_registration_provenance (
    physical_key,binding_json,ever_registered,regime,regime_origin,
    regime_generation,marker_version,first_registration_id,cutover_intent_id,
    last_known_path,known_paths_json,first_seen_at,last_seen_at
)
SELECT
    r.physical_key,
    NULL,
    1,
    r.regime,
    r.regime_origin,
    CASE
        WHEN r.regime IN ('transition','workspace')
            THEN MAX(COALESCE(r.generation,1),1)
        ELSE 0
    END,
    CASE
        WHEN r.regime IN ('transition','workspace') THEN 2
        ELSE NULL
    END,
    NULL,
    CASE
        WHEN r.regime IN ('transition','workspace') THEN r.intent_id
        ELSE NULL
    END,
    r.canonical_path,
    json_array(r.canonical_path),
    MAX(0,r.updated_at),
    MAX(0,r.updated_at)
FROM checkout_regimes r
WHERE length(r.physical_key)=64;
""",
    ),
)


KNOWLEDGE_MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(
        1,
        "knowledge_store_bootstrap",
        """
CREATE TABLE store_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
""",
    ),
    Migration(
        2,
        "local_lexical_generations",
        """
CREATE TABLE knowledge_sources (
    source_id TEXT PRIMARY KEY,
    checkout_id TEXT NOT NULL UNIQUE,
    canonical_path TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
    base_oid TEXT NOT NULL,
    active_generation TEXT,
    chunker_version TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE knowledge_generations (
    generation_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES knowledge_sources(source_id),
    state TEXT NOT NULL CHECK(state IN ('staging','active','superseded')),
    source_sequence INTEGER NOT NULL,
    document_count INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE knowledge_documents (
    document_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES knowledge_sources(source_id),
    relative_path TEXT NOT NULL,
    content_identity TEXT NOT NULL,
    mode TEXT NOT NULL,
    indexed_revision TEXT NOT NULL,
    generation_id TEXT NOT NULL,
    text TEXT NOT NULL,
    UNIQUE(source_id,relative_path)
);
CREATE TABLE knowledge_chunks (
    rowid INTEGER PRIMARY KEY,
    chunk_id TEXT NOT NULL UNIQUE,
    document_id TEXT NOT NULL REFERENCES knowledge_documents(document_id),
    source_id TEXT NOT NULL REFERENCES knowledge_sources(source_id),
    relative_path TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE VIRTUAL TABLE knowledge_fts USING fts5(
    relative_path,text,content='knowledge_chunks',content_rowid='rowid',
    tokenize='unicode61'
);
CREATE TABLE projection_jobs (
    job_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES knowledge_sources(source_id),
    target_sequence INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','running','completed','failed')),
    error_code TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE projection_cursors (
    checkout_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES knowledge_sources(source_id),
    event_sequence INTEGER NOT NULL,
    outbox_id INTEGER NOT NULL
);
""",
    ),
    Migration(
        3,
        "incremental_lexical_documents",
        """
CREATE INDEX knowledge_chunks_document ON knowledge_chunks(document_id);
""",
    ),
)


VECTOR_MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(
        1,
        "vector_store_bootstrap",
        """
CREATE TABLE store_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
""",
    ),
)


def _utc_timestamp_ms() -> int:
    return time.time_ns() // 1_000_000


def _iter_statements(sql: str) -> tuple[str, ...]:
    statements: list[str] = []
    pending = ""
    for line in sql.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statement = pending.strip()
            if statement:
                statements.append(statement)
            pending = ""
    if pending.strip():
        raise MigrationError("migration ends with an incomplete SQL statement")
    return tuple(statements)


def _validate_migration_set(migrations: tuple[Migration, ...]) -> None:
    versions = [migration.version for migration in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise MigrationError("migrations must be contiguous and start at version 1")
    if len({migration.name for migration in migrations}) != len(migrations):
        raise MigrationError("migration names must be unique")


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: tuple[Migration, ...] = CONTROL_MIGRATIONS,
) -> int:
    """Verify and transactionally apply all pending migrations.

    Applied SQL is immutable: changing the name or checksum of a numbered
    migration is rejected before any newer migration runs.
    """

    _validate_migration_set(migrations)
    with immediate_transaction(connection):
        connection.execute(_MIGRATION_TABLE_SQL)
        applied_rows = connection.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        known = {migration.version: migration for migration in migrations}
        for row in applied_rows:
            version = int(row["version"])
            migration = known.get(version)
            if migration is None:
                raise MigrationError(
                    f"database schema version {version} is newer than this build"
                )
            if row["name"] != migration.name or row["checksum"] != migration.checksum:
                raise MigrationError(f"migration {version} checksum does not match")
        applied_versions = {int(row["version"]) for row in applied_rows}

    for migration in migrations:
        if migration.version in applied_versions:
            continue
        with immediate_transaction(connection):
            already = connection.execute(
                "SELECT name, checksum FROM schema_migrations WHERE version = ?",
                (migration.version,),
            ).fetchone()
            if already is not None:
                if (
                    already["name"] != migration.name
                    or already["checksum"] != migration.checksum
                ):
                    raise MigrationError(
                        f"migration {migration.version} checksum does not match"
                    )
                continue
            for statement in _iter_statements(migration.sql):
                connection.execute(statement)
            connection.execute(
                """
                INSERT INTO schema_migrations(version, name, checksum, applied_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    migration.version,
                    migration.name,
                    migration.checksum,
                    _utc_timestamp_ms(),
                ),
            )
    return migrations[-1].version if migrations else 0


def current_schema_version(connection: sqlite3.Connection) -> int:
    """Return the applied version, or zero for an uninitialized database."""

    exists = connection.execute(
        """
        SELECT 1 FROM sqlite_schema
        WHERE type = 'table' AND name = 'schema_migrations'
        """
    ).fetchone()
    if exists is None:
        return 0
    row = connection.execute(
        "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
    ).fetchone()
    return int(row["version"])
