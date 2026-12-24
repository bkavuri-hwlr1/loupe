"""Account-wide ownership of a verified physical checkout (ADR 0010).

Kernel locks grant authority; records only explain it. No environment variable
selects this lock domain. The execution contract remains claim_backed_v1.
"""

from __future__ import annotations

import contextvars
import ctypes
import fcntl
import functools
import hashlib
import json
import os
import platform
import pwd
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from llm_cli.config.models import (
    DEFAULT_ISOLATED_SOURCE_MAX_PATHS,
    MAX_ISOLATED_SOURCE_PATHS,
)
from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.git.environment import run_git
from llm_cli.paths import reject_symlink_components
from llm_cli.workspace.installation import (
    InstallationIdentity,
    encode,
    private_directory,
    private_read,
    private_write,
    recovery_error,
    validate_peer_database,
    validate_private_directory_readonly,
)

if TYPE_CHECKING:
    from llm_cli.storage.control import ControlStore

SUPPORTED_FILESYSTEMS = frozenset(
    {"apfs", "hfs", "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "tmpfs", "overlay"}
)
IDLE_SECONDS = 30.0
# Handoffs must accommodate every configured isolated admission count, even
# when a different profile with a lower setting takes over the checkout.
HANDOFF_MAX_PATHS = MAX_ISOLATED_SOURCE_PATHS
SHARED_ADMISSION_MAX_PATHS = DEFAULT_ISOLATED_SOURCE_MAX_PATHS
_ACTIVE: contextvars.ContextVar[tuple[PhysicalAuthority, Path] | None] = (
    contextvars.ContextVar("physical_checkout_authority", default=None)
)

_MUTATION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "physical_mutation", default=None
)

_STORE_HELD: contextvars.ContextVar[tuple[str, int, int] | None] = (
    contextvars.ContextVar("common_git_store", default=None)
)

_REGIME_RANKS = {"legacy": 0, "transition": 1, "workspace": 2}
MARKER_VERSION_LEGACY = 1
MARKER_VERSION_CUTOVER = 2
MARKER_VERSION_FIRST_REGISTRATION = 3
FIRST_REGISTRATION_JOURNAL_VERSION = 1
PROVENANCE_VERSION = 1
INVENTORY_VERSION = 1
INVENTORY_MAX_BYTES = 4 * 1024 * 1024
MAX_PROVENANCE_PATHS = 32

RegimeOrigin = Literal["legacy", "cutover", "first_registration"]
CheckoutClassificationKind = Literal[
    "old", "missing", "moved", "pruned", "new", "ambiguous"
]

_FIRST_REGISTRATION_JOURNAL_KEYS = frozenset(
    {
        "version",
        "physical_key",
        "binding",
        "first_registration_id",
        "regime",
        "regime_origin",
        "regime_generation",
        "decided_at",
        "decided_by_profile",
        "decided_by_database_instance_id",
        "canonical_path",
    }
)
_V3_MARKER_KEYS = frozenset(
    {
        "version",
        "physical_key",
        "binding",
        "generation",
        "state",
        "execution_contract",
        "regime",
        "regime_origin",
        "regime_generation",
        "first_registration_id",
        "decided_at",
        "decided_by_profile",
        "decided_by_database_instance_id",
        "owner_profile",
        "database_instance_id",
        "daemon_boot",
        "checkout_id",
        "journal_id",
        "journal_kind",
    }
)
_V1_FORBIDDEN_KEYS = frozenset(
    {
        "regime",
        "regime_origin",
        "regime_generation",
        "regime_checkpoint",
        "regime_intent_id",
        "first_registration_id",
        "decided_at",
        "decided_by_profile",
        "decided_by_database_instance_id",
    }
)
_V2_FORBIDDEN_KEYS = frozenset(
    {
        "regime_origin",
        "first_registration_id",
        "decided_at",
        "decided_by_profile",
        "decided_by_database_instance_id",
    }
)
_ALLOWED_INVENTORY_TABLES = frozenset(
    {
        "sqlite_schema",
        "sqlite_master",
        "schema_migrations",
        "authority_installation",
        "authority_checkouts",
        "checkout_regimes",
        "checkout_registration_provenance",
        "legacy_claim_bindings",
        "authority_journals",
        "repositories",
        "checkouts",
        "repository_registration_provenance",
    }
)


def _is_hex64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _valid_binding(binding: object) -> bool:
    if not isinstance(binding, dict):
        return False
    if binding.get("version") != 1 or binding.get("object_format") not in {
        "sha1",
        "sha256",
    }:
        return False
    for name in ("root", "admin", "common"):
        entry = binding.get(name)
        if not isinstance(entry, dict):
            return False
        for key in ("dev", "ino", "birth_ns", "generation"):
            val = entry.get(key)
            if type(val) is not int or val < 0:
                return False
    return True


def _binding_physical_key(binding: dict[str, Any]) -> str:
    return hashlib.sha256(
        encode(
            {key: binding[key] for key in ("version", "root", "admin", "object_format")}
        )
    ).hexdigest()


def _peer_db_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    trigger_name: str | None,
) -> int:
    """Permit strictly read-only SELECTs against registration metadata tables only."""
    del arg2, db_name, trigger_name
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        if arg1 is not None and arg1.lower() in _ALLOWED_INVENTORY_TABLES:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def _merge_paths(
    existing: Sequence[str], addition: str | None = None
) -> tuple[str, ...]:
    ordered: list[str] = []
    seen: set[str] = set()
    for item in existing:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    if addition is not None and addition not in seen:
        seen.add(addition)
        ordered.append(addition)
    if len(ordered) > MAX_PROVENANCE_PATHS:
        ordered = [ordered[0], *ordered[-(MAX_PROVENANCE_PATHS - 1) :]]
    return tuple(ordered)


@dataclass(frozen=True, slots=True)
class AuthorityMarker:
    version: int
    physical_key: str
    binding: dict[str, Any]
    generation: int
    state: str
    execution_contract: str
    regime: str
    regime_origin: RegimeOrigin
    regime_generation: int
    owner_profile: str
    database_instance_id: str
    daemon_boot: str
    checkout_id: str | None
    journal_id: str | None
    journal_kind: str | None
    regime_intent_id: str | None = None
    regime_checkpoint: str | None = None
    first_registration_id: str | None = None
    decided_at: int | None = None
    decided_by_profile: str | None = None
    decided_by_database_instance_id: str | None = None


@dataclass(frozen=True, slots=True)
class CheckoutProvenance:
    version: int
    physical_key: str
    binding: dict[str, Any]
    ever_registered: bool
    regime: str
    regime_origin: RegimeOrigin
    regime_generation: int
    marker_version: int | None
    first_registration_id: str | None
    cutover_intent_id: str | None
    first_seen_at: int
    first_profile: str | None
    first_database_instance_id: str | None
    last_seen_at: int
    last_profile: str | None
    last_database_instance_id: str | None
    last_known_path: str | None
    known_paths: tuple[str, ...]
    last_marker_generation: int
    marker_pruned: bool
    pruned_at: int | None
    pruned_by_profile: str | None
    pruned_by_database_instance_id: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "physical_key": self.physical_key,
            "binding": self.binding,
            "ever_registered": self.ever_registered,
            "regime": self.regime,
            "regime_origin": self.regime_origin,
            "regime_generation": self.regime_generation,
            "marker_version": self.marker_version,
            "first_registration_id": self.first_registration_id,
            "cutover_intent_id": self.cutover_intent_id,
            "first_seen_at": self.first_seen_at,
            "first_profile": self.first_profile,
            "first_database_instance_id": self.first_database_instance_id,
            "last_seen_at": self.last_seen_at,
            "last_profile": self.last_profile,
            "last_database_instance_id": self.last_database_instance_id,
            "last_known_path": self.last_known_path,
            "known_paths": list(self.known_paths),
            "last_marker_generation": self.last_marker_generation,
            "marker_pruned": self.marker_pruned,
            "pruned_at": self.pruned_at,
            "pruned_by_profile": self.pruned_by_profile,
            "pruned_by_database_instance_id": self.pruned_by_database_instance_id,
        }


@dataclass(frozen=True, slots=True)
class CheckoutClassification:
    classification: CheckoutClassificationKind
    is_new: bool
    physical_key: str | None
    canonical_path: str | None
    regime: str
    regime_origin: RegimeOrigin
    regime_generation: int
    marker_version: int | None
    first_registration_id: str | None
    requires_recovery: bool
    reasons: tuple[str, ...]
    previous_paths: tuple[str, ...]
    provenance: dict[str, Any] | None
    unresolved_registrations: tuple[dict[str, Any], ...]
    inventory_issues: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "is_new": self.is_new,
            "physical_key": self.physical_key,
            "canonical_path": self.canonical_path,
            "regime": self.regime,
            "regime_origin": self.regime_origin,
            "regime_generation": self.regime_generation,
            "marker_version": self.marker_version,
            "first_registration_id": self.first_registration_id,
            "requires_recovery": self.requires_recovery,
            "reasons": list(self.reasons),
            "previous_paths": list(self.previous_paths),
            "provenance": self.provenance,
            "unresolved_registrations": list(self.unresolved_registrations),
            "inventory_issues": list(self.inventory_issues),
        }


def parse_authority_marker(raw: dict[str, Any]) -> AuthorityMarker:
    """Validate and parse a checksummed authority marker (v1, v2, or v3)."""
    if not isinstance(raw, dict):
        raise recovery_error("authority marker is not an object")
    version = raw.get("version")
    physical_key = raw.get("physical_key")
    binding = raw.get("binding")
    generation = raw.get("generation")
    state = raw.get("state")
    contract = raw.get("execution_contract")
    owner_profile = raw.get("owner_profile")
    database_instance_id = raw.get("database_instance_id")
    daemon_boot = raw.get("daemon_boot")
    checkout_id = raw.get("checkout_id")
    journal_id = raw.get("journal_id")
    journal_kind = raw.get("journal_kind")
    if (
        not _is_hex64(physical_key)
        or not _valid_binding(binding)
        or _binding_physical_key(cast(dict[str, Any], binding)) != physical_key
        or type(generation) is not int
        or generation < 1
        or state not in {"clean", "dirty", "attention"}
        or not isinstance(owner_profile, str)
        or not owner_profile
        or not isinstance(database_instance_id, str)
        or not database_instance_id
        or not isinstance(daemon_boot, str)
        or not daemon_boot
        or (checkout_id is not None and not isinstance(checkout_id, str))
        or (journal_id is not None and not isinstance(journal_id, str))
        or (journal_kind is not None and not isinstance(journal_kind, str))
        or (state == "clean" and (journal_id is not None or journal_kind is not None))
    ):
        raise recovery_error("authority marker is corrupt or unsupported")
    assert isinstance(physical_key, str)
    assert isinstance(binding, dict)
    assert isinstance(state, str)
    if version == MARKER_VERSION_LEGACY:
        if contract != "claim_backed_v1" or any(k in raw for k in _V1_FORBIDDEN_KEYS):
            raise recovery_error("legacy v1 authority marker is malformed")
        return AuthorityMarker(
            version=MARKER_VERSION_LEGACY,
            physical_key=physical_key,
            binding=binding,
            generation=generation,
            state=state,
            execution_contract="claim_backed_v1",
            regime="legacy",
            regime_origin="legacy",
            regime_generation=0,
            owner_profile=owner_profile,
            database_instance_id=database_instance_id,
            daemon_boot=daemon_boot,
            checkout_id=checkout_id,
            journal_id=journal_id,
            journal_kind=journal_kind,
        )
    if version == MARKER_VERSION_CUTOVER:
        regime = raw.get("regime")
        regime_generation = raw.get("regime_generation")
        regime_checkpoint = raw.get("regime_checkpoint")
        regime_intent_id = raw.get("regime_intent_id")
        if (
            regime not in {"transition", "workspace"}
            or type(regime_generation) is not int
            or regime_generation <= 0
            or not isinstance(regime_checkpoint, str)
            or len(regime_checkpoint) != 64
            or not isinstance(regime_intent_id, str)
            or not regime_intent_id
            or contract
            != ("workspace_v1" if regime == "workspace" else "transition_v1")
            or any(k in raw for k in _V2_FORBIDDEN_KEYS)
        ):
            raise recovery_error("cutover v2 authority marker is malformed")
        assert isinstance(regime, str)
        return AuthorityMarker(
            version=MARKER_VERSION_CUTOVER,
            physical_key=physical_key,
            binding=binding,
            generation=generation,
            state=state,
            execution_contract=cast(str, contract),
            regime=regime,
            regime_origin="cutover",
            regime_generation=regime_generation,
            owner_profile=owner_profile,
            database_instance_id=database_instance_id,
            daemon_boot=daemon_boot,
            checkout_id=checkout_id,
            journal_id=journal_id,
            journal_kind=journal_kind,
            regime_intent_id=regime_intent_id,
            regime_checkpoint=regime_checkpoint,
        )
    if version == MARKER_VERSION_FIRST_REGISTRATION:
        regime = raw.get("regime")
        regime_origin = raw.get("regime_origin")
        regime_generation = raw.get("regime_generation")
        first_registration_id = raw.get("first_registration_id")
        decided_at = raw.get("decided_at")
        decided_by_profile = raw.get("decided_by_profile")
        decided_by_db = raw.get("decided_by_database_instance_id")
        if (
            set(raw.keys()) != _V3_MARKER_KEYS
            or regime != "workspace"
            or regime_origin != "first_registration"
            or contract != "workspace_v1"
            or type(regime_generation) is not int
            or regime_generation <= 0
            or not isinstance(first_registration_id, str)
            or not (1 <= len(first_registration_id) <= 128)
            or type(decided_at) is not int
            or decided_at < 0
            or not isinstance(decided_by_profile, str)
            or not decided_by_profile
            or not isinstance(decided_by_db, str)
            or not decided_by_db
        ):
            raise recovery_error("first-registration v3 authority marker is malformed")
        return AuthorityMarker(
            version=MARKER_VERSION_FIRST_REGISTRATION,
            physical_key=physical_key,
            binding=binding,
            generation=generation,
            state=state,
            execution_contract="workspace_v1",
            regime="workspace",
            regime_origin="first_registration",
            regime_generation=regime_generation,
            owner_profile=owner_profile,
            database_instance_id=database_instance_id,
            daemon_boot=daemon_boot,
            checkout_id=checkout_id,
            journal_id=journal_id,
            journal_kind=journal_kind,
            first_registration_id=first_registration_id,
            decided_at=decided_at,
            decided_by_profile=decided_by_profile,
            decided_by_database_instance_id=decided_by_db,
        )
    raise recovery_error("authority marker version is unsupported")


def build_first_registration_marker(
    *,
    physical_key: str,
    binding: dict[str, Any],
    generation: int,
    state: str,
    regime_generation: int,
    first_registration_id: str,
    decided_at: int,
    decided_by_profile: str,
    decided_by_database_instance_id: str,
    owner_profile: str,
    database_instance_id: str,
    daemon_boot: str,
    checkout_id: str | None = None,
    journal_id: str | None = None,
    journal_kind: str | None = None,
) -> dict[str, Any]:
    """Construct and validate an in-memory v3 first-registration marker payload.

    This helper performs no filesystem writes; v3 writing is deferred to G7.
    """
    payload: dict[str, Any] = {
        "version": MARKER_VERSION_FIRST_REGISTRATION,
        "physical_key": physical_key,
        "binding": binding,
        "generation": generation,
        "state": state,
        "execution_contract": "workspace_v1",
        "regime": "workspace",
        "regime_origin": "first_registration",
        "regime_generation": regime_generation,
        "first_registration_id": first_registration_id,
        "decided_at": decided_at,
        "decided_by_profile": decided_by_profile,
        "decided_by_database_instance_id": decided_by_database_instance_id,
        "owner_profile": owner_profile,
        "database_instance_id": database_instance_id,
        "daemon_boot": daemon_boot,
        "checkout_id": checkout_id,
        "journal_id": journal_id,
        "journal_kind": journal_kind,
    }
    parse_authority_marker(payload)
    return payload


def parse_first_registration_journal(
    raw: dict[str, Any],
    *,
    expected_key: str | None = None,
    expected_binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a checksummed on-disk first-registration decision journal."""
    if not isinstance(raw, dict):
        raise recovery_error("first-registration journal is not an object")
    if set(raw.keys()) != _FIRST_REGISTRATION_JOURNAL_KEYS:
        raise recovery_error("first-registration journal has invalid structure")
    version = raw.get("version")
    physical_key = raw.get("physical_key")
    binding = raw.get("binding")
    first_registration_id = raw.get("first_registration_id")
    regime = raw.get("regime")
    regime_origin = raw.get("regime_origin")
    regime_generation = raw.get("regime_generation")
    decided_at = raw.get("decided_at")
    decided_by_profile = raw.get("decided_by_profile")
    decided_by_db = raw.get("decided_by_database_instance_id")
    canonical_path = raw.get("canonical_path")
    if (
        version != FIRST_REGISTRATION_JOURNAL_VERSION
        or not _is_hex64(physical_key)
        or not _valid_binding(binding)
        or _binding_physical_key(cast(dict[str, Any], binding)) != physical_key
        or not isinstance(first_registration_id, str)
        or not (1 <= len(first_registration_id) <= 128)
        or regime != "workspace"
        or regime_origin != "first_registration"
        or type(regime_generation) is not int
        or regime_generation <= 0
        or type(decided_at) is not int
        or decided_at < 0
        or not isinstance(decided_by_profile, str)
        or not decided_by_profile
        or not isinstance(decided_by_db, str)
        or not decided_by_db
        or not isinstance(canonical_path, str)
        or not Path(canonical_path).is_absolute()
    ):
        raise recovery_error("first-registration journal is corrupt or unsupported")
    if (expected_key is not None and physical_key != expected_key) or (
        expected_binding is not None and binding != expected_binding
    ):
        raise LlmCoordError(
            ErrorCode.CHECKOUT_IDENTITY_CHANGED,
            "first-registration journal identity does not match physical checkout",
        )
    return dict(raw)


def build_first_registration_journal(
    *,
    physical_key: str,
    binding: dict[str, Any],
    first_registration_id: str,
    decided_at: int,
    decided_by_profile: str,
    decided_by_database_instance_id: str,
    canonical_path: str,
    regime_generation: int = 1,
) -> dict[str, Any]:
    """Construct and validate a durable first-registration decision journal."""
    payload: dict[str, Any] = {
        "version": FIRST_REGISTRATION_JOURNAL_VERSION,
        "physical_key": physical_key,
        "binding": binding,
        "first_registration_id": first_registration_id,
        "regime": "workspace",
        "regime_origin": "first_registration",
        "regime_generation": regime_generation,
        "decided_at": decided_at,
        "decided_by_profile": decided_by_profile,
        "decided_by_database_instance_id": decided_by_database_instance_id,
        "canonical_path": canonical_path,
    }
    return parse_first_registration_journal(
        payload, expected_key=physical_key, expected_binding=binding
    )


def _first_registration_checkpoint(decision: dict[str, Any]) -> str:
    """Deterministic 64-hex digest of an immutable first-registration decision."""
    return hashlib.sha256(
        encode(
            {
                "version": FIRST_REGISTRATION_JOURNAL_VERSION,
                "physical_key": decision["physical_key"],
                "first_registration_id": decision["first_registration_id"],
                "regime": "workspace",
                "regime_origin": "first_registration",
                "regime_generation": decision["regime_generation"],
                "decided_at": decision["decided_at"],
                "decided_by_profile": decision["decided_by_profile"],
                "decided_by_database_instance_id": decision[
                    "decided_by_database_instance_id"
                ],
            }
        )
    ).hexdigest()


def _first_registration_decision_matches(
    left: dict[str, Any], right: dict[str, Any]
) -> bool:
    keys = (
        "physical_key",
        "binding",
        "first_registration_id",
        "regime",
        "regime_origin",
        "regime_generation",
        "decided_at",
        "decided_by_profile",
        "decided_by_database_instance_id",
    )
    return all(left.get(key) == right.get(key) for key in keys)


def parse_provenance_record(
    raw: dict[str, Any], *, expected_key: str | None = None
) -> CheckoutProvenance:
    """Validate and parse an account-wide per-physical-key provenance record."""
    if not isinstance(raw, dict):
        raise recovery_error("checkout provenance record is not an object")
    version = raw.get("version")
    physical_key = raw.get("physical_key")
    binding = raw.get("binding")
    ever_registered = raw.get("ever_registered")
    regime = raw.get("regime")
    regime_origin = raw.get("regime_origin")
    regime_generation = raw.get("regime_generation")
    marker_version = raw.get("marker_version")
    first_registration_id = raw.get("first_registration_id")
    cutover_intent_id = raw.get("cutover_intent_id")
    first_seen_at = raw.get("first_seen_at")
    first_profile = raw.get("first_profile")
    first_db = raw.get("first_database_instance_id")
    last_seen_at = raw.get("last_seen_at")
    last_profile = raw.get("last_profile")
    last_db = raw.get("last_database_instance_id")
    last_known_path = raw.get("last_known_path")
    known_paths = raw.get("known_paths")
    last_marker_generation = raw.get("last_marker_generation")
    marker_pruned = raw.get("marker_pruned")
    pruned_at = raw.get("pruned_at")
    pruned_by_profile = raw.get("pruned_by_profile")
    pruned_by_db = raw.get("pruned_by_database_instance_id")
    if (
        version != PROVENANCE_VERSION
        or not _is_hex64(physical_key)
        or (expected_key is not None and physical_key != expected_key)
        or not _valid_binding(binding)
        or _binding_physical_key(cast(dict[str, Any], binding)) != physical_key
        or ever_registered is not True
        or regime not in {"legacy", "transition", "workspace"}
        or regime_origin not in {"legacy", "cutover", "first_registration"}
        or type(regime_generation) is not int
        or regime_generation < 0
        or (marker_version is not None and marker_version not in {1, 2, 3})
        or (
            first_registration_id is not None
            and (
                not isinstance(first_registration_id, str)
                or not (1 <= len(first_registration_id) <= 128)
            )
        )
        or (
            cutover_intent_id is not None
            and (not isinstance(cutover_intent_id, str) or not cutover_intent_id)
        )
        or type(first_seen_at) is not int
        or first_seen_at < 0
        or (
            first_profile is not None
            and (not isinstance(first_profile, str) or not first_profile)
        )
        or (first_db is not None and (not isinstance(first_db, str) or not first_db))
        or type(last_seen_at) is not int
        or last_seen_at < first_seen_at
        or (
            last_profile is not None
            and (not isinstance(last_profile, str) or not last_profile)
        )
        or (last_db is not None and (not isinstance(last_db, str) or not last_db))
        or (
            last_known_path is not None
            and (
                not isinstance(last_known_path, str)
                or not Path(last_known_path).is_absolute()
            )
        )
        or not isinstance(known_paths, list)
        or any(
            not isinstance(item, str) or not Path(item).is_absolute()
            for item in known_paths
        )
        or type(last_marker_generation) is not int
        or last_marker_generation < 0
        or not isinstance(marker_pruned, bool)
        or (pruned_at is not None and (type(pruned_at) is not int or pruned_at < 0))
        or (
            pruned_by_profile is not None
            and (not isinstance(pruned_by_profile, str) or not pruned_by_profile)
        )
        or (
            pruned_by_db is not None
            and (not isinstance(pruned_by_db, str) or not pruned_by_db)
        )
    ):
        raise recovery_error("checkout provenance record is corrupt or unsupported")
    if regime_origin == "legacy":
        if (
            regime != "legacy"
            or regime_generation != 0
            or marker_version not in {None, 1}
            or first_registration_id is not None
            or cutover_intent_id is not None
        ):
            raise recovery_error("legacy provenance record is inconsistent")
    elif regime_origin == "cutover":
        if (
            regime not in {"transition", "workspace"}
            or regime_generation <= 0
            or marker_version not in {None, 2}
            or first_registration_id is not None
        ):
            raise recovery_error("cutover provenance record is inconsistent")
    else:
        if (
            regime != "workspace"
            or regime_generation <= 0
            or marker_version not in {None, 3}
            or not first_registration_id
            or cutover_intent_id is not None
        ):
            raise recovery_error("first-registration provenance record is inconsistent")
    if marker_pruned and (
        regime != "legacy" or pruned_at is None or pruned_by_profile is None
    ):
        raise recovery_error("pruned provenance record is inconsistent")
    assert isinstance(physical_key, str)
    assert isinstance(binding, dict)
    assert isinstance(regime, str)
    return CheckoutProvenance(
        version=PROVENANCE_VERSION,
        physical_key=physical_key,
        binding=binding,
        ever_registered=True,
        regime=regime,
        regime_origin=cast(RegimeOrigin, regime_origin),
        regime_generation=regime_generation,
        marker_version=marker_version,
        first_registration_id=first_registration_id,
        cutover_intent_id=cutover_intent_id,
        first_seen_at=first_seen_at,
        first_profile=first_profile,
        first_database_instance_id=first_db,
        last_seen_at=last_seen_at,
        last_profile=last_profile,
        last_database_instance_id=last_db,
        last_known_path=last_known_path,
        known_paths=tuple(known_paths),
        last_marker_generation=last_marker_generation,
        marker_pruned=marker_pruned,
        pruned_at=pruned_at,
        pruned_by_profile=pruned_by_profile,
        pruned_by_database_instance_id=pruned_by_db,
    )


def _merge_provenance(
    existing: CheckoutProvenance | None,
    *,
    physical_key: str,
    binding: dict[str, Any],
    regime: str,
    regime_origin: RegimeOrigin,
    regime_generation: int,
    marker_version: int | None,
    first_registration_id: str | None,
    cutover_intent_id: str | None,
    marker_generation: int,
    profile: str | None,
    database_instance_id: str | None,
    checkout_path: str | None,
    now: int,
    marker_pruned: bool = False,
    pruned_by_profile: str | None = None,
    pruned_by_database_instance_id: str | None = None,
) -> CheckoutProvenance:
    if existing is not None:
        if existing.physical_key != physical_key or existing.binding != binding:
            raise recovery_error("checkout provenance binding does not match")
        if _REGIME_RANKS[regime] < _REGIME_RANKS[existing.regime]:
            raise recovery_error("checkout provenance regime cannot move backwards")
        if (
            (existing.regime_origin == "cutover" and regime_origin != "cutover")
            or (
                existing.regime_origin == "first_registration"
                and regime_origin != "first_registration"
            )
            or (
                existing.regime_origin == "legacy"
                and regime_origin == "first_registration"
            )
        ):
            raise recovery_error("checkout provenance origin contradicts prior history")
        if regime_generation < existing.regime_generation:
            raise recovery_error(
                "checkout provenance regime generation cannot move backwards"
            )
        first_seen_at = existing.first_seen_at
        first_profile = existing.first_profile or profile
        first_db = existing.first_database_instance_id or database_instance_id
        last_seen_at = max(existing.last_seen_at, now)
        known_paths = _merge_paths(existing.known_paths, checkout_path)
        last_known_path = (
            checkout_path if checkout_path is not None else existing.last_known_path
        )
        last_marker_generation = max(existing.last_marker_generation, marker_generation)
        effective_marker_version = (
            marker_version if marker_version is not None else existing.marker_version
        )
        effective_cutover = (
            cutover_intent_id
            if cutover_intent_id is not None
            else existing.cutover_intent_id
        )
        effective_first_reg = (
            first_registration_id
            if first_registration_id is not None
            else existing.first_registration_id
        )
        pruned_at: int | None
        if marker_pruned:
            effective_pruned = True
            pruned_at = now
            eff_pruned_profile = pruned_by_profile
            eff_pruned_db = pruned_by_database_instance_id
        else:
            effective_pruned = False
            pruned_at = existing.pruned_at
            eff_pruned_profile = existing.pruned_by_profile
            eff_pruned_db = existing.pruned_by_database_instance_id
    else:
        first_seen_at = now
        first_profile = profile
        first_db = database_instance_id
        last_seen_at = now
        known_paths = _merge_paths((), checkout_path)
        last_known_path = checkout_path
        last_marker_generation = marker_generation
        effective_marker_version = marker_version
        effective_cutover = cutover_intent_id
        effective_first_reg = first_registration_id
        effective_pruned = marker_pruned
        pruned_at = now if marker_pruned else None
        eff_pruned_profile = pruned_by_profile if marker_pruned else None
        eff_pruned_db = pruned_by_database_instance_id if marker_pruned else None
    merged = CheckoutProvenance(
        version=PROVENANCE_VERSION,
        physical_key=physical_key,
        binding=binding,
        ever_registered=True,
        regime=regime,
        regime_origin=regime_origin,
        regime_generation=regime_generation,
        marker_version=effective_marker_version,
        first_registration_id=effective_first_reg,
        cutover_intent_id=effective_cutover,
        first_seen_at=first_seen_at,
        first_profile=first_profile,
        first_database_instance_id=first_db,
        last_seen_at=last_seen_at,
        last_profile=profile or (existing.last_profile if existing else None),
        last_database_instance_id=(
            database_instance_id
            or (existing.last_database_instance_id if existing else None)
        ),
        last_known_path=last_known_path,
        known_paths=known_paths,
        last_marker_generation=last_marker_generation,
        marker_pruned=effective_pruned,
        pruned_at=pruned_at,
        pruned_by_profile=eff_pruned_profile,
        pruned_by_database_instance_id=eff_pruned_db,
    )
    return parse_provenance_record(merged.to_dict(), expected_key=physical_key)


def checkpoint_source_paths(
    root: Path, *, max_paths: int, operation: str
) -> tuple[str, ...]:
    from llm_cli.workspace.isolated import listed_source_paths

    # A listing past Git's byte or time budget refuses with ``budget`` named.
    paths = listed_source_paths(root, operation=operation)
    if len(paths) > max_paths:
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            f"{operation} observed {len(paths)} source paths, exceeding its "
            f"{max_paths}-path limit; reduce the source path count",
            {"source_paths": len(paths), "limit": max_paths},
        )
    return paths


def check_shared_admission(root: Path) -> None:
    checkpoint_source_paths(
        root, max_paths=SHARED_ADMISSION_MAX_PATHS, operation="shared session admission"
    )


def marker_origin(marker: dict[str, Any] | None) -> RegimeOrigin:
    if marker is None or marker.get("version") == MARKER_VERSION_LEGACY:
        return "legacy"
    if marker.get("version") == MARKER_VERSION_CUTOVER:
        return "cutover"
    if marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION:
        return "first_registration"
    raise recovery_error("authority marker version is unsupported")


def _marker_regime(marker: dict[str, Any] | None) -> dict[str, Any]:
    if marker is None or marker.get("version") == MARKER_VERSION_LEGACY:
        return {
            "regime": "legacy",
            "generation": 0,
            "intent_id": None,
            "checkpoint": None,
            "regime_origin": "legacy",
            "first_registration_id": None,
        }
    if marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION:
        return {
            "regime": "workspace",
            "generation": marker["regime_generation"],
            "intent_id": None,
            "checkpoint": None,
            "regime_origin": "first_registration",
            "first_registration_id": marker["first_registration_id"],
        }
    return {
        "regime": marker["regime"],
        "generation": marker["regime_generation"],
        "intent_id": marker["regime_intent_id"],
        "checkpoint": marker["regime_checkpoint"],
        "regime_origin": "cutover",
        "first_registration_id": None,
    }


def _supported_marker(marker: dict[str, Any]) -> bool:
    try:
        parse_authority_marker(marker)
    except LlmCoordError:
        return False
    return True


def account_authority_root() -> Path:
    """Fixed account-home root, independent of HOME, profile and XDG settings."""
    return (
        Path(pwd.getpwuid(os.geteuid()).pw_dir)
        / ".llm-coord"
        / "physical-authority"
        / "v1"
    )


def process_start_identity(pid: int) -> str:
    if sys.platform.startswith("linux"):
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return (
            "linux:"
            + Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            + ":"
            + fields[19]
        )
    if sys.platform == "darwin":
        buffer = ctypes.create_string_buffer(136)
        library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        if library.proc_pidinfo(pid, 3, 0, buffer, len(buffer)) != len(buffer):
            raise recovery_error("process start identity cannot be verified")
        seconds = int.from_bytes(buffer.raw[120:128], sys.byteorder)
        micros = int.from_bytes(buffer.raw[128:136], sys.byteorder)
        return f"darwin:{seconds}:{micros}"
    raise recovery_error("this platform has no verified process-start identity")


def _filesystem(path: Path) -> str:
    if sys.platform == "darwin":
        buffer = ctypes.create_string_buffer(4096)
        library = ctypes.CDLL(None, use_errno=True)
        # Darwin's x86_64 dlsym("statfs") exposes the legacy ABI, whose
        # f_fstypename starts at 104. Match the modern SDK layout (offset 72)
        # explicitly there; arm64 exposes that layout through plain statfs.
        symbol = "statfs$INODE64" if platform.machine() == "x86_64" else "statfs"
        try:
            statfs = getattr(library, symbol)
        except AttributeError as exc:
            raise recovery_error("authority filesystem cannot be verified") from exc
        statfs.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        statfs.restype = ctypes.c_int
        if statfs(os.fsencode(path), buffer) != 0:
            raise recovery_error("authority filesystem cannot be verified")
        return buffer.raw[72:88].split(b"\0", 1)[0].decode("ascii")
    if sys.platform.startswith("linux"):
        escapes = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
        matches: list[tuple[int, int, str]] = []
        for index, line in enumerate(
            Path("/proc/self/mountinfo").read_text().splitlines()
        ):
            before, after = line.split(" - ", 1)
            raw_mount = re.sub(
                r"\\(040|011|012|134)",
                lambda match: escapes[match.group(1)],
                before.split()[4],
            )
            mount = Path(raw_mount)
            if path == mount or path.is_relative_to(mount):
                matches.append((len(mount.parts), index, after.split()[0]))
        if matches:
            return max(matches)[2]
    raise recovery_error("authority filesystem semantics are unknown")


def _identity(status: os.stat_result) -> dict[str, int]:
    return {
        "dev": status.st_dev,
        "ino": status.st_ino,
        "birth_ns": int(getattr(status, "st_birthtime", 0) * 1_000_000_000),
        "generation": int(getattr(status, "st_gen", 0)),
    }


def _open_directory(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    status = os.fstat(fd)
    if status.st_uid != os.geteuid() or not stat.S_ISDIR(status.st_mode):
        os.close(fd)
        raise recovery_error("checkout administration must be owned by this account")
    return fd


def _admin_text(directory: int, name: str) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 4096:
            raise ValueError("Git administration pointer is not bounded regular text")
        data = os.read(fd, 4097)
        after = os.fstat(fd)
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if len(data) != before.st_size or any(
            getattr(before, key) != getattr(observed, key)
            for observed in (after, named)
            for key in fields
        ):
            raise ValueError("Git administration pointer changed while read")
        return data.decode().strip()
    finally:
        os.close(fd)


_StatSignature = tuple[int, int, int, int, int, int]


def _entry_signature(directory: int, name: str) -> _StatSignature | None:
    try:
        status = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return None
    return (
        stat.S_IFMT(status.st_mode),
        status.st_dev,
        status.st_ino,
        status.st_size,
        status.st_mtime_ns,
        status.st_ctime_ns,
    )


@dataclass
class PhysicalCheckout:
    root: Path
    admin: Path
    common: Path
    binding: dict[str, Any]
    key: str
    store_key: str
    descriptors: tuple[int, int, int]
    head_stat: _StatSignature | None = None
    config_stat: tuple[_StatSignature | None, _StatSignature | None] | None = None

    @classmethod
    def inspect(cls, supplied: Path) -> PhysicalCheckout:
        descriptors: list[int] = []
        try:
            root = supplied.resolve(strict=True)
            descriptors.append(_open_directory(root))
            data = run_git(
                root,
                [
                    "rev-parse",
                    "--path-format=absolute",
                    "--show-toplevel",
                    "--git-dir",
                    "--git-common-dir",
                    "--show-object-format",
                ],
            )
            assert isinstance(data.stdout, str)
            actual, admin_name, common_name, object_format = (
                data.stdout.strip().splitlines()
            )
            if Path(actual).resolve(strict=True) != root:
                raise ValueError("checkout root differs from Git root")
            admin = Path(admin_name).resolve(strict=True)
            common = Path(common_name).resolve(strict=True)
            if (root / ".git").is_symlink():
                raise ValueError("Git administration is a symlink")
            descriptors.extend((_open_directory(admin), _open_directory(common)))
            for directory in (root, admin, common):
                filesystem = _filesystem(directory)
                if filesystem not in SUPPORTED_FILESYSTEMS:
                    raise recovery_error(
                        "checkout and Git administration require a supported local "
                        f"filesystem; detected {filesystem!r}; supported: "
                        + ", ".join(sorted(SUPPORTED_FILESYSTEMS)),
                        filesystem=filesystem,
                        supported_filesystems=sorted(SUPPORTED_FILESYSTEMS),
                    )
            if admin != root / ".git" and not (root / ".git").is_file():
                raise ValueError("Git administration pointer is not a regular file")
            if object_format not in {"sha1", "sha256"}:
                raise ValueError("unknown Git object format")
            binding: dict[str, Any] = {
                "version": 1,
                "root": _identity(os.fstat(descriptors[0])),
                "admin": _identity(os.fstat(descriptors[1])),
                "common": _identity(os.fstat(descriptors[2])),
                "object_format": object_format,
            }
            key = hashlib.sha256(
                encode(
                    {
                        k: binding[k]
                        for k in ("version", "root", "admin", "object_format")
                    }
                )
            ).hexdigest()
            store_key = hashlib.sha256(
                encode({"version": 1, "common": binding["common"]})
            ).hexdigest()
            head_stat = _entry_signature(descriptors[1], "HEAD")
            config_stat = (
                _entry_signature(descriptors[2], "config"),
                _entry_signature(descriptors[1], "config.worktree")
                if admin != common
                else None,
            )
            result = cls(
                root,
                admin,
                common,
                binding,
                key,
                store_key,
                (descriptors[0], descriptors[1], descriptors[2]),
                head_stat,
                config_stat,
            )
            result.validate()
            return result
        except Exception as exc:
            for fd in descriptors:
                os.close(fd)
            if isinstance(exc, LlmCoordError):
                raise
            raise LlmCoordError(
                ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                "physical checkout binding could not be verified",
            ) from exc

    def validate(self) -> None:
        try:
            for path, descriptor, name in zip(
                (self.root, self.admin, self.common),
                self.descriptors,
                ("root", "admin", "common"),
                strict=True,
            ):
                if (
                    path.is_symlink()
                    or _identity(path.lstat()) != self.binding[name]
                    or _identity(os.fstat(descriptor)) != self.binding[name]
                ):
                    raise ValueError("physical identity changed")
            if self.admin != self.root / ".git":
                pointer = _admin_text(self.descriptors[0], ".git")
                if not pointer.startswith("gitdir: "):
                    raise ValueError("linked administration pointer changed")
                destination = Path(pointer.removeprefix("gitdir: "))
                if not destination.is_absolute():
                    destination = self.root / destination
                if destination.resolve(strict=True) != self.admin:
                    raise ValueError("Git administration pointer changed")
                if self.admin != self.common:
                    back_pointer = Path(_admin_text(self.descriptors[1], "gitdir"))
                    if not back_pointer.is_absolute():
                        back_pointer = self.admin / back_pointer
                    if back_pointer.resolve(strict=True) != self.root / ".git":
                        raise ValueError("linked administration relationship changed")
            elif not (self.root / ".git").is_dir():
                raise ValueError("Git administration changed")
            try:
                common_pointer = Path(_admin_text(self.descriptors[1], "commondir"))
            except FileNotFoundError:
                if self.admin != self.common:
                    raise ValueError(
                        "Git common administration pointer is missing"
                    ) from None
            else:
                if self.admin == self.common and self.admin != self.root / ".git":
                    raise ValueError("standalone administration has a common pointer")
                destination = (
                    common_pointer
                    if common_pointer.is_absolute()
                    else self.admin / common_pointer
                )
                if destination.resolve(strict=True) != self.common:
                    raise ValueError("Git common administration relationship changed")

        except (OSError, ValueError) as exc:
            raise LlmCoordError(
                ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                "physical checkout identity changed; explicit re-registration is "
                "required",
            ) from exc

    def can_reuse_without_git(self, supplied: Path) -> bool:
        """Return True when an already-verified checkout needs no git rev-parse."""
        if self.head_stat is None or self.config_stat is None:
            return False
        try:
            if supplied.resolve(strict=True) != self.root:
                return False
            self.validate()
            uid = os.geteuid()
            for descriptor in self.descriptors:
                status = os.fstat(descriptor)
                if status.st_uid != uid or not stat.S_ISDIR(status.st_mode):
                    return False
            if any(
                _filesystem(directory) not in SUPPORTED_FILESYSTEMS
                for directory in (self.root, self.admin, self.common)
            ):
                return False
            if not stat.S_ISREG(self.head_stat[0]) or (
                _entry_signature(self.descriptors[1], "HEAD") != self.head_stat
            ):
                return False
            for subdir in ("objects", "refs"):
                sub_status = os.stat(
                    subdir, dir_fd=self.descriptors[2], follow_symlinks=False
                )
                if not stat.S_ISDIR(sub_status.st_mode):
                    return False
            current_config = (
                _entry_signature(self.descriptors[2], "config"),
                _entry_signature(self.descriptors[1], "config.worktree")
                if self.admin != self.common
                else None,
            )
            return current_config == self.config_stat
        except (OSError, ValueError, LlmCoordError):
            return False

    def close(self) -> None:
        for fd in self.descriptors:
            os.close(fd)


@dataclass
class _Owned:
    physical: PhysicalCheckout
    descriptor: int
    marker: dict[str, Any]
    pins: int = 0
    idle_since: float = field(default_factory=time.monotonic)
    mutation_lock: threading.RLock = field(default_factory=threading.RLock)
    history_gap: bool = False
    live_mutation: threading.Event | None = None


class _LiveMutationPending(Exception):
    def __init__(self, completed: threading.Event) -> None:
        self.completed = completed


class OwnershipPin:
    def __init__(
        self, authority: PhysicalAuthority, owner: _Owned, *, activity: bool = True
    ) -> None:
        self.authority, self.owner = authority, owner
        self.closed = False
        self.activity = activity

    def validate(self) -> None:
        self.authority._validate(self.owner)

    def close(self) -> None:
        with self.authority._lock:
            if not self.closed:
                self.closed = True
                self.owner.pins -= 1
                if self.activity:
                    self.owner.idle_since = time.monotonic()
                if self.authority._closing and not self.owner.pins:
                    self.authority._release(self.owner)


class Mutation:
    def __init__(
        self, authority: PhysicalAuthority, owner: _Owned, kind: str, reference_id: str
    ) -> None:
        self.authority, self.owner = authority, owner
        self.kind, self.reference_id = kind, reference_id
        self.confirmed = False
        self.delegated = _MUTATION.get() == owner.physical.key

    def confirm(self) -> None:
        """Called only after the domain journal and final paths are verified."""
        self.authority._validate(self.owner)
        if self.delegated:
            self.confirmed = True
            return
        if self.owner.marker["state"] == "clean":
            self.confirmed = True
            return
        journal = self.owner.marker["journal_id"]
        with self.authority.store.connection() as connection:
            proof = connection.execute(
                "SELECT 1 FROM authority_journals WHERE journal_id=? "
                "AND physical_key=? AND kind=? AND reference_id=?",
                (journal, self.owner.physical.key, self.kind, self.reference_id),
            ).fetchone()
            if proof is None or self.owner.marker.get("journal_kind") != self.kind:
                raise recovery_error("mutation confirmation does not match its journal")
            connection.execute(
                "UPDATE authority_journals SET state='confirmed' WHERE journal_id=? "
                "AND physical_key=?",
                (journal, self.owner.physical.key),
            )
        self.authority._write_marker(self.owner, "clean")
        self.confirmed = True


class PhysicalAuthority:
    def __init__(
        self,
        store: ControlStore,
        profile: str,
        boot_id: str,
        socket: Path,
        *,
        root: Path | None = None,
        profile_roots: Sequence[Path] | None = None,
        claim_free_first_registration: bool = False,
        first_registration_fault: Callable[[str], None] | None = None,
    ) -> None:
        self.store, self.profile, self.boot_id, self.socket = (
            store,
            profile,
            boot_id,
            socket,
        )
        self._production_root = root is None
        self.root = account_authority_root() if root is None else root
        self._profile_roots: tuple[Path, ...] = tuple(profile_roots or ())
        self.claim_free_first_registration = bool(claim_free_first_registration)
        self._first_registration_fault: Callable[[str], None] = (
            first_registration_fault or (lambda _stage: None)
        )
        self.installation = InstallationIdentity(store)
        self._lock = threading.RLock()
        # Observers run inside SQLite writer transactions. Never access SQLite
        # while holding this lock, or acquire the authority lock from it.
        self._observation_lock = threading.RLock()
        self._owned: dict[str, _Owned] = {}
        self._store_locks: dict[str, threading.RLock] = {}
        self._closing = False
        self._start = process_start_identity(os.getpid())

    def _directory(self, key: str) -> Path:
        return self.root / "checkouts" / key

    def _first_registration_path(self, key: str) -> Path:
        return self._directory(key) / "first-registration.json"

    def _provenance_path(self, key: str) -> Path:
        return self.root / "provenance" / f"{key}.json"

    def _inventory_profile_path(self, instance_id: str) -> Path:
        return self.root / "inventory" / "profiles" / f"{instance_id}.json"

    def _prepare_root(self) -> None:
        private_directory(self.root)
        filesystem = _filesystem(self.root)
        if filesystem not in SUPPORTED_FILESYSTEMS:
            raise recovery_error(
                "authority requires a verified supported local filesystem; "
                f"detected {filesystem!r}; supported: "
                + ", ".join(sorted(SUPPORTED_FILESYSTEMS)),
                filesystem=filesystem,
                supported_filesystems=sorted(SUPPORTED_FILESYSTEMS),
            )
        for ancestor in (
            *(
                (self.root.parent, self.root.parent.parent)
                if self._production_root
                else ()
            ),
            self.root / "checkouts",
            self.root / "git-stores",
            self.root / "provenance",
            self.root / "inventory",
            self.root / "inventory" / "profiles",
        ):
            private_directory(ancestor)

    def _validate_root_readonly(self) -> None:
        validate_private_directory_readonly(self.root)
        filesystem = _filesystem(self.root)
        if filesystem not in SUPPORTED_FILESYSTEMS:
            raise recovery_error(
                "authority requires a verified supported local filesystem; "
                f"detected {filesystem!r}; supported: "
                + ", ".join(sorted(SUPPORTED_FILESYSTEMS)),
                filesystem=filesystem,
                supported_filesystems=sorted(SUPPORTED_FILESYSTEMS),
            )
        if self._production_root:
            for ancestor in (self.root.parent, self.root.parent.parent):
                validate_private_directory_readonly(ancestor)

    @staticmethod
    def _record_lock(path: Path, *, create: bool = True) -> int:
        descriptor = os.open(
            path, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o600
        )
        try:
            held = os.fstat(descriptor)
            named = path.lstat()
            if (
                held.st_uid != os.geteuid()
                or held.st_mode & 0o077
                or held.st_nlink != 1
                or not stat.S_ISREG(held.st_mode)
                or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
            ):
                raise recovery_error("authority lock has unsafe storage")
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    @contextmanager
    def _maintenance(self) -> Iterator[None]:
        descriptor = self._record_lock(self.root / "maintenance.lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def records(
        self,
        *,
        prune: bool = False,
        apply: bool = False,
        include_unrecorded: bool = False,
        include_other_profiles: bool = False,
    ) -> dict[str, Any]:
        """Inspect or explicitly retire dead, clean, unbound physical records.

        The path is diagnostic evidence of staleness, never an authority key.
        Unsafe/ambiguous records are reported and preserved. Maintenance never
        validates an installation, creates a checkout binding or adopts history.
        Only this database's bindings are visible, so a record last owned by
        another profile or installation needs explicit inclusion: that profile
        refuses a checkout whose bound record is gone, and a missing path may
        only mean the checkout moved.
        """
        if apply and not prune:
            raise ValueError("only authority prune accepts --apply")
        with self._lock:
            if not self.root.exists():
                return {"root": str(self.root), "applied": apply, "records": []}
            self._prepare_root()
            with self.store.connection() as connection:
                bound = {
                    row[0]
                    for row in connection.execute(
                        "SELECT physical_key FROM authority_checkouts "
                        "UNION SELECT physical_key FROM checkout_regimes "
                        "UNION SELECT physical_key FROM legacy_claim_bindings "
                        "UNION SELECT physical_key FROM authority_journals"
                    )
                }
                row = connection.execute(
                    "SELECT database_instance_id FROM authority_installation "
                    "WHERE singleton=1"
                ).fetchone()
                instance = row[0] if row is not None else None
            records = []
            for directory in sorted((self.root / "checkouts").iterdir()):
                item: dict[str, Any] = {
                    "physical_key": directory.name,
                    "eligible": False,
                    "removed": False,
                    "bound_by_profile": directory.name in bound,
                }
                records.append(item)
                try:
                    with self._maintenance():
                        try:
                            record_fd = _open_directory(directory)
                        except FileNotFoundError:
                            item["reason"] = "already_removed"
                            continue
                        try:
                            if os.fstat(record_fd).st_mode & 0o077:
                                raise recovery_error(
                                    "authority record has unsafe storage"
                                )
                        finally:
                            os.close(record_fd)
                        descriptor = self._record_lock(
                            directory / "ownership.lock", create=False
                        )
                        try:
                            try:
                                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                item["reason"] = "owned"
                                continue
                            marker = private_read(directory / "marker.json")
                            owner = private_read(directory / "owner.json") or {}
                            item["checkout_path"] = owner.get("checkout_path")
                            item["owner_profile"] = owner.get("profile")
                            if item["bound_by_profile"]:
                                item["reason"] = "bound_by_profile"
                                continue
                            if (
                                marker is None
                                or not _supported_marker(marker)
                                or marker.get("physical_key") != directory.name
                                or marker.get("state") != "clean"
                                or type(marker.get("generation")) is not int
                                or marker["generation"] < 1
                                or marker.get("journal_id") is not None
                                or marker.get("journal_kind") is not None
                                or not isinstance(marker.get("binding"), dict)
                            ):
                                item["reason"] = "recovery_required"
                                continue
                            if marker["version"] in {
                                MARKER_VERSION_CUTOVER,
                                MARKER_VERSION_FIRST_REGISTRATION,
                            }:
                                # A missing diagnostic path may only mean the
                                # checkout moved. Its physical key can reappear;
                                # retaining this fence prevents a fresh profile
                                # from recreating legacy editing authority.
                                item["reason"] = "regime_tombstone"
                                continue
                            binding = marker["binding"]
                            if not _valid_binding(binding):
                                item["reason"] = "unverified_binding"
                                continue
                            if _binding_physical_key(binding) != directory.name:
                                item["reason"] = "unverified_binding"
                                continue
                            recorded = owner.get("checkout_path")
                            if recorded is None:
                                item["reason"] = "unrecorded_path"
                                if not include_unrecorded:
                                    continue
                            elif (
                                not isinstance(recorded, str)
                                or not Path(recorded).is_absolute()
                            ):
                                item["reason"] = "invalid_path"
                                continue
                            else:
                                try:
                                    physical = PhysicalCheckout.inspect(Path(recorded))
                                except LlmCoordError as exc:
                                    # Only absence or a provable changed identity
                                    # is stale. Unsupported filesystems, unsafe
                                    # metadata and permission errors aren't proof.
                                    if not isinstance(exc.__cause__, FileNotFoundError):
                                        item["reason"] = "identity_unverified"
                                        continue
                                else:
                                    try:
                                        if physical.key == directory.name:
                                            item["reason"] = "checkout_present"
                                            continue
                                    finally:
                                        physical.close()
                            if not set(p.name for p in directory.iterdir()) <= {
                                "ownership.lock",
                                "marker.json",
                                "owner.json",
                            }:
                                item["reason"] = "unexpected_contents"
                                continue
                            if not include_other_profiles and (
                                marker.get("owner_profile") != self.profile
                                or instance is None
                                or marker.get("database_instance_id") != instance
                            ):
                                item["reason"] = "other_profile"
                                continue
                            item["eligible"] = True
                            item["reason"] = (
                                "unrecorded_path"
                                if recorded is None
                                else "stale_checkout"
                            )
                            if prune and apply:
                                # Record durable registration provenance before
                                # retiring the checkout record so a later move
                                # or profile switch can never classify this
                                # physical key as new (ADR 0011).
                                self._record_provenance_on_disk(
                                    physical_key=directory.name,
                                    binding=binding,
                                    regime="legacy",
                                    regime_origin="legacy",
                                    regime_generation=0,
                                    marker_version=MARKER_VERSION_LEGACY,
                                    first_registration_id=None,
                                    cutover_intent_id=None,
                                    marker_generation=int(marker["generation"]),
                                    profile=str(marker["owner_profile"]),
                                    database_instance_id=str(
                                        marker["database_instance_id"]
                                    ),
                                    checkout_path=(
                                        recorded if isinstance(recorded, str) else None
                                    ),
                                    now=time.time_ns() // 1_000_000,
                                    marker_pruned=True,
                                    pruned_by_profile=self.profile,
                                    pruned_by_database_instance_id=(
                                        str(instance) if instance is not None else None
                                    ),
                                )
                                # The maintenance barrier prevents a contender
                                # opening this inode while it is retired. Never
                                # unlink a live/dirty lock to regain ownership.
                                for name in (
                                    "owner.json",
                                    "marker.json",
                                    "ownership.lock",
                                ):
                                    (directory / name).unlink(missing_ok=True)
                                directory.rmdir()
                                parent = os.open(
                                    directory.parent, os.O_RDONLY | os.O_DIRECTORY
                                )
                                try:
                                    os.fsync(parent)
                                finally:
                                    os.close(parent)
                                item["removed"] = True
                        finally:
                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                            os.close(descriptor)
                except (OSError, LlmCoordError) as exc:
                    item["reason"] = "unsafe_record"
                    item["error"] = str(exc)
            return {"root": str(self.root), "applied": apply, "records": records}

    def _metadata(self, instance: str, physical: PhysicalCheckout) -> dict[str, Any]:
        return {
            "version": 1,
            "profile": self.profile,
            "database_instance_id": instance,
            "boot_id": self.boot_id,
            "pid": os.getpid(),
            "process_start": self._start,
            "socket": str(self.socket),
            "acquired_at": time.time_ns() // 1_000_000,
            "checkout_path": str(physical.root),
        }

    def _validate(self, owner: _Owned) -> None:
        with self._lock:
            self._validate_owned(owner)

    def _validate_owned(self, owner: _Owned) -> None:
        owner.physical.validate()
        instance = self.installation.validate()
        held = os.fstat(owner.descriptor)
        named = (self._directory(owner.physical.key) / "ownership.lock").lstat()
        if (
            owner.marker["database_instance_id"] != instance
            or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
            or named.st_uid != os.geteuid()
            or named.st_mode & 0o077
            or named.st_nlink != 1
            or not stat.S_ISREG(named.st_mode)
        ):
            raise recovery_error("physical ownership or database binding changed")

        observed = private_read(self._directory(owner.physical.key) / "marker.json")
        if observed != owner.marker:
            raise recovery_error("authority marker changed while owned")

    def validate_current(self) -> None:
        active = _ACTIVE.get()
        if active is None or active[0] is not self:
            raise recovery_error("managed mutation has no live ownership pin")
        root = active[1]
        with self._lock:
            owner = next(
                (item for item in self._owned.values() if item.physical.root == root),
                None,
            )
            if owner is None:
                raise recovery_error("managed mutation lost its kernel ownership")
            self._validate(owner)

    def _verify_observed_regime(
        self,
        physical: PhysicalCheckout,
        bindings: list[Any],
        recorded: Any,
        owned: _Owned | None,
    ) -> dict[str, Any]:
        if owned is not None:
            owned.physical.validate()
            held = os.fstat(owned.descriptor)
            named = (self._directory(physical.key) / "ownership.lock").lstat()
            marker = private_read(self._directory(physical.key) / "marker.json")
            if (
                marker != owned.marker
                or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
                or named.st_uid != os.geteuid()
                or named.st_mode & 0o077
                or named.st_nlink != 1
                or not stat.S_ISREG(named.st_mode)
            ):
                raise recovery_error("authority regime ownership changed")
        else:
            marker = private_read(self._directory(physical.key) / "marker.json")
        fr_raw = private_read(self._first_registration_path(physical.key))
        fr_journal = (
            parse_first_registration_journal(
                fr_raw, expected_key=physical.key, expected_binding=physical.binding
            )
            if fr_raw is not None
            else None
        )
        if any(
            row["physical_key"] != physical.key
            or row["binding_json"] != encode(physical.binding).decode()
            for row in bindings
        ):
            raise LlmCoordError(
                ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                "registered physical checkout identity changed",
            )
        binding = bindings[0] if bindings else None
        if fr_journal is not None and marker is None:
            raise recovery_error(
                "first-registration decision requires replay",
                owner_profile=fr_journal["decided_by_profile"],
                journal_locator=fr_journal["first_registration_id"],
            )
        if marker is None and binding is not None:
            raise recovery_error("authority marker is missing")
        if marker is not None and (
            not _supported_marker(marker)
            or marker.get("physical_key") != physical.key
            or marker.get("binding") != physical.binding
            or type(marker.get("generation")) is not int
            or marker.get("state") not in {"clean", "dirty", "attention"}
            or (
                binding is not None
                and marker["generation"] < binding["marker_generation"]
            )
        ):
            raise recovery_error("authority regime marker cannot be verified")
        if (
            fr_journal is not None
            and marker is not None
            and (
                marker.get("version") != MARKER_VERSION_FIRST_REGISTRATION
                or not _first_registration_decision_matches(fr_journal, marker)
            )
        ):
            raise recovery_error(
                "first-registration journal conflicts with authority marker"
            )
        observed = {"physical_key": physical.key, **_marker_regime(marker)}
        if recorded is not None:
            rec_columns = frozenset(recorded.keys())
            rec_regime = str(recorded["regime"])
            rec_origin = (
                str(recorded["regime_origin"])
                if "regime_origin" in rec_columns
                else (
                    "cutover" if rec_regime in {"transition", "workspace"} else "legacy"
                )
            )
            rec_first_reg_id = (
                recorded["first_registration_id"]
                if "first_registration_id" in rec_columns
                else None
            )
            if marker is not None:
                obs_origin = observed["regime_origin"]
                if (
                    (
                        rec_origin == "first_registration"
                        and obs_origin != "first_registration"
                    )
                    or (
                        obs_origin == "first_registration"
                        and (
                            rec_origin != "first_registration"
                            or rec_first_reg_id != observed["first_registration_id"]
                        )
                    )
                    or (rec_regime == "workspace" and observed["regime"] == "legacy")
                ):
                    raise recovery_error(
                        "local checkout regime conflicts with physical authority marker"
                    )
            elif rec_origin == "first_registration":
                raise recovery_error(
                    "authority marker is missing for a first-registration checkout"
                )
            if _REGIME_RANKS[rec_regime] > _REGIME_RANKS[observed["regime"]]:
                # A durable cutover intent closes legacy admission before
                # its marker advances. Until the marker catches up, every
                # gate treats that pending conversion as transition.
                observed["regime"] = "transition"
        return observed

    def regime(self, root: Path) -> dict[str, Any]:
        """Observe the physical regime without creating ownership or a marker."""
        reused_key: str | None = None
        reused_root: str | None = None
        with self._observation_lock:
            for candidate in self._owned.values():
                if candidate.physical.can_reuse_without_git(root):
                    reused_key = candidate.physical.key
                    reused_root = str(candidate.physical.root)
                    break
        if reused_key is not None and reused_root is not None:
            with self.store.connection() as connection:
                bindings = connection.execute(
                    "SELECT a.* FROM authority_checkouts a "
                    "LEFT JOIN checkouts c ON c.checkout_id=a.checkout_id "
                    "WHERE a.physical_key=? OR c.canonical_path=?",
                    (reused_key, reused_root),
                ).fetchall()
                recorded = connection.execute(
                    "SELECT * FROM checkout_regimes WHERE physical_key=?",
                    (reused_key,),
                ).fetchone()
            with self._observation_lock:
                owned = self._owned.get(reused_key)
                if owned is not None:
                    owned.physical.validate()
                    if owned.physical.can_reuse_without_git(root):
                        return self._verify_observed_regime(
                            owned.physical, bindings, recorded, owned
                        )
        physical = PhysicalCheckout.inspect(root)
        try:
            # Marker writes precede their SQL generation. Read SQL first so a
            # concurrent publication cannot make a valid marker look stale.
            with self.store.connection() as connection:
                bindings = connection.execute(
                    "SELECT a.* FROM authority_checkouts a "
                    "LEFT JOIN checkouts c ON c.checkout_id=a.checkout_id "
                    "WHERE a.physical_key=? OR c.canonical_path=?",
                    (physical.key, str(physical.root)),
                ).fetchall()
                recorded = connection.execute(
                    "SELECT * FROM checkout_regimes WHERE physical_key=?",
                    (physical.key,),
                ).fetchone()
            with self._observation_lock:
                physical.validate()
                owned = self._owned.get(physical.key)
                observed = self._verify_observed_regime(
                    physical, bindings, recorded, owned
                )
                if owned is not None and owned.physical.binding == physical.binding:
                    owned.physical.head_stat = physical.head_stat
                    owned.physical.config_stat = physical.config_stat
                return observed
        finally:
            physical.close()

    def assert_regime(
        self,
        root: Path,
        *,
        allowed: tuple[str, ...] = ("legacy",),
        generation: int | None = None,
    ) -> dict[str, Any]:
        """Final-boundary compatibility check; the caller retains its live pin."""
        result = self.regime(root)
        if result["regime"] not in allowed or (
            generation is not None and generation != result["generation"]
        ):
            raise LlmCoordError(
                ErrorCode.CUTOVER_BLOCKED
                if result["regime"] == "transition"
                else ErrorCode.EXECUTION_CONTRACT_UNSUPPORTED,
                "execution is incompatible with the physical checkout regime",
                {"regime": result["regime"], "generation": result["generation"]},
            )
        return result

    def advance_regime(
        self,
        pin: OwnershipPin,
        *,
        regime: str,
        generation: int,
        checkpoint: str,
        intent_id: str,
    ) -> None:
        """Advance one already-journaled, exclusively pinned cutover."""
        owner = pin.owner
        with self._lock:
            self._validate(owner)
            if owner.marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION:
                raise recovery_error(
                    "first-registration workspace checkout cannot be converted by "
                    "cutover"
                )
            current = _marker_regime(owner.marker)
            if (
                regime not in {"transition", "workspace"}
                or _REGIME_RANKS[regime] < _REGIME_RANKS[current["regime"]]
                or generation < current["generation"]
                or (regime != current["regime"] and generation <= current["generation"])
                or len(checkpoint) != 64
                or not intent_id
            ):
                raise recovery_error("checkout regime cannot move backwards")
            if (
                owner.marker["state"] == "dirty"
                and owner.marker.get("journal_id") != intent_id
            ):
                raise recovery_error(
                    "another unfinished journal blocks regime conversion"
                )
            if current["intent_id"] not in {None, intent_id}:
                raise recovery_error("another cutover owns the regime marker")
            with self.store.connection() as connection:
                journal = connection.execute(
                    "SELECT 1 FROM authority_journals WHERE journal_id=? "
                    "AND physical_key=? AND kind='regime_cutover' AND reference_id=?",
                    (intent_id, owner.physical.key, intent_id),
                ).fetchone()
            if journal is None:
                raise recovery_error("cutover journal proof is missing")
            self._write_marker(
                owner,
                "dirty",
                journal_id=intent_id,
                journal_kind="regime_cutover",
                regime_update={
                    "regime": regime,
                    "regime_generation": generation,
                    "regime_checkpoint": checkpoint,
                    "regime_intent_id": intent_id,
                },
            )

    def _record_provenance_on_disk(
        self,
        *,
        physical_key: str,
        binding: dict[str, Any],
        regime: str,
        regime_origin: RegimeOrigin,
        regime_generation: int,
        marker_version: int | None,
        first_registration_id: str | None,
        cutover_intent_id: str | None,
        marker_generation: int,
        profile: str | None,
        database_instance_id: str | None,
        checkout_path: str | None,
        now: int,
        marker_pruned: bool = False,
        pruned_by_profile: str | None = None,
        pruned_by_database_instance_id: str | None = None,
    ) -> CheckoutProvenance:
        path = self._provenance_path(physical_key)
        existing_raw = private_read(path)
        existing = (
            parse_provenance_record(existing_raw, expected_key=physical_key)
            if existing_raw is not None
            else None
        )
        merged = _merge_provenance(
            existing,
            physical_key=physical_key,
            binding=binding,
            regime=regime,
            regime_origin=regime_origin,
            regime_generation=regime_generation,
            marker_version=marker_version,
            first_registration_id=first_registration_id,
            cutover_intent_id=cutover_intent_id,
            marker_generation=marker_generation,
            profile=profile,
            database_instance_id=database_instance_id,
            checkout_path=checkout_path,
            now=now,
            marker_pruned=marker_pruned,
            pruned_by_profile=pruned_by_profile,
            pruned_by_database_instance_id=pruned_by_database_instance_id,
        )
        private_write(path, merged.to_dict())
        return merged

    @staticmethod
    def _record_provenance_local(
        connection: sqlite3.Connection, provenance: CheckoutProvenance
    ) -> None:
        has_table = (
            connection.execute(
                "SELECT 1 FROM sqlite_schema "
                "WHERE type='table' AND name='checkout_registration_provenance'"
            ).fetchone()
            is not None
        )
        if not has_table:
            return
        existing = connection.execute(
            "SELECT * FROM checkout_registration_provenance WHERE physical_key=?",
            (provenance.physical_key,),
        ).fetchone()
        binding_json = encode(provenance.binding).decode()
        if existing is None:
            connection.execute(
                "INSERT INTO checkout_registration_provenance("
                "physical_key,binding_json,ever_registered,regime,regime_origin,"
                "regime_generation,marker_version,first_registration_id,"
                "cutover_intent_id,last_known_path,known_paths_json,"
                "first_seen_at,last_seen_at) VALUES (?,?,1,?,?,?,?,?,?,?,?,?,?)",
                (
                    provenance.physical_key,
                    binding_json,
                    provenance.regime,
                    provenance.regime_origin,
                    provenance.regime_generation,
                    provenance.marker_version,
                    provenance.first_registration_id,
                    provenance.cutover_intent_id,
                    provenance.last_known_path,
                    json.dumps(list(provenance.known_paths), separators=(",", ":")),
                    provenance.first_seen_at,
                    provenance.last_seen_at,
                ),
            )
            return
        # Merge monotonically so a pending local cutover row never regresses
        # while the physical marker is still at v1.
        old_regime = str(existing["regime"])
        old_origin = cast(RegimeOrigin, str(existing["regime_origin"]))
        old_gen = int(existing["regime_generation"])
        if _REGIME_RANKS[provenance.regime] > _REGIME_RANKS[old_regime] or (
            provenance.regime == old_regime and provenance.regime_generation >= old_gen
        ):
            eff_regime = provenance.regime
            eff_origin = (
                old_origin
                if old_origin in {"cutover", "first_registration"}
                else provenance.regime_origin
            )
            eff_gen = max(old_gen, provenance.regime_generation)
            eff_marker_version = (
                provenance.marker_version
                if provenance.marker_version is not None
                else existing["marker_version"]
            )
            eff_first_reg = (
                provenance.first_registration_id
                if provenance.first_registration_id is not None
                else existing["first_registration_id"]
            )
            eff_cutover = (
                provenance.cutover_intent_id
                if provenance.cutover_intent_id is not None
                else existing["cutover_intent_id"]
            )
        else:
            eff_regime = old_regime
            eff_origin = old_origin
            eff_gen = old_gen
            eff_marker_version = existing["marker_version"]
            eff_first_reg = existing["first_registration_id"]
            eff_cutover = existing["cutover_intent_id"]
        try:
            old_paths_raw = json.loads(existing["known_paths_json"])
            old_paths = (
                [p for p in old_paths_raw if isinstance(p, str)]
                if isinstance(old_paths_raw, list)
                else []
            )
        except ValueError:
            old_paths = []
        merged_paths = _merge_paths(
            [*old_paths, *provenance.known_paths], provenance.last_known_path
        )
        eff_first_seen = min(int(existing["first_seen_at"]), provenance.first_seen_at)
        eff_last_seen = max(
            eff_first_seen, int(existing["last_seen_at"]), provenance.last_seen_at
        )
        connection.execute(
            "UPDATE checkout_registration_provenance SET "
            "binding_json=?,regime=?,regime_origin=?,regime_generation=?,"
            "marker_version=?,first_registration_id=?,cutover_intent_id=?,"
            "last_known_path=?,known_paths_json=?,first_seen_at=?,last_seen_at=? "
            "WHERE physical_key=?",
            (
                binding_json,
                eff_regime,
                eff_origin,
                eff_gen,
                eff_marker_version,
                eff_first_reg,
                eff_cutover,
                provenance.last_known_path or existing["last_known_path"],
                json.dumps(list(merged_paths), separators=(",", ":")),
                eff_first_seen,
                eff_last_seen,
                provenance.physical_key,
            ),
        )

    def _write_marker(
        self,
        owner: _Owned,
        state: str,
        *,
        journal_id: str | None = None,
        journal_kind: str | None = None,
        regime_update: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if (
                regime_update is not None
                and regime_update.get("regime_origin") == "first_registration"
            ):
                raise recovery_error(
                    "first-registration decisions must use the journaled "
                    "first-registration protocol"
                )
            if owner.marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION:
                if regime_update is not None:
                    raise recovery_error(
                        "first-registration workspace regime cannot be altered"
                    )
                marker = build_first_registration_marker(
                    physical_key=owner.physical.key,
                    binding=owner.physical.binding,
                    generation=int(owner.marker.get("generation", 0)) + 1,
                    state=state,
                    regime_generation=int(owner.marker["regime_generation"]),
                    first_registration_id=str(owner.marker["first_registration_id"]),
                    decided_at=int(owner.marker["decided_at"]),
                    decided_by_profile=str(owner.marker["decided_by_profile"]),
                    decided_by_database_instance_id=str(
                        owner.marker["decided_by_database_instance_id"]
                    ),
                    owner_profile=self.profile,
                    database_instance_id=self.installation.validate(),
                    daemon_boot=self.boot_id,
                    checkout_id=owner.marker.get("checkout_id"),
                    journal_id=journal_id,
                    journal_kind=journal_kind,
                )
            else:
                regime = (
                    {
                        key: owner.marker[key]
                        for key in (
                            "regime",
                            "regime_generation",
                            "regime_checkpoint",
                            "regime_intent_id",
                        )
                    }
                    if owner.marker.get("version") == MARKER_VERSION_CUTOVER
                    else {}
                )
                if regime_update is not None:
                    regime.update(regime_update)
                marker = {
                    "version": (
                        MARKER_VERSION_CUTOVER if regime else MARKER_VERSION_LEGACY
                    ),
                    "physical_key": owner.physical.key,
                    "binding": owner.physical.binding,
                    "generation": int(owner.marker.get("generation", 0)) + 1,
                    "state": state,
                    "execution_contract": (
                        "workspace_v1"
                        if regime.get("regime") == "workspace"
                        else "transition_v1"
                        if regime
                        else "claim_backed_v1"
                    ),
                    **regime,
                    "owner_profile": self.profile,
                    "database_instance_id": self.installation.instance_id,
                    "daemon_boot": self.boot_id,
                    "checkout_id": owner.marker.get("checkout_id"),
                    "journal_id": journal_id,
                    "journal_kind": journal_kind,
                }
            parsed = parse_authority_marker(marker)
            now = time.time_ns() // 1_000_000
            with self._observation_lock:
                provenance = self._record_provenance_on_disk(
                    physical_key=owner.physical.key,
                    binding=owner.physical.binding,
                    regime=parsed.regime,
                    regime_origin=parsed.regime_origin,
                    regime_generation=parsed.regime_generation,
                    marker_version=parsed.version,
                    first_registration_id=parsed.first_registration_id,
                    cutover_intent_id=parsed.regime_intent_id,
                    marker_generation=parsed.generation,
                    profile=self.profile,
                    database_instance_id=parsed.database_instance_id,
                    checkout_path=str(owner.physical.root),
                    now=now,
                    marker_pruned=False,
                )
                private_write(
                    self._directory(owner.physical.key) / "marker.json", marker
                )
                owner.marker = marker
            with self.store.connection() as connection:
                connection.execute(
                    "UPDATE authority_checkouts SET marker_generation=? WHERE "
                    "physical_key=?",
                    (marker["generation"], owner.physical.key),
                )
                self._record_provenance_local(connection, provenance)

    @staticmethod
    def _decision_from_v3_marker(
        marker: dict[str, Any], canonical_path: str
    ) -> dict[str, Any]:
        return build_first_registration_journal(
            physical_key=str(marker["physical_key"]),
            binding=dict(marker["binding"]),
            first_registration_id=str(marker["first_registration_id"]),
            decided_at=int(marker["decided_at"]),
            decided_by_profile=str(marker["decided_by_profile"]),
            decided_by_database_instance_id=str(
                marker["decided_by_database_instance_id"]
            ),
            canonical_path=canonical_path,
            regime_generation=int(marker["regime_generation"]),
        )

    def _validate_first_registration_consistency(
        self,
        physical: PhysicalCheckout,
        decision: dict[str, Any],
        *,
        marker: dict[str, Any] | None,
        fr_journal: dict[str, Any] | None,
    ) -> None:
        if (
            fr_journal is not None
            and marker is not None
            and (
                marker.get("version") != MARKER_VERSION_FIRST_REGISTRATION
                or not _first_registration_decision_matches(fr_journal, marker)
            )
        ):
            raise recovery_error(
                "first-registration journal conflicts with authority marker"
            )
        prov_raw = private_read(self._provenance_path(physical.key))
        if prov_raw is not None:
            prov = parse_provenance_record(prov_raw, expected_key=physical.key)
            if prov.binding != physical.binding:
                raise LlmCoordError(
                    ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                    "checkout provenance identity does not match physical checkout",
                )
            if (
                prov.regime != "workspace"
                or prov.regime_origin != "first_registration"
                or prov.first_registration_id != decision["first_registration_id"]
                or prov.cutover_intent_id is not None
                or prov.marker_pruned
            ):
                raise recovery_error(
                    "durable provenance conflicts with first-registration decision"
                )
        with self.store.connection() as connection:
            self._assert_no_local_first_registration_conflict(
                connection, physical, decision
            )

    @staticmethod
    def _assert_no_local_first_registration_conflict(
        connection: sqlite3.Connection,
        physical: PhysicalCheckout,
        decision: dict[str, Any],
    ) -> None:
        binding_json = encode(physical.binding).decode()
        local_regime = connection.execute(
            "SELECT * FROM checkout_regimes WHERE physical_key=?",
            (physical.key,),
        ).fetchone()
        if local_regime is not None:
            cols = frozenset(local_regime.keys())
            reg = str(local_regime["regime"])
            origin = (
                str(local_regime["regime_origin"])
                if "regime_origin" in cols
                else ("cutover" if reg in {"transition", "workspace"} else "legacy")
            )
            fr_id = (
                local_regime["first_registration_id"]
                if "first_registration_id" in cols
                else None
            )
            if (
                reg != "workspace"
                or origin != "first_registration"
                or local_regime["intent_id"] is not None
                or fr_id != decision["first_registration_id"]
            ):
                raise recovery_error(
                    "local checkout_regimes row conflicts with first-registration "
                    "decision"
                )
        has_prov = (
            connection.execute(
                "SELECT 1 FROM sqlite_schema "
                "WHERE type='table' AND name='checkout_registration_provenance'"
            ).fetchone()
            is not None
        )
        if has_prov:
            local_prov = connection.execute(
                "SELECT * FROM checkout_registration_provenance WHERE physical_key=?",
                (physical.key,),
            ).fetchone()
            if local_prov is not None:
                if (
                    local_prov["binding_json"] is not None
                    and local_prov["binding_json"] != binding_json
                ):
                    raise LlmCoordError(
                        ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                        "local provenance identity does not match physical checkout",
                    )
                if (
                    str(local_prov["regime"]) != "workspace"
                    or str(local_prov["regime_origin"]) != "first_registration"
                    or local_prov["first_registration_id"]
                    != decision["first_registration_id"]
                    or local_prov["cutover_intent_id"] is not None
                ):
                    raise recovery_error(
                        "local registration provenance conflicts with "
                        "first-registration decision"
                    )
        has_cutover = (
            connection.execute(
                "SELECT 1 FROM cutover_intents WHERE physical_key=? LIMIT 1",
                (physical.key,),
            ).fetchone()
            is not None
        )
        if has_cutover:
            raise recovery_error(
                "existing cutover intent conflicts with first-registration decision"
            )
        has_legacy_binding = (
            connection.execute(
                "SELECT 1 FROM legacy_claim_bindings WHERE physical_key=? LIMIT 1",
                (physical.key,),
            ).fetchone()
            is not None
        )
        if has_legacy_binding:
            raise recovery_error(
                "legacy claim bindings conflict with first-registration decision"
            )

    @staticmethod
    def _reconstruct_regime_mappings(
        connection: sqlite3.Connection, physical: PhysicalCheckout
    ) -> None:
        """Populate idempotent local checkout_regime_mappings for this physical key."""
        root_str = str(physical.root)
        repositories = {
            str(row["repository_id"]): dict(row)
            for row in connection.execute(
                "SELECT repository_id,repo_key,main_worktree_path,target_ref,"
                "integration_adapter FROM repositories"
            )
        }
        checkouts = [
            dict(row)
            for row in connection.execute(
                "SELECT checkout_id,repository_id,repo_key,canonical_path "
                "FROM checkouts WHERE canonical_path=?",
                (root_str,),
            )
        ]
        prov_rows = [
            dict(row)
            for row in connection.execute(
                "SELECT repository_id,repo_key,canonical_path,git_common_dir,"
                "target_ref,integration_adapter,provenance "
                "FROM repository_registration_provenance ORDER BY registration_id"
            )
        ]
        mapped_repo_ids: set[str] = set()

        def insert_mapping(
            repo: dict[str, Any], checkout_id: str | None, canonical_path: str
        ) -> None:
            records = [
                p
                for p in prov_rows
                if p["repository_id"] == repo["repository_id"]
                and str(Path(p["canonical_path"]).resolve()) == root_str
            ]
            mapping_payload = {
                "physical_key": physical.key,
                "repo_key": repo["repo_key"],
                "repository_id": repo["repository_id"],
                "checkout_id": checkout_id,
                "target_ref": repo["target_ref"],
                "integration_adapter": repo["integration_adapter"],
                "canonical_path": canonical_path,
            }
            mapping_id = hashlib.sha256(encode(mapping_payload)).hexdigest()
            connection.execute(
                "INSERT OR IGNORE INTO checkout_regime_mappings("
                "mapping_id,physical_key,repo_key,repository_id,checkout_id,"
                "target_ref,integration_adapter,canonical_path,provenance_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    mapping_id,
                    physical.key,
                    repo["repo_key"],
                    repo["repository_id"],
                    checkout_id,
                    repo["target_ref"],
                    repo["integration_adapter"],
                    canonical_path,
                    json.dumps(records, sort_keys=True, separators=(",", ":")),
                ),
            )

        for checkout in checkouts:
            repo = repositories.get(str(checkout["repository_id"]))
            if repo is None:
                continue
            mapped_repo_ids.add(str(checkout["repository_id"]))
            insert_mapping(repo, str(checkout["checkout_id"]), root_str)
        for repo_id, repo in sorted(repositories.items()):
            if repo_id in mapped_repo_ids:
                continue
            try:
                resolved = str(Path(str(repo["main_worktree_path"])).resolve())
            except OSError:
                continue
            if resolved == root_str:
                insert_mapping(repo, None, root_str)

    def _sync_first_registration_local(
        self,
        physical: PhysicalCheckout,
        decision: dict[str, Any],
        *,
        checkout_id: str | None,
        marker_generation: int,
        provenance: CheckoutProvenance,
        record_journal: bool,
    ) -> None:
        now = self.store._now(None)
        decision_checkpoint = _first_registration_checkpoint(decision)
        binding_json = encode(physical.binding).decode()
        with self.store.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._assert_no_local_first_registration_conflict(
                    connection, physical, decision
                )
                connection.execute(
                    "INSERT INTO authority_checkouts("
                    "physical_key,checkout_id,binding_json,marker_generation) "
                    "VALUES (?,?,?,?) ON CONFLICT(physical_key) DO UPDATE SET "
                    "checkout_id=COALESCE(authority_checkouts.checkout_id,"
                    "excluded.checkout_id),"
                    "marker_generation=MAX(authority_checkouts.marker_generation,"
                    "excluded.marker_generation)",
                    (physical.key, checkout_id, binding_json, marker_generation),
                )
                if record_journal:
                    connection.execute(
                        "INSERT OR IGNORE INTO authority_journals("
                        "journal_id,physical_key,kind,reference_id,state,created_at) "
                        "VALUES (?,?,'first_registration',?,'confirmed',?)",
                        (
                            decision["first_registration_id"],
                            physical.key,
                            decision["first_registration_id"],
                            decision["decided_at"],
                        ),
                    )
                    connection.execute(
                        "UPDATE authority_journals SET state='confirmed' "
                        "WHERE journal_id=? AND physical_key=? "
                        "AND kind='first_registration'",
                        (decision["first_registration_id"], physical.key),
                    )
                existing_regime = connection.execute(
                    "SELECT 1 FROM checkout_regimes WHERE physical_key=?",
                    (physical.key,),
                ).fetchone()
                if existing_regime is None:
                    connection.execute(
                        "INSERT INTO checkout_regimes("
                        "physical_key,canonical_path,regime,generation,intent_id,"
                        "checkpoint,updated_at,regime_origin,first_registration_id) "
                        "VALUES (?,?,'workspace',?,NULL,?,?,'first_registration',?)",
                        (
                            physical.key,
                            str(physical.root),
                            int(decision["regime_generation"]),
                            decision_checkpoint,
                            now,
                            decision["first_registration_id"],
                        ),
                    )
                else:
                    connection.execute(
                        "UPDATE checkout_regimes SET canonical_path=?,updated_at=? "
                        "WHERE physical_key=?",
                        (str(physical.root), now, physical.key),
                    )
                self._reconstruct_regime_mappings(connection, physical)
                self._record_provenance_local(connection, provenance)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def needs_first_registration(self, root: Path) -> bool:
        """Return True when root has no finalized marker and may run G7 first reg."""
        if not self.claim_free_first_registration:
            return False
        physical = PhysicalCheckout.inspect(root)
        try:
            directory = self._directory(physical.key)
            marker = private_read(directory / "marker.json")
            if marker is None:
                return True
            return (
                marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION
                and marker.get("state") != "clean"
                and marker.get("journal_kind") == "first_registration"
            )
        finally:
            physical.close()

    def sync_local_checkout_binding(
        self, root: Path, checkout_id: str | None = None
    ) -> None:
        """Ensure local checkout_id and regime mappings match an active v3 checkout."""
        with self._lock:
            physical = PhysicalCheckout.inspect(root)
            try:
                owned = self._owned.get(physical.key)
                marker = (
                    owned.marker
                    if owned is not None
                    else private_read(self._directory(physical.key) / "marker.json")
                )
                with self.store.connection() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    try:
                        if checkout_id is not None:
                            connection.execute(
                                "UPDATE authority_checkouts SET "
                                "checkout_id=COALESCE(checkout_id,?) "
                                "WHERE physical_key=?",
                                (checkout_id, physical.key),
                            )
                        has_regime = (
                            connection.execute(
                                "SELECT 1 FROM checkout_regimes WHERE physical_key=?",
                                (physical.key,),
                            ).fetchone()
                            is not None
                        )
                        if has_regime or (
                            marker is not None
                            and marker.get("version")
                            == MARKER_VERSION_FIRST_REGISTRATION
                        ):
                            if not has_regime and marker is not None:
                                decision = self._decision_from_v3_marker(
                                    marker, str(physical.root)
                                )
                                self._assert_no_local_first_registration_conflict(
                                    connection, physical, decision
                                )
                                connection.execute(
                                    "INSERT INTO checkout_regimes("
                                    "physical_key,canonical_path,regime,generation,"
                                    "intent_id,checkpoint,updated_at,regime_origin,"
                                    "first_registration_id) VALUES (?,?,'workspace',?,"
                                    "NULL,?,?,'first_registration',?)",
                                    (
                                        physical.key,
                                        str(physical.root),
                                        int(decision["regime_generation"]),
                                        _first_registration_checkpoint(decision),
                                        self.store._now(None),
                                        decision["first_registration_id"],
                                    ),
                                )
                            self._reconstruct_regime_mappings(connection, physical)
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
            finally:
                physical.close()

    def _assert_no_legacy_vs_first_reg_conflict(
        self, physical: PhysicalCheckout, marker: dict[str, Any]
    ) -> None:
        """Block writes if a v1/v2 marker contradicts local/disk first_registration."""
        prov_raw = private_read(self._provenance_path(physical.key))
        if prov_raw is not None:
            prov = parse_provenance_record(prov_raw, expected_key=physical.key)
            if prov.binding != physical.binding:
                raise LlmCoordError(
                    ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                    "checkout provenance identity does not match physical checkout",
                )
            if prov.regime_origin == "first_registration":
                raise recovery_error(
                    "durable first-registration provenance conflicts with authority "
                    "marker"
                )
        with self.store.connection() as connection:
            local_regime = connection.execute(
                "SELECT * FROM checkout_regimes WHERE physical_key=?",
                (physical.key,),
            ).fetchone()
            if local_regime is not None:
                cols = frozenset(local_regime.keys())
                origin = (
                    str(local_regime["regime_origin"])
                    if "regime_origin" in cols
                    else None
                )
                if origin == "first_registration":
                    raise recovery_error(
                        "local first-registration regime conflicts with authority "
                        "marker"
                    )
                if (
                    marker.get("version") == MARKER_VERSION_LEGACY
                    and str(local_regime["regime"]) == "workspace"
                ):
                    raise recovery_error(
                        "local workspace regime conflicts with legacy marker"
                    )
            has_prov = (
                connection.execute(
                    "SELECT 1 FROM sqlite_schema "
                    "WHERE type='table' AND name='checkout_registration_provenance'"
                ).fetchone()
                is not None
            )
            if has_prov:
                local_prov = connection.execute(
                    "SELECT regime_origin FROM checkout_registration_provenance "
                    "WHERE physical_key=?",
                    (physical.key,),
                ).fetchone()
                if (
                    local_prov is not None
                    and str(local_prov["regime_origin"]) == "first_registration"
                ):
                    raise recovery_error(
                        "local first-registration provenance conflicts with "
                        "authority marker"
                    )

    def acquire(
        self, root: Path, *, recovery: bool = False, activity: bool = True
    ) -> OwnershipPin:
        while True:
            try:
                return self._acquire(root, recovery=recovery, activity=activity)
            except _LiveMutationPending as live:
                # A live operation needs this lock for nested pins/validation.
                # Reinspect identity, binding and its final marker after it exits.
                live.completed.wait()

    def _pin_owned(
        self, owner: _Owned, *, recovery: bool, activity: bool
    ) -> OwnershipPin:
        if owner.live_mutation is not None and _MUTATION.get() != owner.physical.key:
            raise _LiveMutationPending(owner.live_mutation)
        self._validate(owner)
        if (
            owner.marker["state"] != "clean"
            and not recovery
            and _MUTATION.get() != owner.physical.key
        ):
            raise recovery_error(
                "checkout requires its owning journal recovery",
                owner_profile=self.profile,
                journal_locator=owner.marker.get("journal_id"),
            )
        owner.pins += 1
        return OwnershipPin(self, owner, activity=activity)

    def _acquire(self, root: Path, *, recovery: bool, activity: bool) -> OwnershipPin:
        with self._lock:
            reused = next(
                (
                    candidate
                    for candidate in self._owned.values()
                    if candidate.physical.can_reuse_without_git(root)
                ),
                None,
            )
            if reused is not None:
                self._prepare_root()
                self.installation.validate()
                return self._pin_owned(reused, recovery=recovery, activity=activity)
            physical = PhysicalCheckout.inspect(root)
            try:
                self._prepare_root()
                instance = self.installation.validate()
                prior = self._owned.get(physical.key)
                if prior is not None:
                    head_stat = physical.head_stat
                    config_stat = physical.config_stat
                    binding = physical.binding
                    physical.close()
                    pin = self._pin_owned(prior, recovery=recovery, activity=activity)
                    if prior.physical.binding == binding:
                        with self._observation_lock:
                            prior.physical.head_stat = head_stat
                            prior.physical.config_stat = config_stat
                    return pin
                directory = self._directory(physical.key)
                descriptor: int | None = None
                existed_before = False
                marker: dict[str, Any] | None = None
                prior_generation = 0
                fr_journal: dict[str, Any] | None = None
                checkout_id: str | None = None
                bindings: list[sqlite3.Row] = []
                # Phase 1: Hold maintenance lock -> physical ownership lock
                # (ADR 0010 order). When first registration is needed or
                # replayed before a marker exists, classify and journal under
                # both locks before releasing maintenance.lock.
                first_reg_replay_decision: dict[str, Any] | None = None
                first_reg_provenance: CheckoutProvenance | None = None
                first_reg_dirty_marker: dict[str, Any] | None = None
                try:
                    with self._maintenance():
                        existed_before = directory.exists()
                        private_directory(directory)
                        descriptor = self._record_lock(directory / "ownership.lock")
                        try:
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BaseException:
                            os.close(descriptor)
                            descriptor = None
                            raise
                        try:
                            marker = private_read(directory / "marker.json")
                            if marker is None:
                                prov_path = self._provenance_path(physical.key)
                                if prov_path.exists():
                                    validate_private_directory_readonly(
                                        prov_path.parent
                                    )
                                    prov_raw = private_read(prov_path)
                                    if prov_raw is not None:
                                        prov_record = parse_provenance_record(
                                            prov_raw, expected_key=physical.key
                                        )
                                        if prov_record.binding == physical.binding:
                                            prior_generation = max(
                                                0, prov_record.last_marker_generation
                                            )
                            fr_raw = private_read(
                                self._first_registration_path(physical.key)
                            )
                            with self.store.connection() as connection:
                                checkout = connection.execute(
                                    "SELECT checkout_id FROM checkouts "
                                    "WHERE canonical_path=?",
                                    (str(physical.root),),
                                ).fetchone()
                                checkout_id = str(checkout[0]) if checkout else None
                                bindings = connection.execute(
                                    "SELECT a.* FROM authority_checkouts a "
                                    "LEFT JOIN checkouts c "
                                    "ON c.checkout_id=a.checkout_id "
                                    "WHERE a.physical_key=? OR c.canonical_path=?",
                                    (physical.key, str(physical.root)),
                                ).fetchall()
                            if any(
                                row["physical_key"] != physical.key
                                or row["binding_json"]
                                != encode(physical.binding).decode()
                                for row in bindings
                            ):
                                raise LlmCoordError(
                                    ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                                    "registered physical checkout identity changed",
                                )
                            if fr_raw is not None:
                                fr_journal = parse_first_registration_journal(
                                    fr_raw,
                                    expected_key=physical.key,
                                    expected_binding=physical.binding,
                                )
                            if marker is not None and (
                                not _supported_marker(marker)
                                or marker.get("physical_key") != physical.key
                                or marker.get("binding") != physical.binding
                                or marker.get("state")
                                not in {"clean", "dirty", "attention"}
                                or type(marker.get("generation")) is not int
                            ):
                                raise recovery_error(
                                    "authority marker is unknown or has changed "
                                    "identity"
                                )
                            if (
                                marker is not None
                                and bindings
                                and int(marker["generation"])
                                < int(bindings[0]["marker_generation"])
                            ):
                                raise recovery_error(
                                    "authority marker generation moved backwards"
                                )
                            # Branch 1: Interrupted first-registration journal
                            # (no marker yet) or dirty first-registration marker.
                            if fr_journal is not None and marker is None:
                                self._validate_first_registration_consistency(
                                    physical,
                                    fr_journal,
                                    marker=None,
                                    fr_journal=fr_journal,
                                )
                                if (
                                    fr_journal["decided_by_profile"] != self.profile
                                    or fr_journal["decided_by_database_instance_id"]
                                    != instance
                                ):
                                    raise recovery_error(
                                        "recover the unfinished first-registration "
                                        "decision through its owning profile",
                                        owner_profile=fr_journal["decided_by_profile"],
                                        journal_locator=fr_journal[
                                            "first_registration_id"
                                        ],
                                    )
                                now = time.time_ns() // 1_000_000
                                first_reg_provenance = self._record_provenance_on_disk(
                                    physical_key=physical.key,
                                    binding=physical.binding,
                                    regime="workspace",
                                    regime_origin="first_registration",
                                    regime_generation=int(
                                        fr_journal["regime_generation"]
                                    ),
                                    marker_version=MARKER_VERSION_FIRST_REGISTRATION,
                                    first_registration_id=str(
                                        fr_journal["first_registration_id"]
                                    ),
                                    cutover_intent_id=None,
                                    marker_generation=1,
                                    profile=self.profile,
                                    database_instance_id=instance,
                                    checkout_path=str(physical.root),
                                    now=now,
                                    marker_pruned=False,
                                )
                                self._first_registration_fault(
                                    "first_reg_provenance_saved"
                                )
                                first_reg_dirty_marker = (
                                    build_first_registration_marker(
                                        physical_key=physical.key,
                                        binding=physical.binding,
                                        generation=1,
                                        state="dirty",
                                        regime_generation=int(
                                            fr_journal["regime_generation"]
                                        ),
                                        first_registration_id=str(
                                            fr_journal["first_registration_id"]
                                        ),
                                        decided_at=int(fr_journal["decided_at"]),
                                        decided_by_profile=str(
                                            fr_journal["decided_by_profile"]
                                        ),
                                        decided_by_database_instance_id=str(
                                            fr_journal[
                                                "decided_by_database_instance_id"
                                            ]
                                        ),
                                        owner_profile=self.profile,
                                        database_instance_id=instance,
                                        daemon_boot=self.boot_id,
                                        checkout_id=checkout_id,
                                        journal_id=str(
                                            fr_journal["first_registration_id"]
                                        ),
                                        journal_kind="first_registration",
                                    )
                                )
                                private_write(
                                    directory / "marker.json", first_reg_dirty_marker
                                )
                                private_write(
                                    directory / "owner.json",
                                    self._metadata(instance, physical),
                                )
                                self._first_registration_fault(
                                    "first_reg_dirty_marker_saved"
                                )
                                first_reg_replay_decision = fr_journal
                            # Branch 2: Switch ON, no marker and no journal yet ->
                            # classify through G6 under maintenance + ownership locks.
                            elif (
                                marker is None
                                and fr_journal is None
                                and self.claim_free_first_registration
                            ):
                                if bindings:
                                    raise recovery_error(
                                        "authority marker is missing for a "
                                        "previously bound checkout"
                                    )
                                with self.store.connection() as connection:
                                    local_reg = connection.execute(
                                        "SELECT regime FROM checkout_regimes "
                                        "WHERE physical_key=?",
                                        (physical.key,),
                                    ).fetchone()
                                if local_reg is not None and local_reg["regime"] != (
                                    "legacy"
                                ):
                                    raise recovery_error(
                                        "authority marker is missing for a "
                                        "workspace-managed checkout"
                                    )
                                classification = self._classify_checkout(
                                    physical.root,
                                    ignore_newly_created_dir_key=(
                                        physical.key if not existed_before else None
                                    ),
                                )
                                if (
                                    classification.classification == "new"
                                    and classification.is_new
                                ):
                                    now = time.time_ns() // 1_000_000
                                    first_reg_id = "first_reg_" + secrets.token_hex(16)
                                    decision = build_first_registration_journal(
                                        physical_key=physical.key,
                                        binding=physical.binding,
                                        first_registration_id=first_reg_id,
                                        decided_at=now,
                                        decided_by_profile=self.profile,
                                        decided_by_database_instance_id=instance,
                                        canonical_path=str(physical.root),
                                        regime_generation=1,
                                    )
                                    private_write(
                                        self._first_registration_path(physical.key),
                                        decision,
                                    )
                                    self._first_registration_fault(
                                        "first_reg_journal_saved"
                                    )
                                    first_reg_provenance = (
                                        self._record_provenance_on_disk(
                                            physical_key=physical.key,
                                            binding=physical.binding,
                                            regime="workspace",
                                            regime_origin="first_registration",
                                            regime_generation=1,
                                            marker_version=(
                                                MARKER_VERSION_FIRST_REGISTRATION
                                            ),
                                            first_registration_id=first_reg_id,
                                            cutover_intent_id=None,
                                            marker_generation=1,
                                            profile=self.profile,
                                            database_instance_id=instance,
                                            checkout_path=str(physical.root),
                                            now=now,
                                            marker_pruned=False,
                                        )
                                    )
                                    self._first_registration_fault(
                                        "first_reg_provenance_saved"
                                    )
                                    first_reg_dirty_marker = (
                                        build_first_registration_marker(
                                            physical_key=physical.key,
                                            binding=physical.binding,
                                            generation=1,
                                            state="dirty",
                                            regime_generation=1,
                                            first_registration_id=first_reg_id,
                                            decided_at=now,
                                            decided_by_profile=self.profile,
                                            decided_by_database_instance_id=instance,
                                            owner_profile=self.profile,
                                            database_instance_id=instance,
                                            daemon_boot=self.boot_id,
                                            checkout_id=checkout_id,
                                            journal_id=first_reg_id,
                                            journal_kind="first_registration",
                                        )
                                    )
                                    private_write(
                                        directory / "marker.json",
                                        first_reg_dirty_marker,
                                    )
                                    private_write(
                                        directory / "owner.json",
                                        self._metadata(instance, physical),
                                    )
                                    self._first_registration_fault(
                                        "first_reg_dirty_marker_saved"
                                    )
                                    first_reg_replay_decision = decision
                                elif classification.requires_recovery:
                                    # Clean up our own brand-new lock-only dir
                                    # before releasing maintenance.lock.
                                    if not existed_before:
                                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                                        os.close(descriptor)
                                        descriptor = None
                                        (directory / "ownership.lock").unlink(
                                            missing_ok=True
                                        )
                                        directory.rmdir()
                                    if "identity_changed" in classification.reasons:
                                        raise LlmCoordError(
                                            ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                                            "registered physical checkout identity "
                                            "changed",
                                        )
                                    raise recovery_error(
                                        "checkout classification requires recovery "
                                        "before writes: "
                                        + ", ".join(classification.reasons)
                                    )
                            if first_reg_replay_decision is not None:
                                assert first_reg_dirty_marker is not None
                                assert first_reg_provenance is not None
                                owner = _Owned(
                                    physical,
                                    descriptor,
                                    first_reg_dirty_marker,
                                    history_gap=False,
                                )
                                self._sync_first_registration_local(
                                    physical,
                                    first_reg_replay_decision,
                                    checkout_id=checkout_id,
                                    marker_generation=int(
                                        first_reg_dirty_marker["generation"]
                                    ),
                                    provenance=first_reg_provenance,
                                    record_journal=True,
                                )
                                self._first_registration_fault("first_reg_db_committed")
                                self._write_marker(owner, "clean")
                                private_write(
                                    directory / "owner.json",
                                    self._metadata(instance, physical),
                                )
                                self._first_registration_fault(
                                    "first_reg_clean_marker_saved"
                                )
                                with self._observation_lock:
                                    self._owned[physical.key] = owner
                                owner.pins = 1
                                return OwnershipPin(self, owner, activity=activity)
                        except BaseException:
                            if descriptor is not None:
                                fcntl.flock(descriptor, fcntl.LOCK_UN)
                                os.close(descriptor)
                                descriptor = None
                            raise
                except BlockingIOError as exc:
                    owner_record = private_read(directory / "owner.json") or {}
                    blocked_marker = private_read(directory / "marker.json")
                    code = (
                        ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
                        if blocked_marker
                        and blocked_marker.get("state") != "clean"
                        and blocked_marker.get("journal_kind") != "first_registration"
                        else ErrorCode.CHECKOUT_OWNED_BY_OTHER_PROFILE
                    )
                    raise LlmCoordError(
                        code,
                        "another profile owns this physical checkout",
                        {
                            "retryable": code
                            is ErrorCode.CHECKOUT_OWNED_BY_OTHER_PROFILE,
                            "owner_profile": owner_record.get("profile"),
                            "boot_id": owner_record.get("boot_id"),
                            "pid": owner_record.get("pid"),
                            "process_start": owner_record.get("process_start"),
                            "journal_locator": blocked_marker.get("journal_id")
                            if blocked_marker
                            else None,
                        },
                    ) from exc

                assert descriptor is not None
                try:
                    # Phase 2b: Existing v3 first-registration marker on disk
                    # (applies regardless of switch state: valid marker takes
                    # precedence over profile defaults per ADR 0011).
                    if (
                        marker is not None
                        and marker.get("version") == MARKER_VERSION_FIRST_REGISTRATION
                    ):
                        decision = self._decision_from_v3_marker(
                            marker, str(physical.root)
                        )
                        self._validate_first_registration_consistency(
                            physical,
                            decision,
                            marker=marker,
                            fr_journal=fr_journal,
                        )
                        if marker["state"] != "clean":
                            if (
                                marker.get("owner_profile") != self.profile
                                or marker.get("database_instance_id") != instance
                            ):
                                raise recovery_error(
                                    "recover the unfinished journal through its "
                                    "owning profile",
                                    owner_profile=marker.get("owner_profile"),
                                    journal_locator=marker.get("journal_id"),
                                )
                            if (
                                marker.get("journal_kind") == "first_registration"
                                and marker.get("journal_id")
                                == decision["first_registration_id"]
                            ):
                                # Crash after dirty v3 marker (before or after
                                # local DB commit): replay idempotently.
                                now = time.time_ns() // 1_000_000
                                provenance = self._record_provenance_on_disk(
                                    physical_key=physical.key,
                                    binding=physical.binding,
                                    regime="workspace",
                                    regime_origin="first_registration",
                                    regime_generation=int(
                                        decision["regime_generation"]
                                    ),
                                    marker_version=MARKER_VERSION_FIRST_REGISTRATION,
                                    first_registration_id=str(
                                        decision["first_registration_id"]
                                    ),
                                    cutover_intent_id=None,
                                    marker_generation=int(marker["generation"]),
                                    profile=self.profile,
                                    database_instance_id=instance,
                                    checkout_path=str(physical.root),
                                    now=now,
                                    marker_pruned=False,
                                )
                                owner = _Owned(
                                    physical,
                                    descriptor,
                                    marker,
                                    history_gap=False,
                                )
                                self._sync_first_registration_local(
                                    physical,
                                    decision,
                                    checkout_id=checkout_id,
                                    marker_generation=int(marker["generation"]),
                                    provenance=provenance,
                                    record_journal=True,
                                )
                                self._first_registration_fault("first_reg_db_committed")
                                self._write_marker(owner, "clean")
                                private_write(
                                    directory / "owner.json",
                                    self._metadata(instance, physical),
                                )
                                self._first_registration_fault(
                                    "first_reg_clean_marker_saved"
                                )
                                with self._observation_lock:
                                    self._owned[physical.key] = owner
                                owner.pins = 1
                                return OwnershipPin(self, owner, activity=activity)
                            # Ordinary dirty mutation journal on a v3 workspace.
                            with self.store.connection() as connection:
                                journal = connection.execute(
                                    "SELECT * FROM authority_journals WHERE "
                                    "journal_id=? AND physical_key=?",
                                    (marker.get("journal_id"), physical.key),
                                ).fetchone()
                            if journal is None or journal["kind"] != marker.get(
                                "journal_kind"
                            ):
                                raise recovery_error(
                                    "the exact owning journal cannot be verified",
                                    owner_profile=self.profile,
                                    journal_locator=marker.get("journal_id"),
                                )
                            if not recovery:
                                raise recovery_error(
                                    "the owning profile must recover its unfinished "
                                    "journal",
                                    owner_profile=self.profile,
                                    journal_locator=marker.get("journal_id"),
                                )
                            owner = _Owned(
                                physical,
                                descriptor,
                                marker,
                                history_gap=True,
                            )
                            private_write(
                                directory / "owner.json",
                                self._metadata(instance, physical),
                            )
                            with self._observation_lock:
                                self._owned[physical.key] = owner
                            owner.pins = 1
                            return OwnershipPin(self, owner, activity=activity)
                        # Clean v3 marker: normal clean handoff + reconstruct
                        # local checkout_regimes and repository mappings.
                        self._handoff(physical, checkout_id, marker)
                        now = time.time_ns() // 1_000_000
                        provenance = self._record_provenance_on_disk(
                            physical_key=physical.key,
                            binding=physical.binding,
                            regime="workspace",
                            regime_origin="first_registration",
                            regime_generation=int(decision["regime_generation"]),
                            marker_version=MARKER_VERSION_FIRST_REGISTRATION,
                            first_registration_id=str(
                                decision["first_registration_id"]
                            ),
                            cutover_intent_id=None,
                            marker_generation=int(marker["generation"]),
                            profile=self.profile,
                            database_instance_id=instance,
                            checkout_path=str(physical.root),
                            now=now,
                            marker_pruned=False,
                        )
                        self._sync_first_registration_local(
                            physical,
                            decision,
                            checkout_id=checkout_id,
                            marker_generation=int(marker["generation"]),
                            provenance=provenance,
                            record_journal=False,
                        )
                        adopted = dict(marker)
                        adopted["checkout_id"] = checkout_id
                        owner = _Owned(
                            physical,
                            descriptor,
                            adopted,
                            history_gap=True,
                        )
                        self._write_marker(owner, "clean")
                        private_write(
                            directory / "owner.json",
                            self._metadata(instance, physical),
                        )
                        with self._observation_lock:
                            self._owned[physical.key] = owner
                        owner.pins = 1
                        return OwnershipPin(self, owner, activity=activity)

                    # Phase 2c: Standard legacy (v1) or cutover (v2) path.
                    if fr_journal is not None:
                        raise recovery_error(
                            "first-registration journal conflicts with authority marker"
                        )
                    if marker is None and bindings:
                        raise recovery_error(
                            "authority marker is missing for a previously bound "
                            "checkout"
                        )
                    if marker is not None:
                        self._assert_no_legacy_vs_first_reg_conflict(physical, marker)
                    if marker is not None and marker["state"] != "clean":
                        if (
                            marker.get("owner_profile") != self.profile
                            or marker.get("database_instance_id") != instance
                        ):
                            raise recovery_error(
                                "recover the unfinished journal through its owning "
                                "profile",
                                owner_profile=marker.get("owner_profile"),
                                journal_locator=marker.get("journal_id"),
                            )
                        with self.store.connection() as connection:
                            journal = connection.execute(
                                "SELECT * FROM authority_journals WHERE journal_id=? "
                                "AND physical_key=?",
                                (marker.get("journal_id"), physical.key),
                            ).fetchone()
                        if journal is None or journal["kind"] != marker.get(
                            "journal_kind"
                        ):
                            raise recovery_error(
                                "the exact owning journal cannot be verified",
                                owner_profile=self.profile,
                                journal_locator=marker.get("journal_id"),
                            )
                        if not recovery:
                            raise recovery_error(
                                "the owning profile must recover its unfinished "
                                "journal",
                                owner_profile=self.profile,
                                journal_locator=marker.get("journal_id"),
                            )
                    owner = _Owned(
                        physical,
                        descriptor,
                        marker
                        or {
                            "generation": prior_generation,
                            "checkout_id": checkout_id,
                        },
                        history_gap=marker is not None or prior_generation > 0,
                    )
                    with self.store.connection() as connection:
                        connection.execute(
                            "INSERT INTO "
                            "authority_checkouts(physical_key,checkout_id,binding_json,marker_generation)"
                            " VALUES (?,?,?,?) ON CONFLICT(physical_key) DO UPDATE SET"
                            " marker_generation=excluded.marker_generation",
                            (
                                physical.key,
                                checkout_id,
                                encode(physical.binding).decode(),
                                int(owner.marker["generation"]),
                            ),
                        )
                    if marker is None or marker["state"] == "clean":
                        if marker is not None:
                            self._handoff(physical, checkout_id, marker)
                        self._write_marker(owner, "clean")
                    private_write(
                        directory / "owner.json", self._metadata(instance, physical)
                    )
                    with self._observation_lock:
                        self._owned[physical.key] = owner
                    owner.pins = 1
                    return OwnershipPin(self, owner, activity=activity)
                except BaseException:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)
                    raise
            except BaseException:
                if physical.key not in self._owned:
                    physical.close()
                raise

    def _handoff(
        self,
        physical: PhysicalCheckout,
        checkout_id: str | None,
        marker: dict[str, Any],
    ) -> None:
        if checkout_id is None:
            return
        # C4's stable scanner installs observations before any edit capability.
        from llm_cli.workspace.external import ExternalWorkspaceScanner

        scanner = ExternalWorkspaceScanner(self.store)

        # Refusals keep the ownership code. Startup recovery skips that code
        # and retries at the next acquisition; any other code would park shared
        # executions or quarantine isolated workspaces. Count refusals carry
        # ``limit``; listing-budget refusals carry ``budget``.
        def source_paths() -> tuple[str, ...]:
            try:
                return checkpoint_source_paths(
                    physical.root,
                    max_paths=HANDOFF_MAX_PATHS,
                    operation="clean handoff",
                )
            except LlmCoordError as exc:
                if not {"limit", "budget"} & (exc.details or {}).keys():
                    raise
                raise recovery_error(exc.message, **(exc.details or {})) from exc

        paths = source_paths()

        def observations() -> dict[str, tuple[int, ...] | None]:
            result: dict[str, tuple[int, ...] | None] = {}
            for path in paths:
                target = physical.root / path
                try:
                    info = target.lstat()
                    result[path] = (
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                        info.st_mode,
                    )
                except FileNotFoundError:
                    result[path] = None
            return result

        before = observations()
        for session in self.store.list_sessions(checkout_id=checkout_id):
            scanner._scan_session_owned(session.session_id)
        if paths != source_paths() or observations() != before:
            raise recovery_error(
                "source changed during clean handoff; retry after edits settle"
            )
        with self.store.connection() as connection:
            connection.execute(
                "UPDATE workspaces SET workspace_epoch=workspace_epoch+1 WHERE "
                "checkout_id=?",
                (checkout_id,),
            )
            self.store.append_checkout_event(
                connection,
                checkout_id=checkout_id,
                event_type="checkout.authority_handoff",
                caused_by_session_id=None,
                payload={
                    "paths": [],
                    "history_gap": True,
                    "previous_profile": marker.get("owner_profile"),
                    "previous_database_instance_id": marker.get("database_instance_id"),
                    "execution_contract": marker.get("execution_contract"),
                },
                now=self.store._now(None),
            )

    @contextmanager
    def pin(
        self,
        root: Path,
        *,
        recovery: bool = False,
        git_store: bool = False,
        activity: bool = True,
    ) -> Iterator[OwnershipPin]:
        pin = self.acquire(root, recovery=recovery, activity=activity)
        token = _ACTIVE.set((self, pin.owner.physical.root))
        try:
            if git_store:
                with self.common_store(pin.owner):
                    yield pin
            else:
                yield pin
        finally:
            _ACTIVE.reset(token)
            pin.close()

    @contextmanager
    def common_store(self, owner: _Owned) -> Iterator[None]:
        identity = (owner.physical.store_key, os.getpid(), threading.get_ident())
        if _STORE_HELD.get() == identity:
            self._validate(owner)
            yield
            return
        with self._lock:
            local_lock = self._store_locks.setdefault(
                owner.physical.store_key, threading.RLock()
            )
        with local_lock:
            path = self.root / "git-stores" / (owner.physical.store_key + ".lock")
            private_directory(path.parent)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                status = os.fstat(fd)
                if (
                    status.st_uid != os.geteuid()
                    or status.st_mode & 0o077
                    or status.st_nlink != 1
                    or not stat.S_ISREG(status.st_mode)
                ):
                    raise recovery_error("common Git store lock is unsafe")
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._validate(owner)
                token = _STORE_HELD.set(identity)
                try:
                    yield
                finally:
                    _STORE_HELD.reset(token)
            finally:
                os.close(fd)

    @contextmanager
    def _live_mutation(self, owner: _Owned) -> Iterator[None]:
        completed = threading.Event()
        with self._lock:
            # Register before any dirty marker can become visible. This state
            # is process-local evidence of a live operation, never crash proof.
            prior = owner.live_mutation
            if prior is None:
                owner.live_mutation = completed
        if prior is not None:
            # Only a reentrant holder of mutation_lock can reach this branch.
            yield
            return
        try:
            yield
        finally:
            with self._lock:
                owner.live_mutation = None
                completed.set()

    @contextmanager
    def mutation(
        self,
        root: Path,
        journal_kind: str,
        reference_id: str,
        *,
        recovery: bool = False,
    ) -> Iterator[Mutation]:
        with self.pin(root, recovery=recovery) as pin, pin.owner.mutation_lock:
            owner = pin.owner
            self._validate(owner)
            if journal_kind.startswith("legacy_"):
                self.assert_regime(root, allowed=("legacy", "transition"))
            if _MUTATION.get() == owner.physical.key:
                yield Mutation(self, owner, journal_kind, reference_id)
                return
            with self._live_mutation(owner):
                if owner.marker["state"] == "clean":
                    journal_id = "authority_" + secrets.token_hex(16)
                    # Crash here leaves a durable dirty locator without its journal:
                    # acquisition must retain attention, never infer no effect.
                    self._write_marker(
                        owner, "dirty", journal_id=journal_id, journal_kind=journal_kind
                    )
                    with self.store.connection() as connection:
                        connection.execute(
                            "INSERT INTO authority_journals "
                            "VALUES (?,?,?,?, 'applying',?)",
                            (
                                journal_id,
                                owner.physical.key,
                                journal_kind,
                                reference_id,
                                self.store._now(None),
                            ),
                        )
                else:
                    with self.store.connection() as connection:
                        journal = connection.execute(
                            "SELECT * FROM authority_journals WHERE journal_id=?",
                            (owner.marker["journal_id"],),
                        ).fetchone()
                    if (
                        journal is None
                        or journal["kind"] != journal_kind
                        or journal["reference_id"] != reference_id
                    ):
                        raise recovery_error(
                            "another unfinished operation requires exact recovery",
                            owner_profile=self.profile,
                            journal_locator=owner.marker.get("journal_id"),
                        )
                operation = Mutation(self, owner, journal_kind, reference_id)
                token = _MUTATION.set(owner.physical.key)
                try:
                    yield operation
                finally:
                    _MUTATION.reset(token)

    def finish_recovery(self, root: Path) -> bool:
        with (
            self.pin(root, recovery=True) as pin,
            pin.owner.mutation_lock,
            self._live_mutation(pin.owner),
        ):
            owner = pin.owner
            if owner.marker["state"] == "clean":
                return True
            with self.store.connection() as connection:
                journal = connection.execute(
                    "SELECT * FROM authority_journals WHERE journal_id=?",
                    (owner.marker["journal_id"],),
                ).fetchone()
                if journal is None:
                    return False
                proved = False
                if journal["kind"] == "batch":
                    row = connection.execute(
                        "SELECT * FROM workspace_batches WHERE batch_id=?",
                        (journal["reference_id"],),
                    ).fetchone()
                    if row is not None and row["state"] == "diverged":
                        proved = True  # Domain journal records no filesystem effect.
                    elif row is not None and row["state"] == "published":
                        from llm_cli.workspace.batches import (
                            _journal_files,
                            _matches_snapshot,
                            _observe,
                            _target,
                        )

                        proved = all(
                            _matches_snapshot(
                                _observe(
                                    _target(owner.physical.root, item.relative_path)
                                ),
                                item.result,
                                result=True,
                            )
                            for item in _journal_files(row["request_json"])
                        )
                elif journal["kind"] == "manual":
                    row = connection.execute(
                        "SELECT p.operation_state,c.* FROM workspace_publications p "
                        "JOIN workspace_candidates c ON c.candidate_id=p.candidate_id "
                        "WHERE p.candidate_id=?",
                        (journal["reference_id"],),
                    ).fetchone()
                    if row is not None and row["operation_state"] in {
                        "confirmed",
                        "rolled_back",
                    }:
                        from llm_cli.workspace.broker import workspace_target
                        from llm_cli.workspace.identity import identify_path

                        prefix = (
                            "result"
                            if row["operation_state"] == "confirmed"
                            else "base"
                        )
                        observed = identify_path(
                            workspace_target(owner.physical.root, row["relative_path"])
                        )
                        proved = (
                            str(observed.kind),
                            observed.mode,
                            observed.digest,
                        ) == (
                            row[prefix + "_kind"],
                            row[prefix + "_mode"],
                            row[prefix + "_digest"],
                        )

                elif journal["kind"] == "regime_cutover":
                    intent = connection.execute(
                        (
                            "SELECT * FROM cutover_intents WHERE intent_id=? AND "
                            "physical_key=?"
                        ),
                        (journal["reference_id"], owner.physical.key),
                    ).fetchone()
                    proved = bool(
                        intent is not None
                        and intent["stage"] == "complete"
                        and owner.marker.get("regime") == "workspace"
                        and owner.marker.get("regime_intent_id") == intent["intent_id"]
                        and owner.marker.get("regime_generation")
                        == intent["workspace_generation"]
                        and owner.marker.get("regime_checkpoint")
                        == intent["settled_checkpoint"]
                        and journal["state"] == "confirmed"
                    )
                elif journal["kind"] == "legacy_execution":
                    row = connection.execute(
                        "SELECT state FROM task_executions WHERE execution_id=?",
                        (journal["reference_id"],),
                    ).fetchone()
                    proved = (
                        row is not None
                        and row["state"] in {"failed", "cleaned"}
                        and journal["state"] == "confirmed"
                    )

            if proved:
                Mutation(
                    self, owner, str(journal["kind"]), str(journal["reference_id"])
                ).confirm()
            return bool(proved)

    def release_idle(self, *, now: float | None = None, force: bool = False) -> None:
        with self._lock:
            instant = time.monotonic() if now is None else now
            for owner in tuple(self._owned.values()):
                if (
                    owner.pins
                    or owner.marker["state"] != "clean"
                    or (not force and instant < owner.idle_since + IDLE_SECONDS)
                ):
                    continue
                with self.store.connection() as connection:
                    busy = connection.execute(
                        "SELECT 1 FROM claims c JOIN tasks t ON t.task_id=c.task_id "
                        "LEFT JOIN sessions s ON s.session_id=t.session_id "
                        "LEFT JOIN checkouts k ON k.checkout_id=s.checkout_id WHERE "
                        "c.state IN ('active_work','publishing','active_integration') "
                        "AND ((t.session_id IS NOT NULL AND k.canonical_path=?) OR "
                        "(t.session_id IS NULL AND (EXISTS("
                        "SELECT 1 FROM authority_journals j WHERE "
                        "j.kind='legacy_claim' "
                        "AND j.reference_id=c.claim_id AND j.physical_key=?) OR "
                        "EXISTS(SELECT 1 FROM authority_journals j JOIN "
                        "task_executions e ON e.execution_id=j.reference_id WHERE "
                        "j.kind='legacy_execution' AND e.claim_id=c.claim_id AND "
                        "j.physical_key=?) OR "
                        "(NOT EXISTS(SELECT 1 FROM authority_journals j WHERE "
                        "(j.kind='legacy_claim' AND j.reference_id=c.claim_id) OR "
                        "(j.kind='legacy_execution' AND j.reference_id IN "
                        "(SELECT execution_id FROM task_executions e WHERE "
                        "e.claim_id=c.claim_id))) AND "
                        "EXISTS(SELECT 1 FROM authority_checkouts a JOIN checkouts b "
                        "ON b.checkout_id=a.checkout_id WHERE a.physical_key=? AND "
                        "b.repository_id=t.repository_id))))) LIMIT 1",
                        (
                            str(owner.physical.root),
                            owner.physical.key,
                            owner.physical.key,
                            owner.physical.key,
                        ),
                    ).fetchone()
                if busy is None:
                    self._release(owner)

    def _release(self, owner: _Owned) -> None:
        with self._observation_lock:
            fcntl.flock(owner.descriptor, fcntl.LOCK_UN)
            os.close(owner.descriptor)
            owner.physical.close()
            self._owned.pop(owner.physical.key, None)

    def close(self) -> None:
        with self._lock:
            self._closing = True
            # Shutdown is not a clean handoff. Retain dirty markers, but once
            # real workers drain the process may release its kernel descriptor.
            for owner in tuple(self._owned.values()):
                if not owner.pins:
                    self._release(owner)

    def is_owned(self, root: Path) -> bool:
        with self._lock:
            return any(
                owner.physical.root == root.resolve() for owner in self._owned.values()
            )

    def status(self, root: Path) -> dict[str, Any]:
        physical: PhysicalCheckout | None = None
        try:
            physical = PhysicalCheckout.inspect(root)
            instance = self.installation.validate()
            directory = self._directory(physical.key)
            marker = private_read(directory / "marker.json")
            fr_raw = private_read(self._first_registration_path(physical.key))
            fr_journal = (
                parse_first_registration_journal(
                    fr_raw, expected_key=physical.key, expected_binding=physical.binding
                )
                if fr_raw is not None
                else None
            )
            with self.store.connection() as connection:
                binding = connection.execute(
                    "SELECT * FROM authority_checkouts WHERE physical_key=?",
                    (physical.key,),
                ).fetchone()
                historical = connection.execute(
                    "SELECT a.physical_key FROM authority_checkouts a JOIN checkouts c"
                    " ON c.checkout_id=a.checkout_id WHERE c.canonical_path=?",
                    (str(physical.root),),
                ).fetchall()
                recorded_regime = connection.execute(
                    "SELECT * FROM checkout_regimes WHERE physical_key=?",
                    (physical.key,),
                ).fetchone()
            if any(row[0] != physical.key for row in historical):
                raise LlmCoordError(
                    ErrorCode.CHECKOUT_IDENTITY_CHANGED,
                    "registered physical checkout identity changed",
                )
            if (marker is None and binding is not None and fr_journal is None) or (
                marker is not None and not _supported_marker(marker)
            ):
                raise recovery_error("authority marker is missing or unsupported")
            if (
                fr_journal is not None
                and marker is not None
                and (
                    marker.get("version") != MARKER_VERSION_FIRST_REGISTRATION
                    or not _first_registration_decision_matches(fr_journal, marker)
                )
            ):
                raise recovery_error(
                    "first-registration journal conflicts with authority marker"
                )
            if recorded_regime is not None and marker is not None:
                rec_cols = frozenset(recorded_regime.keys())
                rec_origin = (
                    str(recorded_regime["regime_origin"])
                    if "regime_origin" in rec_cols
                    else None
                )
                rec_fr_id = (
                    recorded_regime["first_registration_id"]
                    if "first_registration_id" in rec_cols
                    else None
                )
                obs_origin = marker_origin(marker)
                if (
                    rec_origin == "first_registration"
                    and obs_origin != "first_registration"
                ) or (
                    obs_origin == "first_registration"
                    and (
                        rec_origin != "first_registration"
                        or rec_fr_id != marker.get("first_registration_id")
                    )
                ):
                    raise recovery_error(
                        "local checkout regime conflicts with authority marker"
                    )
            owner = (
                private_read(directory / "owner.json") if directory.exists() else None
            )
            if fr_journal is not None and marker is None:
                same_owner = (
                    fr_journal["decided_by_profile"] == self.profile
                    and fr_journal["decided_by_database_instance_id"] == instance
                )
                return {
                    "state": "recovery_required" if same_owner else "foreign_recovery",
                    "physical_key": physical.key,
                    "regime": "workspace",
                    "generation": int(fr_journal["regime_generation"]),
                    "intent_id": None,
                    "checkpoint": None,
                    "regime_origin": "first_registration",
                    "first_registration_id": fr_journal["first_registration_id"],
                    "execution_contract": "workspace_v1",
                    "owner_profile": fr_journal["decided_by_profile"],
                    "pid": (owner or {}).get("pid"),
                    "process_start": (owner or {}).get("process_start"),
                    "journal_locator": fr_journal["first_registration_id"],
                    "cooperative_read_barrier": False,
                    "history_gap": False,
                }
            if marker is not None and marker.get("state") != "clean":
                state = (
                    "foreign_recovery"
                    if marker.get("database_instance_id") != instance
                    else "recovery_required"
                )
            elif physical.key in self._owned:
                state = "owned"
            else:
                state = "observed_only"
            return {
                "state": state,
                "physical_key": physical.key,
                "regime_origin": marker_origin(marker),
                **_marker_regime(marker),
                "execution_contract": marker.get("execution_contract")
                if marker
                else "claim_backed_v1",
                "owner_profile": (owner or {}).get("profile"),
                "pid": (owner or {}).get("pid"),
                "process_start": (owner or {}).get("process_start"),
                "journal_locator": marker.get("journal_id") if marker else None,
                "cooperative_read_barrier": state == "owned",
                "history_gap": self._owned[physical.key].history_gap
                if physical.key in self._owned
                else False,
            }
        except (LlmCoordError, OSError) as exc:
            code = (
                exc.code
                if isinstance(exc, LlmCoordError)
                else ErrorCode.CHECKOUT_FOREIGN_RECOVERY_REQUIRED
            )
            return {
                "state": "identity_changed"
                if code is ErrorCode.CHECKOUT_IDENTITY_CHANGED
                else "foreign_recovery",
                "error": str(code),
                "detail": str(exc),
                **(exc.details or {} if isinstance(exc, LlmCoordError) else {}),
                "execution_contract": "claim_backed_v1",
                "cooperative_read_barrier": False,
            }
        finally:
            if physical is not None:
                physical.close()

    def provenance_by_key(self, physical_key: str) -> CheckoutProvenance | None:
        """Read-only lookup of durable account-wide provenance for a physical key."""
        if not _is_hex64(physical_key):
            raise recovery_error("physical checkout key is invalid")
        if not self.root.exists():
            return None
        self._validate_root_readonly()
        prov_dir = self.root / "provenance"
        if not prov_dir.exists():
            return None
        validate_private_directory_readonly(prov_dir)
        raw = private_read(self._provenance_path(physical_key))
        if raw is None:
            return None
        return parse_provenance_record(raw, expected_key=physical_key)

    def provenance(self, root: Path | str) -> CheckoutProvenance | None:
        """Read-only lookup of durable account-wide provenance for a checkout."""
        physical = PhysicalCheckout.inspect(Path(root))
        try:
            record = self.provenance_by_key(physical.key)
            if record is not None and record.binding != physical.binding:
                raise recovery_error("checkout provenance binding does not match")
            return record
        finally:
            physical.close()

    def _effective_profile_roots(
        self, profile_roots: Sequence[Path] | None = None
    ) -> tuple[Path, ...]:
        candidates: list[Path] = []
        if self._production_root:
            candidates.append(
                Path(pwd.getpwuid(os.geteuid()).pw_dir)
                / ".local"
                / "share"
                / "llm-coord"
                / "profiles"
            )
        store_path = self.store.path
        if (
            store_path.name == "control.sqlite3"
            and store_path.parent.parent.name == "profiles"
            and store_path.parent.parent.parent.name == "llm-coord"
        ):
            candidates.append(store_path.parent.parent)
        for extra in self._profile_roots:
            candidates.append(extra)
        if profile_roots is not None:
            for extra in profile_roots:
                candidates.append(extra)
        seen: set[Path] = set()
        result: list[Path] = []
        for candidate in candidates:
            normalized = candidate.absolute()
            if normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return tuple(result)

    @staticmethod
    def _parse_profile_inventory_snapshot(
        raw: dict[str, Any], *, expected_id: str
    ) -> dict[str, Any]:
        if (
            raw.get("version") != INVENTORY_VERSION
            or not isinstance(raw.get("profile"), str)
            or not raw["profile"]
            or raw.get("database_instance_id") != expected_id
            or not expected_id
            or type(raw.get("schema_version")) is not int
            or raw["schema_version"] < 0
            or type(raw.get("updated_at")) is not int
            or raw["updated_at"] < 0
            or not isinstance(raw.get("known_checkouts"), dict)
            or not isinstance(raw.get("unresolved_registrations"), list)
        ):
            raise recovery_error("profile inventory snapshot is corrupt or unsupported")
        known_out: dict[str, dict[str, Any]] = {}
        for key, item in raw["known_checkouts"].items():
            if (
                not _is_hex64(key)
                or not isinstance(item, dict)
                or item.get("physical_key") != key
                or item.get("regime") not in {"legacy", "transition", "workspace"}
                or item.get("regime_origin")
                not in {"legacy", "cutover", "first_registration"}
                or type(item.get("regime_generation")) is not int
                or item["regime_generation"] < 0
                or not isinstance(item.get("bound"), bool)
                or not isinstance(item.get("recorded_paths"), list)
                or any(not isinstance(p, str) for p in item["recorded_paths"])
                or not isinstance(item.get("sources"), list)
                or any(not isinstance(s, str) for s in item["sources"])
            ):
                raise recovery_error("profile inventory checkout entry is malformed")
            known_out[key] = {
                "physical_key": key,
                "regime": item["regime"],
                "regime_origin": item["regime_origin"],
                "regime_generation": item["regime_generation"],
                "bound": item["bound"],
                "recorded_paths": sorted(set(item["recorded_paths"])),
                "sources": sorted(set(item["sources"])),
            }
        unresolved_out: list[dict[str, Any]] = []
        for entry in raw["unresolved_registrations"]:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("canonical_path"), str)
                or not isinstance(entry.get("reason"), str)
                or (
                    entry.get("git_common_dir") is not None
                    and not isinstance(entry["git_common_dir"], str)
                )
                or (
                    entry.get("repo_key") is not None
                    and not isinstance(entry["repo_key"], str)
                )
                or not isinstance(entry.get("sources"), list)
                or any(not isinstance(s, str) for s in entry["sources"])
            ):
                raise recovery_error("profile inventory unresolved entry is malformed")
            unresolved_out.append(
                {
                    "profile": raw["profile"],
                    "database_instance_id": raw["database_instance_id"],
                    "canonical_path": entry["canonical_path"],
                    "git_common_dir": entry.get("git_common_dir"),
                    "repo_key": entry.get("repo_key"),
                    "reason": entry["reason"],
                    "sources": sorted(set(entry["sources"])),
                }
            )
        return {
            "version": INVENTORY_VERSION,
            "profile": raw["profile"],
            "database_instance_id": raw["database_instance_id"],
            "schema_version": raw["schema_version"],
            "updated_at": raw["updated_at"],
            "known_checkouts": known_out,
            "unresolved_registrations": unresolved_out,
        }

    @staticmethod
    def _extract_store_registration_inventory(
        connection: sqlite3.Connection,
        *,
        profile_name: str,
        database_instance_id: str | None,
        prior_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract registration keys and unresolved paths without conversations."""
        tables = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table'"
            )
        }
        if "repositories" not in tables and "schema_migrations" not in tables:
            raise recovery_error("profile database does not contain a Loupe schema")
        schema_version = 0
        if "schema_migrations" in tables:
            ver_row = connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1"
            ).fetchone()
            if ver_row is not None:
                schema_version = int(ver_row["version"])
        instance_id = database_instance_id
        if instance_id is None and "authority_installation" in tables:
            inst_row = connection.execute(
                "SELECT database_instance_id FROM authority_installation "
                "WHERE singleton=1"
            ).fetchone()
            if inst_row is not None:
                instance_id = str(inst_row["database_instance_id"])

        known: dict[str, dict[str, Any]] = {}
        bound_paths: dict[str, set[str]] = {}

        def index_bound_path(raw_path: str | None, pk: str) -> None:
            if not raw_path:
                return
            bound_paths.setdefault(raw_path, set()).add(pk)
            try:
                resolved = str(Path(raw_path).resolve(strict=True))
            except OSError:
                return
            bound_paths.setdefault(resolved, set()).add(pk)

        def note(
            pk: str,
            *,
            path: str | None = None,
            regime: str = "legacy",
            regime_origin: RegimeOrigin = "legacy",
            regime_generation: int = 0,
            bound: bool = False,
            source: str,
            index_path: bool = False,
        ) -> None:
            if not _is_hex64(pk):
                return
            entry = known.get(pk)
            if entry is None:
                entry = {
                    "physical_key": pk,
                    "regime": regime,
                    "regime_origin": regime_origin,
                    "regime_generation": regime_generation,
                    "bound": bound,
                    "recorded_paths": set(),
                    "sources": set(),
                }
                known[pk] = entry
            else:
                if _REGIME_RANKS[regime] > _REGIME_RANKS[entry["regime"]]:
                    entry["regime"] = regime
                if entry["regime_origin"] == "legacy" and regime_origin != "legacy":
                    entry["regime_origin"] = regime_origin
                entry["regime_generation"] = max(
                    entry["regime_generation"], regime_generation
                )
                entry["bound"] = entry["bound"] or bound
            if path:
                entry["recorded_paths"].add(path)
                if index_path:
                    index_bound_path(path, pk)
            entry["sources"].add(source)

        checkout_paths: dict[str, str] = {}
        registrations: dict[tuple[str, str, str], set[str]] = {}

        if "checkouts" in tables:
            for row in connection.execute(
                "SELECT checkout_id, repo_key, canonical_path, git_common_dir "
                "FROM checkouts"
            ):
                cpath = str(row["canonical_path"])
                checkout_paths[str(row["checkout_id"])] = cpath
                registrations.setdefault(
                    (cpath, str(row["git_common_dir"]), str(row["repo_key"])), set()
                ).add("checkouts")

        if "authority_checkouts" in tables:
            for row in connection.execute(
                "SELECT physical_key, checkout_id FROM authority_checkouts"
            ):
                cid = row["checkout_id"]
                bound_path = checkout_paths.get(str(cid)) if cid is not None else None
                note(
                    str(row["physical_key"]),
                    path=bound_path,
                    bound=True,
                    source="authority_checkouts",
                    index_path=True,
                )

        if "checkout_regimes" in tables:
            if schema_version >= 36:
                rows = connection.execute(
                    "SELECT physical_key, canonical_path, regime, generation, "
                    "regime_origin FROM checkout_regimes"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT physical_key, canonical_path, regime, generation "
                    "FROM checkout_regimes"
                ).fetchall()
            for row in rows:
                reg = str(row["regime"])
                gen = int(row["generation"])
                if schema_version >= 36:
                    origin = cast(RegimeOrigin, str(row["regime_origin"]))
                else:
                    origin = (
                        "cutover" if reg in {"transition", "workspace"} else "legacy"
                    )
                note(
                    str(row["physical_key"]),
                    path=str(row["canonical_path"]),
                    regime=reg,
                    regime_origin=origin,
                    regime_generation=gen,
                    bound=True,
                    source="checkout_regimes",
                    index_path=True,
                )

        if "checkout_registration_provenance" in tables:
            for row in connection.execute(
                "SELECT physical_key, regime, regime_origin, regime_generation, "
                "last_known_path, known_paths_json "
                "FROM checkout_registration_provenance"
            ):
                pk = str(row["physical_key"])
                reg = str(row["regime"])
                origin = cast(RegimeOrigin, str(row["regime_origin"]))
                gen = int(row["regime_generation"])
                last_path = (
                    str(row["last_known_path"])
                    if row["last_known_path"] is not None
                    else None
                )
                note(
                    pk,
                    path=last_path,
                    regime=reg,
                    regime_origin=origin,
                    regime_generation=gen,
                    bound=False,
                    source="checkout_registration_provenance",
                    index_path=True,
                )
                try:
                    raw_paths = json.loads(row["known_paths_json"])
                except ValueError:
                    raw_paths = []
                if isinstance(raw_paths, list):
                    for item in raw_paths:
                        if isinstance(item, str) and item:
                            note(
                                pk,
                                path=item,
                                regime=reg,
                                regime_origin=origin,
                                regime_generation=gen,
                                bound=False,
                                source="checkout_registration_provenance",
                                index_path=True,
                            )

        if "legacy_claim_bindings" in tables:
            for row in connection.execute(
                "SELECT physical_key, canonical_path FROM legacy_claim_bindings"
            ):
                note(
                    str(row["physical_key"]),
                    path=str(row["canonical_path"]),
                    bound=True,
                    source="legacy_claim_bindings",
                    index_path=True,
                )

        if "authority_journals" in tables:
            for row in connection.execute(
                "SELECT DISTINCT physical_key FROM authority_journals"
            ):
                note(str(row["physical_key"]), bound=True, source="authority_journals")

        if prior_snapshot is not None:
            for pk, item in prior_snapshot["known_checkouts"].items():
                paths = item["recorded_paths"] or [None]
                for item_path in paths:
                    note(
                        pk,
                        path=item_path,
                        regime=item["regime"],
                        regime_origin=item["regime_origin"],
                        regime_generation=item["regime_generation"],
                        bound=False,
                        source="published_inventory",
                        index_path=True,
                    )

        if "repositories" in tables:
            for row in connection.execute(
                "SELECT repo_key, main_worktree_path, git_common_dir FROM repositories"
            ):
                registrations.setdefault(
                    (
                        str(row["main_worktree_path"]),
                        str(row["git_common_dir"]),
                        str(row["repo_key"]),
                    ),
                    set(),
                ).add("repositories")

        if "repository_registration_provenance" in tables:
            for row in connection.execute(
                "SELECT repo_key, canonical_path, git_common_dir "
                "FROM repository_registration_provenance"
            ):
                registrations.setdefault(
                    (
                        str(row["canonical_path"]),
                        str(row["git_common_dir"]),
                        str(row["repo_key"]),
                    ),
                    set(),
                ).add("repository_registration_provenance")

        unresolved: list[dict[str, Any]] = []
        for (cpath, git_common_dir, repo_key), sources in sorted(registrations.items()):
            matched_keys = set(bound_paths.get(cpath, ()))
            if not matched_keys:
                try:
                    resolved = str(Path(cpath).resolve(strict=True))
                except OSError:
                    resolved = None
                if resolved is not None:
                    matched_keys = set(bound_paths.get(resolved, ()))
            if matched_keys:
                for pk in sorted(matched_keys):
                    for src in sorted(sources):
                        note(pk, path=cpath, source=src)
                continue
            try:
                inspected = PhysicalCheckout.inspect(Path(cpath))
            except (LlmCoordError, OSError) as exc:
                if isinstance(exc, FileNotFoundError) or isinstance(
                    exc.__cause__, FileNotFoundError
                ):
                    reason = "path_missing"
                elif (
                    isinstance(exc, LlmCoordError)
                    and exc.details is not None
                    and "filesystem" in exc.details
                ):
                    reason = "unsafe_filesystem"
                else:
                    reason = "identity_unverified"
                unresolved.append(
                    {
                        "profile": profile_name,
                        "database_instance_id": instance_id,
                        "canonical_path": cpath,
                        "git_common_dir": git_common_dir,
                        "repo_key": repo_key,
                        "reason": reason,
                        "sources": sorted(sources),
                    }
                )
            else:
                try:
                    resolved_root = str(inspected.root)
                    for src in sorted(sources):
                        note(
                            inspected.key,
                            path=cpath,
                            source=src,
                            index_path=True,
                        )
                    note(
                        inspected.key,
                        path=resolved_root,
                        source="registration_path",
                        index_path=True,
                    )
                finally:
                    inspected.close()

        serialized_known = {
            pk: {
                "physical_key": pk,
                "regime": entry["regime"],
                "regime_origin": entry["regime_origin"],
                "regime_generation": entry["regime_generation"],
                "bound": entry["bound"],
                "recorded_paths": sorted(entry["recorded_paths"]),
                "sources": sorted(entry["sources"]),
            }
            for pk, entry in sorted(known.items())
        }
        return {
            "version": INVENTORY_VERSION,
            "profile": profile_name,
            "database_instance_id": instance_id,
            "schema_version": schema_version,
            "updated_at": time.time_ns() // 1_000_000,
            "known_checkouts": serialized_known,
            "unresolved_registrations": unresolved,
        }

    @classmethod
    def _scan_peer_database(
        cls,
        db_path: Path,
        *,
        profile_name: str,
        snapshots_by_instance: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Open a peer profile DB strictly read-only with a table authorizer."""
        validate_peer_database(db_path)
        uri = "file:" + urllib.parse.quote(str(db_path), safe="/") + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.set_authorizer(_peer_db_authorizer)
            # Determine instance_id first (if present) so prior published
            # resolutions for this installation remain preserved monotonically.
            peer_instance: str | None = None
            has_inst = (
                connection.execute(
                    "SELECT 1 FROM sqlite_schema "
                    "WHERE type='table' AND name='authority_installation'"
                ).fetchone()
                is not None
            )
            if has_inst:
                inst_row = connection.execute(
                    "SELECT database_instance_id FROM authority_installation "
                    "WHERE singleton=1"
                ).fetchone()
                if inst_row is not None:
                    peer_instance = str(inst_row["database_instance_id"])
            prior = (
                snapshots_by_instance.get(peer_instance)
                if peer_instance is not None
                else None
            )
            return cls._extract_store_registration_inventory(
                connection,
                profile_name=profile_name,
                database_instance_id=peer_instance,
                prior_snapshot=prior,
            )
        finally:
            connection.close()

    def publish_inventory(self) -> dict[str, Any]:
        """Publish this profile's registration inventory to the account authority root.

        Only registration and authority metadata tables are read; conversations,
        sessions, prompts and file contents are never included.
        """
        with self._lock:
            self._prepare_root()
            instance = self.installation.validate()
            with self._maintenance():
                path = self._inventory_profile_path(instance)
                prior_raw = private_read(path, max_bytes=INVENTORY_MAX_BYTES)
                prior = (
                    self._parse_profile_inventory_snapshot(
                        prior_raw, expected_id=instance
                    )
                    if prior_raw is not None
                    else None
                )
                with self.store.connection() as connection:
                    snapshot = self._extract_store_registration_inventory(
                        connection,
                        profile_name=self.profile,
                        database_instance_id=instance,
                        prior_snapshot=prior,
                    )
                private_write(path, snapshot)
                return snapshot

    def legacy_inventory(
        self, *, profile_roots: Sequence[Path] | None = None
    ) -> dict[str, Any]:
        """Build a read-only account-wide inventory of known legacy physical keys.

        Combines account-wide provenance records, live markers, published
        participating-profile snapshots, this profile's registration tables, and
        read-only authorizer-guarded scans of discovered peer profiles. Never
        reads private conversations and never creates or modifies files.
        """
        return self._legacy_inventory(profile_roots=profile_roots)

    def _legacy_inventory(
        self,
        *,
        profile_roots: Sequence[Path] | None = None,
        ignore_newly_created_dir_key: str | None = None,
    ) -> dict[str, Any]:
        known_checkouts: dict[str, dict[str, Any]] = {}
        unresolved: list[dict[str, Any]] = []
        profiles_summary: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []
        snapshots_by_instance: dict[str, dict[str, Any]] = {}

        def merge_known(
            pk: str,
            *,
            regime: str = "legacy",
            regime_origin: RegimeOrigin = "legacy",
            regime_generation: int = 0,
            bound: bool = False,
            paths: Sequence[str] = (),
            sources: Sequence[str] = (),
            profile: str | None = None,
            marker_version: int | None = None,
            marker_pruned: bool = False,
            marker_missing: bool = False,
            corrupt_marker: bool = False,
        ) -> None:
            entry = known_checkouts.get(pk)
            if entry is None:
                entry = {
                    "physical_key": pk,
                    "regime": regime,
                    "regime_origin": regime_origin,
                    "regime_generation": regime_generation,
                    "bound": bound,
                    "recorded_paths": set(),
                    "sources": set(),
                    "profiles": set(),
                    "marker_version": marker_version,
                    "marker_pruned": marker_pruned,
                    "marker_missing": marker_missing,
                    "corrupt_marker": corrupt_marker,
                }
                known_checkouts[pk] = entry
            else:
                if _REGIME_RANKS[regime] > _REGIME_RANKS[entry["regime"]]:
                    entry["regime"] = regime
                if entry["regime_origin"] == "legacy" and regime_origin != "legacy":
                    entry["regime_origin"] = regime_origin
                entry["regime_generation"] = max(
                    entry["regime_generation"], regime_generation
                )
                entry["bound"] = entry["bound"] or bound
                if marker_version is not None:
                    entry["marker_version"] = marker_version
                entry["marker_pruned"] = entry["marker_pruned"] or marker_pruned
                entry["marker_missing"] = entry["marker_missing"] or marker_missing
                entry["corrupt_marker"] = entry["corrupt_marker"] or corrupt_marker
            for p in paths:
                if p:
                    entry["recorded_paths"].add(p)
            for s in sources:
                if s:
                    entry["sources"].add(s)
            if profile:
                entry["profiles"].add(profile)

        # 1. Inspect account-wide authority root (read-only).
        root_ok = True
        if self.root.exists():
            try:
                self._validate_root_readonly()
            except (LlmCoordError, OSError) as exc:
                root_ok = False
                issues.append({"kind": "unsafe_authority_root", "detail": str(exc)})

        if root_ok and self.root.exists():
            # 1a. Durable provenance records.
            prov_dir = self.root / "provenance"
            if prov_dir.exists():
                try:
                    validate_private_directory_readonly(prov_dir)
                    entries = sorted(prov_dir.iterdir())
                except (LlmCoordError, OSError) as exc:
                    issues.append(
                        {"kind": "unsafe_provenance_directory", "detail": str(exc)}
                    )
                    entries = []
                for entry in entries:
                    if entry.suffix != ".json" or not _is_hex64(entry.stem):
                        issues.append(
                            {
                                "kind": "unexpected_provenance_entry",
                                "name": entry.name,
                            }
                        )
                        continue
                    try:
                        raw = private_read(entry)
                        if raw is None:
                            continue
                        prov = parse_provenance_record(raw, expected_key=entry.stem)
                    except (LlmCoordError, OSError) as exc:
                        issues.append(
                            {
                                "kind": "corrupt_provenance_record",
                                "physical_key": entry.stem,
                                "detail": str(exc),
                            }
                        )
                        continue
                    merge_known(
                        prov.physical_key,
                        regime=prov.regime,
                        regime_origin=prov.regime_origin,
                        regime_generation=prov.regime_generation,
                        paths=prov.known_paths,
                        sources=("provenance",),
                        profile=prov.last_profile or prov.first_profile,
                        marker_version=prov.marker_version,
                        marker_pruned=prov.marker_pruned,
                    )

            # 1b. Live checkout marker directories.
            checkouts_dir = self.root / "checkouts"
            if checkouts_dir.exists():
                try:
                    validate_private_directory_readonly(checkouts_dir)
                    checkout_entries = sorted(checkouts_dir.iterdir())
                except (LlmCoordError, OSError) as exc:
                    issues.append(
                        {"kind": "unsafe_checkouts_directory", "detail": str(exc)}
                    )
                    checkout_entries = []
                for entry in checkout_entries:
                    if (
                        ignore_newly_created_dir_key is not None
                        and entry.name == ignore_newly_created_dir_key
                    ):
                        continue
                    if not _is_hex64(entry.name):
                        issues.append(
                            {
                                "kind": "unexpected_checkout_entry",
                                "name": entry.name,
                            }
                        )
                        continue
                    try:
                        validate_private_directory_readonly(entry)
                    except (LlmCoordError, OSError) as exc:
                        issues.append(
                            {
                                "kind": "unsafe_checkout_record",
                                "physical_key": entry.name,
                                "detail": str(exc),
                            }
                        )
                        continue
                    try:
                        marker_raw = private_read(entry / "marker.json")
                        owner_raw = private_read(entry / "owner.json")
                    except (LlmCoordError, OSError):
                        merge_known(
                            entry.name,
                            sources=("authority_marker",),
                            corrupt_marker=True,
                        )
                        continue
                    owner_path: str | None = None
                    if isinstance(owner_raw, dict) and isinstance(
                        owner_raw.get("checkout_path"), str
                    ):
                        owner_path = owner_raw["checkout_path"]
                    if marker_raw is None:
                        merge_known(
                            entry.name,
                            paths=(owner_path,) if owner_path else (),
                            sources=("authority_directory",),
                            profile=(
                                owner_raw.get("profile")
                                if isinstance(owner_raw, dict)
                                else None
                            ),
                            marker_missing=True,
                        )
                        continue
                    try:
                        parsed = parse_authority_marker(marker_raw)
                        if parsed.physical_key != entry.name:
                            raise recovery_error("marker key mismatch")
                    except LlmCoordError:
                        merge_known(
                            entry.name,
                            sources=("authority_marker",),
                            corrupt_marker=True,
                        )
                        continue
                    merge_known(
                        parsed.physical_key,
                        regime=parsed.regime,
                        regime_origin=parsed.regime_origin,
                        regime_generation=parsed.regime_generation,
                        paths=(owner_path,) if owner_path else (),
                        sources=("authority_marker",),
                        profile=parsed.owner_profile,
                        marker_version=parsed.version,
                    )

            # 1c. Published participating-profile inventory snapshots.
            inv_dir = self.root / "inventory" / "profiles"
            if inv_dir.exists():
                try:
                    validate_private_directory_readonly(inv_dir)
                    snap_entries = sorted(inv_dir.iterdir())
                except (LlmCoordError, OSError) as exc:
                    issues.append(
                        {"kind": "unsafe_inventory_directory", "detail": str(exc)}
                    )
                    snap_entries = []
                for entry in snap_entries:
                    if entry.suffix != ".json" or not entry.stem:
                        issues.append(
                            {
                                "kind": "unexpected_inventory_entry",
                                "name": entry.name,
                            }
                        )
                        continue
                    try:
                        raw = private_read(entry, max_bytes=INVENTORY_MAX_BYTES)
                        if raw is None:
                            continue
                        snapshot = self._parse_profile_inventory_snapshot(
                            raw, expected_id=entry.stem
                        )
                    except (LlmCoordError, OSError) as exc:
                        issues.append(
                            {
                                "kind": "corrupt_profile_inventory",
                                "name": entry.name,
                                "detail": str(exc),
                            }
                        )
                        continue
                    snapshots_by_instance[snapshot["database_instance_id"]] = snapshot

        # 2. Scan this profile's own registration tables live (read-only).
        self_instance: str | None = None
        try:
            self_instance = self.installation.inspect()
        except (LlmCoordError, OSError) as exc:
            issues.append({"kind": "installation_binding_invalid", "detail": str(exc)})
        self_stat: tuple[int, int] | None = None
        try:
            st = self.store.path.lstat()
            self_stat = (st.st_dev, st.st_ino)
        except OSError as exc:
            issues.append({"kind": "self_database_unavailable", "detail": str(exc)})
        scanned_instances: set[str] = set()
        if self_instance is not None:
            scanned_instances.add(self_instance)
        try:
            with self.store.connection() as connection:
                self_inv = self._extract_store_registration_inventory(
                    connection,
                    profile_name=self.profile,
                    database_instance_id=self_instance,
                    prior_snapshot=(
                        snapshots_by_instance.get(self_instance)
                        if self_instance is not None
                        else None
                    ),
                )
        except (LlmCoordError, sqlite3.Error, OSError) as exc:
            issues.append({"kind": "self_inventory_failed", "detail": str(exc)})
        else:
            profiles_summary.append(
                {
                    "profile": self.profile,
                    "database_instance_id": self_inv["database_instance_id"],
                    "schema_version": self_inv["schema_version"],
                    "source": "self",
                    "known_count": len(self_inv["known_checkouts"]),
                    "unresolved_count": len(self_inv["unresolved_registrations"]),
                }
            )
            for pk, item in self_inv["known_checkouts"].items():
                merge_known(
                    pk,
                    regime=item["regime"],
                    regime_origin=item["regime_origin"],
                    regime_generation=item["regime_generation"],
                    bound=item["bound"],
                    paths=item["recorded_paths"],
                    sources=item["sources"],
                    profile=self.profile,
                )
            unresolved.extend(self_inv["unresolved_registrations"])

        # 3. Scan peer profile databases in discovered profile roots (read-only).
        visited_dbs: set[tuple[int, int]] = set()
        if self_stat is not None:
            visited_dbs.add(self_stat)
        for profile_root in self._effective_profile_roots(profile_roots):
            try:
                reject_symlink_components(profile_root)
                root_stat = profile_root.lstat()
            except FileNotFoundError:
                continue
            except (LlmCoordError, OSError) as exc:
                issues.append(
                    {
                        "kind": "unsafe_profile_root",
                        "path": str(profile_root),
                        "detail": str(exc),
                    }
                )
                continue
            if (
                not stat.S_ISDIR(root_stat.st_mode)
                or root_stat.st_uid != os.geteuid()
                or root_stat.st_mode & 0o002
            ):
                issues.append(
                    {
                        "kind": "unsafe_profile_root",
                        "path": str(profile_root),
                        "detail": "profile root directory has unsafe ownership or mode",
                    }
                )
                continue
            try:
                children = sorted(profile_root.iterdir())
            except OSError as exc:
                issues.append(
                    {
                        "kind": "unreadable_profile_root",
                        "path": str(profile_root),
                        "detail": str(exc),
                    }
                )
                continue
            for child in children:
                try:
                    child_stat = child.lstat()
                except OSError as exc:
                    issues.append(
                        {
                            "kind": "unreadable_profile_entry",
                            "path": str(child),
                            "detail": str(exc),
                        }
                    )
                    continue
                if stat.S_ISLNK(child_stat.st_mode):
                    issues.append(
                        {
                            "kind": "unsafe_profile_entry",
                            "profile": child.name,
                            "detail": "profile directory is a symlink",
                        }
                    )
                    continue
                if not stat.S_ISDIR(child_stat.st_mode):
                    continue
                db_path = child / "control.sqlite3"
                try:
                    db_stat = db_path.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    issues.append(
                        {
                            "kind": "unreadable_profile",
                            "profile": child.name,
                            "detail": str(exc),
                        }
                    )
                    continue
                identity = (db_stat.st_dev, db_stat.st_ino)
                if identity in visited_dbs:
                    continue
                visited_dbs.add(identity)
                try:
                    peer_inv = self._scan_peer_database(
                        db_path,
                        profile_name=child.name,
                        snapshots_by_instance=snapshots_by_instance,
                    )
                except (LlmCoordError, sqlite3.Error, OSError, ValueError) as exc:
                    issues.append(
                        {
                            "kind": "unreadable_profile",
                            "profile": child.name,
                            "detail": str(exc),
                        }
                    )
                    continue
                peer_inst = peer_inv["database_instance_id"]
                if peer_inst is not None:
                    scanned_instances.add(peer_inst)
                profiles_summary.append(
                    {
                        "profile": child.name,
                        "database_instance_id": peer_inst,
                        "schema_version": peer_inv["schema_version"],
                        "source": "peer_database",
                        "known_count": len(peer_inv["known_checkouts"]),
                        "unresolved_count": len(peer_inv["unresolved_registrations"]),
                    }
                )
                for pk, item in peer_inv["known_checkouts"].items():
                    merge_known(
                        pk,
                        regime=item["regime"],
                        regime_origin=item["regime_origin"],
                        regime_generation=item["regime_generation"],
                        bound=item["bound"],
                        paths=item["recorded_paths"],
                        sources=item["sources"],
                        profile=child.name,
                    )
                unresolved.extend(peer_inv["unresolved_registrations"])

        # 4. Merge published snapshots for profiles outside scanned roots.
        for inst_id, snapshot in sorted(snapshots_by_instance.items()):
            if inst_id in scanned_instances:
                continue
            profiles_summary.append(
                {
                    "profile": snapshot["profile"],
                    "database_instance_id": inst_id,
                    "schema_version": snapshot["schema_version"],
                    "source": "published_inventory",
                    "known_count": len(snapshot["known_checkouts"]),
                    "unresolved_count": len(snapshot["unresolved_registrations"]),
                }
            )
            for pk, item in snapshot["known_checkouts"].items():
                merge_known(
                    pk,
                    regime=item["regime"],
                    regime_origin=item["regime_origin"],
                    regime_generation=item["regime_generation"],
                    bound=item["bound"],
                    paths=item["recorded_paths"],
                    sources=item["sources"],
                    profile=snapshot["profile"],
                )
            unresolved.extend(snapshot["unresolved_registrations"])

        serialized = {
            pk: {
                "physical_key": pk,
                "regime": entry["regime"],
                "regime_origin": entry["regime_origin"],
                "regime_generation": entry["regime_generation"],
                "bound": entry["bound"],
                "recorded_paths": sorted(entry["recorded_paths"]),
                "sources": sorted(entry["sources"]),
                "profiles": sorted(entry["profiles"]),
                "marker_version": entry["marker_version"],
                "marker_pruned": entry["marker_pruned"],
                "marker_missing": entry["marker_missing"],
                "corrupt_marker": entry["corrupt_marker"],
            }
            for pk, entry in sorted(known_checkouts.items())
        }
        return {
            "version": INVENTORY_VERSION,
            "root": str(self.root),
            "complete": not unresolved and not issues,
            "known_checkouts": serialized,
            "unresolved_registrations": unresolved,
            "profiles": profiles_summary,
            "issues": issues,
        }

    def classify_checkout(
        self,
        root: Path | str,
        *,
        profile_roots: Sequence[Path] | None = None,
    ) -> CheckoutClassification:
        """Read-only six-case checkout classification (ADR 0011).

        Distinguishes ``old``, ``missing``, ``moved``, ``pruned``, ``new``, and
        ``ambiguous`` without choosing or switching any regime and without
        writing markers or reading other profiles' private conversations. Fails
        closed: whenever prior use cannot be ruled out, the result is never
        ``new``.
        """
        return self._classify_checkout(root, profile_roots=profile_roots)

    def _classify_checkout(
        self,
        root: Path | str,
        *,
        profile_roots: Sequence[Path] | None = None,
        ignore_newly_created_dir_key: str | None = None,
    ) -> CheckoutClassification:
        physical: PhysicalCheckout | None = None
        try:
            physical = PhysicalCheckout.inspect(Path(root))
        except (LlmCoordError, OSError) as exc:
            reason = (
                "unsupported_filesystem"
                if isinstance(exc, LlmCoordError)
                and exc.details is not None
                and "filesystem" in exc.details
                else "identity_unverified"
            )
            return CheckoutClassification(
                classification="ambiguous",
                is_new=False,
                physical_key=None,
                canonical_path=None,
                regime="legacy",
                regime_origin="legacy",
                regime_generation=0,
                marker_version=None,
                first_registration_id=None,
                requires_recovery=True,
                reasons=(reason,),
                previous_paths=(),
                provenance=None,
                unresolved_registrations=(),
                inventory_issues=({"kind": reason, "detail": str(exc)},),
            )
        try:
            canonical_path = str(physical.root)
            binding_json = encode(physical.binding).decode()
            ambiguous_reasons: list[str] = []
            local_issues: list[dict[str, Any]] = []

            # Validate installation binding read-only.
            try:
                self.installation.inspect()
            except (LlmCoordError, OSError) as exc:
                ambiguous_reasons.append("installation_binding_invalid")
                local_issues.append(
                    {"kind": "installation_binding_invalid", "detail": str(exc)}
                )

            # Validate authority root read-only if it already exists.
            root_safe = True
            if self.root.exists():
                try:
                    self._validate_root_readonly()
                except (LlmCoordError, OSError) as exc:
                    root_safe = False
                    ambiguous_reasons.append("unsafe_authority_root")
                    local_issues.append(
                        {"kind": "unsafe_authority_root", "detail": str(exc)}
                    )

            # Read local SQLite bindings and provenance read-only.
            local_bindings: list[sqlite3.Row] = []
            local_regime: sqlite3.Row | None = None
            local_prov: sqlite3.Row | None = None
            local_bound = False
            local_registered_paths: set[str] = set()
            with self.store.connection() as connection:
                tables = {
                    str(row["name"])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table'"
                    )
                }
                if "authority_checkouts" in tables:
                    if "checkouts" in tables:
                        local_bindings = connection.execute(
                            "SELECT a.* FROM authority_checkouts a "
                            "LEFT JOIN checkouts c ON c.checkout_id=a.checkout_id "
                            "WHERE a.physical_key=? OR c.canonical_path=?",
                            (physical.key, canonical_path),
                        ).fetchall()
                    else:
                        local_bindings = connection.execute(
                            "SELECT * FROM authority_checkouts WHERE physical_key=?",
                            (physical.key,),
                        ).fetchall()
                if "checkout_regimes" in tables:
                    local_regime = connection.execute(
                        "SELECT * FROM checkout_regimes WHERE physical_key=?",
                        (physical.key,),
                    ).fetchone()
                if "checkout_registration_provenance" in tables:
                    local_prov = connection.execute(
                        "SELECT * FROM checkout_registration_provenance "
                        "WHERE physical_key=?",
                        (physical.key,),
                    ).fetchone()
                if (
                    any(row["physical_key"] == physical.key for row in local_bindings)
                    or local_regime is not None
                ):
                    local_bound = True
                if not local_bound and "legacy_claim_bindings" in tables:
                    local_bound = (
                        connection.execute(
                            "SELECT 1 FROM legacy_claim_bindings "
                            "WHERE physical_key=? LIMIT 1",
                            (physical.key,),
                        ).fetchone()
                        is not None
                    )
                if not local_bound and "authority_journals" in tables:
                    local_bound = (
                        connection.execute(
                            "SELECT 1 FROM authority_journals "
                            "WHERE physical_key=? LIMIT 1",
                            (physical.key,),
                        ).fetchone()
                        is not None
                    )
                if "checkouts" in tables:
                    for row in connection.execute(
                        "SELECT canonical_path FROM checkouts WHERE canonical_path=?",
                        (canonical_path,),
                    ):
                        local_registered_paths.add(str(row["canonical_path"]))
                if "repositories" in tables:
                    for row in connection.execute(
                        "SELECT main_worktree_path FROM repositories "
                        "WHERE main_worktree_path=?",
                        (canonical_path,),
                    ):
                        local_registered_paths.add(str(row["main_worktree_path"]))
                if "repository_registration_provenance" in tables:
                    for row in connection.execute(
                        "SELECT canonical_path FROM repository_registration_provenance "
                        "WHERE canonical_path=?",
                        (canonical_path,),
                    ):
                        local_registered_paths.add(str(row["canonical_path"]))

            if any(
                row["physical_key"] != physical.key
                or row["binding_json"] != binding_json
                for row in local_bindings
            ):
                ambiguous_reasons.append("identity_changed")
            if (
                local_prov is not None
                and local_prov["binding_json"] is not None
                and local_prov["binding_json"] != binding_json
            ):
                ambiguous_reasons.append("provenance_identity_changed")

            # Read target checkout's on-disk marker, owner record, and provenance.
            checkout_dir = self._directory(physical.key)
            checkout_dir_exists = False
            parsed_marker: AuthorityMarker | None = None
            fr_journal: dict[str, Any] | None = None
            owner_raw: dict[str, Any] | None = None
            prov: CheckoutProvenance | None = None
            if root_safe and self.root.exists():
                if checkout_dir.exists() and (
                    ignore_newly_created_dir_key != physical.key
                ):
                    checkout_dir_exists = True
                    try:
                        validate_private_directory_readonly(checkout_dir)
                        marker_raw = private_read(checkout_dir / "marker.json")
                        owner_raw = private_read(checkout_dir / "owner.json")
                        fr_raw = private_read(checkout_dir / "first-registration.json")
                    except (LlmCoordError, OSError) as exc:
                        ambiguous_reasons.append("corrupt_authority_record")
                        local_issues.append(
                            {"kind": "corrupt_authority_record", "detail": str(exc)}
                        )
                    else:
                        if fr_raw is not None:
                            try:
                                fr_journal = parse_first_registration_journal(
                                    fr_raw,
                                    expected_key=physical.key,
                                    expected_binding=physical.binding,
                                )
                            except LlmCoordError as exc:
                                ambiguous_reasons.append(
                                    "corrupt_first_registration_journal"
                                )
                                local_issues.append(
                                    {
                                        "kind": "corrupt_first_registration_journal",
                                        "detail": str(exc),
                                    }
                                )
                        if marker_raw is not None:
                            try:
                                parsed_marker = parse_authority_marker(marker_raw)
                                if (
                                    parsed_marker.physical_key != physical.key
                                    or parsed_marker.binding != physical.binding
                                ):
                                    raise recovery_error(
                                        "authority marker identity does not match"
                                    )
                            except LlmCoordError as exc:
                                ambiguous_reasons.append("corrupt_marker")
                                local_issues.append(
                                    {"kind": "corrupt_marker", "detail": str(exc)}
                                )
                        if (
                            fr_journal is not None
                            and parsed_marker is not None
                            and (
                                parsed_marker.version
                                != MARKER_VERSION_FIRST_REGISTRATION
                                or parsed_marker.first_registration_id
                                != fr_journal["first_registration_id"]
                            )
                        ):
                            ambiguous_reasons.append(
                                "first_registration_journal_contradicts_marker"
                            )
                        if owner_raw is not None and (
                            owner_raw.get("checkout_path") is not None
                            and (
                                not isinstance(owner_raw["checkout_path"], str)
                                or not Path(owner_raw["checkout_path"]).is_absolute()
                            )
                        ):
                            ambiguous_reasons.append("corrupt_owner_record")
                prov_path = self._provenance_path(physical.key)
                if prov_path.exists():
                    try:
                        validate_private_directory_readonly(prov_path.parent)
                        prov_raw = private_read(prov_path)
                        if prov_raw is not None:
                            prov = parse_provenance_record(
                                prov_raw, expected_key=physical.key
                            )
                            if prov.binding != physical.binding:
                                raise recovery_error(
                                    "checkout provenance binding does not match"
                                )
                    except (LlmCoordError, OSError) as exc:
                        ambiguous_reasons.append("corrupt_provenance")
                        local_issues.append(
                            {"kind": "corrupt_provenance", "detail": str(exc)}
                        )

            matching_local_binding = next(
                (row for row in local_bindings if row["physical_key"] == physical.key),
                None,
            )
            if (
                parsed_marker is not None
                and matching_local_binding is not None
                and parsed_marker.generation
                < int(matching_local_binding["marker_generation"])
            ):
                ambiguous_reasons.append("marker_generation_regressed")

            # Cross-check marker vs durable provenance and local regime row.
            if (
                parsed_marker is not None
                and prov is not None
                and (
                    _REGIME_RANKS[parsed_marker.regime] < _REGIME_RANKS[prov.regime]
                    or parsed_marker.regime_generation < prov.regime_generation
                    or (
                        prov.regime_origin == "cutover"
                        and parsed_marker.regime_origin != "cutover"
                    )
                    or (
                        prov.regime_origin == "first_registration"
                        and parsed_marker.regime_origin != "first_registration"
                    )
                    or (
                        parsed_marker.regime_origin == "first_registration"
                        and prov.regime_origin != "first_registration"
                    )
                )
            ):
                ambiguous_reasons.append("provenance_contradicts_marker")

            local_regime_columns = (
                frozenset(local_regime.keys())
                if local_regime is not None
                else frozenset()
            )
            if parsed_marker is not None and local_regime is not None:
                local_reg_val = str(local_regime["regime"])
                local_origin_val = (
                    str(local_regime["regime_origin"])
                    if "regime_origin" in local_regime_columns
                    else (
                        "cutover"
                        if local_reg_val in {"transition", "workspace"}
                        else "legacy"
                    )
                )
                if (
                    (local_reg_val == "workspace" and parsed_marker.regime == "legacy")
                    or (
                        local_origin_val == "first_registration"
                        and parsed_marker.regime_origin != "first_registration"
                    )
                    or (
                        local_origin_val == "cutover"
                        and parsed_marker.regime_origin == "first_registration"
                    )
                ):
                    ambiguous_reasons.append("local_regime_contradicts_marker")

            inventory = self._legacy_inventory(
                profile_roots=profile_roots,
                ignore_newly_created_dir_key=ignore_newly_created_dir_key,
            )
            inv_entry = inventory["known_checkouts"].get(physical.key)
            unresolved = tuple(inventory["unresolved_registrations"])
            inv_issues = tuple([*local_issues, *inventory["issues"]])

            if inv_entry is not None and inv_entry.get("corrupt_marker"):
                ambiguous_reasons.append("corrupt_marker")

            if ambiguous_reasons:
                return CheckoutClassification(
                    classification="ambiguous",
                    is_new=False,
                    physical_key=physical.key,
                    canonical_path=canonical_path,
                    regime=(
                        parsed_marker.regime
                        if parsed_marker is not None
                        else prov.regime
                        if prov is not None
                        else "legacy"
                    ),
                    regime_origin=(
                        parsed_marker.regime_origin
                        if parsed_marker is not None
                        else prov.regime_origin
                        if prov is not None
                        else "legacy"
                    ),
                    regime_generation=(
                        parsed_marker.regime_generation
                        if parsed_marker is not None
                        else prov.regime_generation
                        if prov is not None
                        else 0
                    ),
                    marker_version=(
                        parsed_marker.version if parsed_marker is not None else None
                    ),
                    first_registration_id=(
                        parsed_marker.first_registration_id
                        if parsed_marker is not None
                        else prov.first_registration_id
                        if prov is not None
                        else None
                    ),
                    requires_recovery=True,
                    reasons=tuple(dict.fromkeys(ambiguous_reasons)),
                    previous_paths=prov.known_paths if prov is not None else (),
                    provenance=prov.to_dict() if prov is not None else None,
                    unresolved_registrations=unresolved,
                    inventory_issues=inv_issues,
                )

            # Collect known diagnostic paths for move detection.
            known_paths: set[str] = set()
            owner_path = (
                str(owner_raw["checkout_path"])
                if isinstance(owner_raw, dict)
                and isinstance(owner_raw.get("checkout_path"), str)
                else None
            )
            if owner_path is not None:
                known_paths.add(owner_path)
            if prov is not None:
                known_paths.update(prov.known_paths)
                if prov.last_known_path is not None:
                    known_paths.add(prov.last_known_path)
            if inv_entry is not None:
                known_paths.update(inv_entry["recorded_paths"])
            if local_prov is not None:
                if local_prov["last_known_path"] is not None:
                    known_paths.add(str(local_prov["last_known_path"]))
                try:
                    lp = json.loads(local_prov["known_paths_json"])
                    if isinstance(lp, list):
                        known_paths.update(p for p in lp if isinstance(p, str))
                except ValueError:
                    pass
            known_paths.update(local_registered_paths)

            # Branch A: No marker.json currently on disk.
            if parsed_marker is None:
                if fr_journal is not None:
                    return CheckoutClassification(
                        classification="missing",
                        is_new=False,
                        physical_key=physical.key,
                        canonical_path=canonical_path,
                        regime="workspace",
                        regime_origin="first_registration",
                        regime_generation=int(fr_journal["regime_generation"]),
                        marker_version=None,
                        first_registration_id=str(fr_journal["first_registration_id"]),
                        requires_recovery=True,
                        reasons=("interrupted_first_registration",),
                        previous_paths=tuple(sorted(known_paths)),
                        provenance=prov.to_dict() if prov is not None else None,
                        unresolved_registrations=unresolved,
                        inventory_issues=inv_issues,
                    )
                if local_bound:
                    reasons_a = ["missing_bound_marker"]
                    if prov is not None and prov.marker_pruned:
                        reasons_a.append("marker_pruned")
                    eff_regime = (
                        str(local_regime["regime"])
                        if local_regime is not None
                        else prov.regime
                        if prov is not None
                        else "legacy"
                    )
                    eff_origin: RegimeOrigin = (
                        cast(RegimeOrigin, str(local_regime["regime_origin"]))
                        if local_regime is not None
                        and "regime_origin" in local_regime_columns
                        else prov.regime_origin
                        if prov is not None
                        else "cutover"
                        if eff_regime in {"transition", "workspace"}
                        else "legacy"
                    )
                    eff_gen = (
                        int(local_regime["generation"])
                        if local_regime is not None
                        else prov.regime_generation
                        if prov is not None
                        else 0
                    )
                    return CheckoutClassification(
                        classification="missing",
                        is_new=False,
                        physical_key=physical.key,
                        canonical_path=canonical_path,
                        regime=eff_regime,
                        regime_origin=eff_origin,
                        regime_generation=eff_gen,
                        marker_version=None,
                        first_registration_id=(
                            prov.first_registration_id if prov is not None else None
                        ),
                        requires_recovery=True,
                        reasons=tuple(reasons_a),
                        previous_paths=tuple(sorted(known_paths)),
                        provenance=prov.to_dict() if prov is not None else None,
                        unresolved_registrations=unresolved,
                        inventory_issues=inv_issues,
                    )

                if prov is not None and prov.marker_pruned:
                    pruned_reasons = ["marker_pruned"]
                    if (
                        prov.last_known_path is not None
                        and prov.last_known_path != canonical_path
                    ):
                        pruned_reasons.append("path_changed")
                    return CheckoutClassification(
                        classification="pruned",
                        is_new=False,
                        physical_key=physical.key,
                        canonical_path=canonical_path,
                        regime=prov.regime,
                        regime_origin=prov.regime_origin,
                        regime_generation=prov.regime_generation,
                        marker_version=None,
                        first_registration_id=prov.first_registration_id,
                        requires_recovery=False,
                        reasons=tuple(pruned_reasons),
                        previous_paths=tuple(sorted(known_paths)),
                        provenance=prov.to_dict(),
                        unresolved_registrations=unresolved,
                        inventory_issues=inv_issues,
                    )

                marker_expected = (
                    checkout_dir_exists
                    or (prov is not None and prov.marker_version is not None)
                    or (inv_entry is not None and bool(inv_entry.get("bound")))
                    or (
                        local_prov is not None
                        and local_prov["marker_version"] is not None
                    )
                )
                if marker_expected:
                    miss_reasons: list[str] = []
                    if checkout_dir_exists:
                        miss_reasons.append("marker_missing_in_authority_directory")
                    if prov is not None and prov.marker_version is not None:
                        miss_reasons.append("marker_missing_for_provenance")
                    if inv_entry is not None and inv_entry.get("bound"):
                        miss_reasons.append("marker_missing_for_bound_profile")
                    if (
                        local_prov is not None
                        and local_prov["marker_version"] is not None
                    ):
                        miss_reasons.append("marker_missing_for_local_provenance")
                    eff_regime = (
                        prov.regime
                        if prov is not None
                        else inv_entry["regime"]
                        if inv_entry is not None
                        else "legacy"
                    )
                    eff_origin = (
                        prov.regime_origin
                        if prov is not None
                        else cast(RegimeOrigin, inv_entry["regime_origin"])
                        if inv_entry is not None
                        else "legacy"
                    )
                    eff_gen = (
                        prov.regime_generation
                        if prov is not None
                        else int(inv_entry["regime_generation"])
                        if inv_entry is not None
                        else 0
                    )
                    return CheckoutClassification(
                        classification="missing",
                        is_new=False,
                        physical_key=physical.key,
                        canonical_path=canonical_path,
                        regime=eff_regime,
                        regime_origin=eff_origin,
                        regime_generation=eff_gen,
                        marker_version=None,
                        first_registration_id=(
                            prov.first_registration_id if prov is not None else None
                        ),
                        requires_recovery=True,
                        reasons=tuple(miss_reasons),
                        previous_paths=tuple(sorted(known_paths)),
                        provenance=prov.to_dict() if prov is not None else None,
                        unresolved_registrations=unresolved,
                        inventory_issues=inv_issues,
                    )

                # Known from pre-authority registration or unbound provenance.
                if (
                    prov is not None
                    or inv_entry is not None
                    or local_prov is not None
                    or bool(local_registered_paths)
                ):
                    if prov is not None and prov.last_known_path is not None:
                        is_moved = prov.last_known_path != canonical_path
                    elif known_paths:
                        is_moved = canonical_path not in known_paths
                    else:
                        is_moved = False
                    eff_regime = (
                        prov.regime
                        if prov is not None
                        else inv_entry["regime"]
                        if inv_entry is not None
                        else "legacy"
                    )
                    eff_origin = (
                        prov.regime_origin
                        if prov is not None
                        else cast(RegimeOrigin, inv_entry["regime_origin"])
                        if inv_entry is not None
                        else "legacy"
                    )
                    eff_gen = (
                        prov.regime_generation
                        if prov is not None
                        else int(inv_entry["regime_generation"])
                        if inv_entry is not None
                        else 0
                    )
                    return CheckoutClassification(
                        classification="moved" if is_moved else "old",
                        is_new=False,
                        physical_key=physical.key,
                        canonical_path=canonical_path,
                        regime=eff_regime,
                        regime_origin=eff_origin,
                        regime_generation=eff_gen,
                        marker_version=None,
                        first_registration_id=(
                            prov.first_registration_id if prov is not None else None
                        ),
                        requires_recovery=False,
                        reasons=(
                            ("registered_path_moved",)
                            if is_moved
                            else ("known_legacy_registration",)
                        ),
                        previous_paths=tuple(
                            sorted(p for p in known_paths if p != canonical_path)
                            if is_moved
                            else sorted(known_paths)
                        ),
                        provenance=prov.to_dict() if prov is not None else None,
                        unresolved_registrations=unresolved,
                        inventory_issues=inv_issues,
                    )

                # Completely unknown key: fail closed if inventory cannot rule
                # out prior use.
                if unresolved or inv_issues:
                    fail_reasons: list[str] = []
                    if unresolved:
                        fail_reasons.append("unresolved_registrations")
                    if inv_issues:
                        fail_reasons.append("incomplete_inventory")
                    return CheckoutClassification(
                        classification="ambiguous",
                        is_new=False,
                        physical_key=physical.key,
                        canonical_path=canonical_path,
                        regime="legacy",
                        regime_origin="legacy",
                        regime_generation=0,
                        marker_version=None,
                        first_registration_id=None,
                        requires_recovery=bool(inv_issues),
                        reasons=tuple(fail_reasons),
                        previous_paths=(),
                        provenance=None,
                        unresolved_registrations=unresolved,
                        inventory_issues=inv_issues,
                    )

                return CheckoutClassification(
                    classification="new",
                    is_new=True,
                    physical_key=physical.key,
                    canonical_path=canonical_path,
                    regime="legacy",
                    regime_origin="legacy",
                    regime_generation=0,
                    marker_version=None,
                    first_registration_id=None,
                    requires_recovery=False,
                    reasons=("verified_new_checkout",),
                    previous_paths=(),
                    provenance=None,
                    unresolved_registrations=(),
                    inventory_issues=(),
                )

            # Branch B: Valid, consistent marker.json exists on disk.
            eff_regime = parsed_marker.regime
            eff_origin = parsed_marker.regime_origin
            eff_gen = parsed_marker.regime_generation
            if (
                local_regime is not None
                and _REGIME_RANKS[str(local_regime["regime"])]
                > _REGIME_RANKS[eff_regime]
            ):
                eff_regime = "transition"
                if eff_origin == "legacy":
                    eff_origin = "cutover"
            if owner_path is not None:
                is_moved = owner_path != canonical_path
            elif prov is not None and prov.last_known_path is not None:
                is_moved = prov.last_known_path != canonical_path
            elif known_paths:
                is_moved = canonical_path not in known_paths
            else:
                is_moved = False
            reasons_b = ["existing_marker"]
            if is_moved:
                reasons_b.append("checkout_moved")
            if parsed_marker.state != "clean":
                reasons_b.append("dirty_marker")
            return CheckoutClassification(
                classification="moved" if is_moved else "old",
                is_new=False,
                physical_key=physical.key,
                canonical_path=canonical_path,
                regime=eff_regime,
                regime_origin=eff_origin,
                regime_generation=eff_gen,
                marker_version=parsed_marker.version,
                first_registration_id=parsed_marker.first_registration_id,
                requires_recovery=parsed_marker.state != "clean",
                reasons=tuple(reasons_b),
                previous_paths=tuple(
                    sorted(p for p in known_paths if p != canonical_path)
                    if is_moved
                    else sorted(known_paths)
                ),
                provenance=prov.to_dict() if prov is not None else None,
                unresolved_registrations=unresolved,
                inventory_issues=inv_issues,
            )
        finally:
            physical.close()


@contextmanager
def managed_pin(
    store: ControlStore,
    root: Path,
    *,
    recovery: bool = False,
    activity: bool = True,
) -> Iterator[None]:
    if store.authority is None:
        yield
    else:
        with store.authority.pin(root, recovery=recovery, activity=activity):
            yield


@contextmanager
def git_side_effect(kind: str, reference_id: str) -> Iterator[None]:
    """Short common-store barrier for trusted Git side effects in a managed pin."""
    active = _ACTIVE.get()
    if active is None:
        yield
        return
    authority, root = active
    with authority.mutation(root, "git:" + kind, reference_id) as mutation:
        with authority.common_store(mutation.owner):
            yield
        mutation.confirm()


def managed_git_operation[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(function)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> R:
        # Never derive a shared locator from arbitrary arguments: validation
        # objects can include source patches and runtime equality evidence.
        reference = "git_" + secrets.token_hex(16)
        with git_side_effect(function.__name__, reference):
            return function(*args, **kwargs)

    return guarded


@contextmanager
def managed_mutation(
    store: ControlStore,
    root: Path,
    kind: str,
    reference_id: str,
    *,
    recovery: bool = False,
) -> Iterator[Mutation | None]:
    if store.authority is None:
        yield None
    else:
        with store.authority.mutation(
            root, kind, reference_id, recovery=recovery
        ) as operation:
            yield operation
