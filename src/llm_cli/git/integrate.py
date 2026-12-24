"""CAS-only publication of validated results and explicit commit exports."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from llm_cli.errors import ErrorCode, LlmCoordError
from llm_cli.git.environment import read_git_identity_config, run_git
from llm_cli.git.validate import WorktreeValidation
from llm_cli.git.worktrees import canonical_linked_worktree_path, resolve_exact_commit
from llm_cli.workspace.authority import managed_git_operation

_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_OBJECT_ID = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
_GIT_TIMESTAMP = re.compile(r"^\d{1,12} [+-]\d{4}$")
_GIT_IDENT_CRUD = ".,:;<>'\" \t"
_EXPORT_REF_PREFIX = "refs/llm-coord/exports/"
_HEADS_REF_PREFIX = "refs/heads/"


@dataclass(frozen=True, slots=True)
class TaskRefPublication:
    """Confirmed identity of an internal branch publication."""

    ref: str
    commit_oid: str
    expected_old_oid: str | None


@dataclass(frozen=True, slots=True)
class CommitIdentity:
    """Fixed author, committer, and timestamp for deterministic commit export."""

    author_name: str
    author_email: str
    committer_name: str
    committer_email: str
    timestamp: str


@dataclass(frozen=True, slots=True)
class ExportRefPublication:
    """Confirmed identity of an explicit commit-export reference creation."""

    ref: str
    commit_oid: str
    created: bool


@managed_git_operation
def create_result_commit(
    worktree: Path,
    validation: WorktreeValidation,
    *,
    task_id: str,
) -> str:
    """Create a squashed result commit without moving HEAD or any reference."""

    _validate_task_id(task_id)
    canonical = canonical_linked_worktree_path(worktree)
    if canonical != validation.worktree_path:
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "validation belongs to a different managed worktree",
        )
    base_oid = resolve_exact_commit(canonical, validation.base_oid)
    result = run_git(
        canonical,
        [
            "-c",
            "user.name=llm-coord",
            "-c",
            "user.email=llm-coord@localhost.invalid",
            "commit-tree",
            validation.result_tree,
            "-p",
            base_oid,
            "-m",
            f"llm-coord task {task_id}",
        ],
    )
    commit_oid = _one_line(result)
    return resolve_exact_commit(canonical, commit_oid)


@managed_git_operation
def publish_task_ref(
    repository: Path,
    *,
    task_id: str,
    new_commit_oid: str,
    expected_old_oid: str | None = None,
) -> TaskRefPublication:
    """Compare-and-swap one ``refs/llm-coord/tasks/<task-id>`` reference.

    ``expected_old_oid=None`` means the reference must be absent.  Callers must
    persist their publication intent before invoking this side effect.
    ``run_git`` disables hooks, pagers, replacement objects, credential prompts,
    and global/system configuration for the update.
    """

    _validate_task_id(task_id)
    ref = f"refs/llm-coord/tasks/{task_id}"
    format_result = run_git(repository, ["check-ref-format", ref], check=False)
    if format_result.returncode != 0:
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "task ID did not produce a valid internal Git reference",
        )

    new_oid = resolve_exact_commit(repository, new_commit_oid)
    expected = ""
    if expected_old_oid is not None:
        expected = resolve_exact_commit(repository, expected_old_oid)

    update = run_git(
        repository,
        [
            "update-ref",
            "--no-deref",
            "-m",
            f"llm-coord publish {task_id}",
            ref,
            new_oid,
            expected,
        ],
        check=False,
    )
    if update.returncode != 0:
        current = _read_ref(repository, ref)
        raise LlmCoordError(
            ErrorCode.TARGET_MOVED,
            "internal task reference no longer matches the publication intent",
            details={
                "ref": ref,
                "expected_old_oid": expected_old_oid,
                "actual_oid": current,
            },
        )

    confirmed = _read_ref(repository, ref)
    if confirmed != new_oid:
        raise LlmCoordError(
            ErrorCode.INTERNAL_RECOVERABLE,
            "Git accepted the task ref update but confirmation did not match",
        )
    return TaskRefPublication(
        ref=ref,
        commit_oid=confirmed,
        expected_old_oid=expected_old_oid,
    )


def read_task_ref(repository: Path, task_id: str) -> str | None:
    """Return the commit an internal task ref points at, or ``None`` if absent.

    Publication compare-and-swaps against this value, so a later attempt of the
    same task advances its ref instead of demanding the ref never existed.
    """

    _validate_task_id(task_id)
    return _read_ref(repository, f"refs/llm-coord/tasks/{task_id}")


@managed_git_operation
def publish_validated_result(
    worktree: Path,
    validation: WorktreeValidation,
    *,
    task_id: str,
    expected_old_oid: str | None = None,
) -> TaskRefPublication:
    """Create a result commit and CAS-publish it to the internal task ref."""

    commit_oid = create_result_commit(worktree, validation, task_id=task_id)
    return publish_task_ref(
        worktree,
        task_id=task_id,
        new_commit_oid=commit_oid,
        expected_old_oid=expected_old_oid,
    )


def _read_ref(repository: Path, ref: str) -> str | None:
    result = run_git(
        repository,
        ["show-ref", "--verify", "--hash", ref],
        check=False,
    )
    if result.returncode != 0:
        # An absent ref is reported as exit 1 by older Git and as 128 ("not a
        # valid ref") by newer Git, so the exit code alone cannot be trusted to
        # separate "absent" from "broken".  Only a successful lookup prints a
        # hash, which makes empty output the unambiguous absence signal.
        stdout = result.stdout
        text = stdout if isinstance(stdout, str) else stdout.decode("utf-8", "replace")
        if not text.strip():
            return None
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "Git could not verify the internal task reference",
        )
    return resolve_exact_commit(repository, _one_line(result))


def _validate_task_id(task_id: str) -> None:
    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "task ID is not safe as an internal ref component",
        )


def _one_line(result: object) -> str:
    stdout = getattr(result, "stdout", None)
    if not isinstance(stdout, str):
        raise LlmCoordError(ErrorCode.REPOSITORY_UNSAFE, "Git output was not text")
    value = stdout.strip()
    if not value or "\x00" in value or "\n" in value:
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "Git returned ambiguous object identity output",
        )
    return value


def _validate_ident_part(value: str, label: str) -> str:
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > 512
        or any(ord(ch) < 32 or ord(ch) == 127 or ch in "<>" for ch in cleaned)
        or not cleaned.strip(_GIT_IDENT_CRUD)
    ):
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            f"Git {label} is not a valid commit identity value",
        )
    return cleaned


def _validate_commit_identity(identity: CommitIdentity) -> CommitIdentity:
    if not isinstance(identity.timestamp, str) or not _GIT_TIMESTAMP.fullmatch(
        identity.timestamp
    ):
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "commit export timestamp is invalid",
        )
    return CommitIdentity(
        author_name=_validate_ident_part(identity.author_name, "author name"),
        author_email=_validate_ident_part(identity.author_email, "author email"),
        committer_name=_validate_ident_part(identity.committer_name, "committer name"),
        committer_email=_validate_ident_part(
            identity.committer_email, "committer email"
        ),
        timestamp=identity.timestamp,
    )


def format_commit_timestamp(now: datetime | None = None) -> str:
    """Return a Git raw timestamp (``<unix-seconds> <tz-offset>``)."""

    instant = (now if now is not None else datetime.now().astimezone()).astimezone()
    offset = instant.strftime("%z") or "+0000"
    return f"{int(instant.timestamp())} {offset}"


def read_commit_identity(repository: Path) -> tuple[str, str, str, str]:
    """Read configured Git author and committer name/email for ``repository``."""

    user_name = read_git_identity_config(repository, "user.name")
    user_email = read_git_identity_config(repository, "user.email")
    author_name = read_git_identity_config(repository, "author.name")
    author_email = read_git_identity_config(repository, "author.email")
    committer_name = read_git_identity_config(repository, "committer.name")
    committer_email = read_git_identity_config(repository, "committer.email")

    resolved_author_name = author_name if author_name is not None else user_name
    resolved_author_email = author_email if author_email is not None else user_email
    resolved_committer_name = (
        committer_name if committer_name is not None else user_name
    )
    resolved_committer_email = (
        committer_email if committer_email is not None else user_email
    )

    if any(
        value is None or not value.strip()
        for value in (
            resolved_author_name,
            resolved_author_email,
            resolved_committer_name,
            resolved_committer_email,
        )
    ):
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "commit export requires Git user.name and user.email to be "
            "configured for the repository",
        )
    assert resolved_author_name is not None
    assert resolved_author_email is not None
    assert resolved_committer_name is not None
    assert resolved_committer_email is not None
    return (
        _validate_ident_part(resolved_author_name, "user.name"),
        _validate_ident_part(resolved_author_email, "user.email"),
        _validate_ident_part(resolved_committer_name, "user.name"),
        _validate_ident_part(resolved_committer_email, "user.email"),
    )


def validate_export_branch_name(repository: Path, branch_name: str) -> str:
    """Validate a local branch name and return ``refs/heads/<branch_name>``."""

    if (
        not isinstance(branch_name, str)
        or not branch_name
        or len(branch_name) > 256
        or branch_name.startswith("-")
        or branch_name.startswith("refs/")
        or branch_name in {"HEAD", "@"}
        or "@{" in branch_name
        or ".." in branch_name
        or branch_name.endswith("/")
        or branch_name.endswith(".lock")
        or any(ord(ch) <= 32 or ord(ch) == 127 for ch in branch_name)
    ):
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "invalid Git branch name for commit export",
            {"branch": branch_name},
        )
    branch_check = run_git(
        repository, ["check-ref-format", "--branch", branch_name], check=False
    )
    if branch_check.returncode != 0 or str(branch_check.stdout).strip() != branch_name:
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "invalid Git branch name for commit export",
            {"branch": branch_name},
        )
    ref = _HEADS_REF_PREFIX + branch_name
    ref_check = run_git(repository, ["check-ref-format", ref], check=False)
    if ref_check.returncode != 0:
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "invalid Git branch name for commit export",
            {"branch": branch_name},
        )
    return ref


def internal_export_ref(repository: Path, intent_id: str) -> str:
    """Return a deterministic internal ref under ``refs/llm-coord/exports/``."""

    if not isinstance(intent_id, str) or not intent_id or len(intent_id) > 128:
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID, "invalid export intent ID for internal ref"
        )
    if _TASK_ID.fullmatch(intent_id) and not intent_id.startswith("sha256-"):
        ref = _EXPORT_REF_PREFIX + intent_id
    else:
        digest = hashlib.sha256(intent_id.encode("utf-8")).hexdigest()[:32]
        ref = _EXPORT_REF_PREFIX + "sha256-" + digest
    check = run_git(repository, ["check-ref-format", ref], check=False)
    if check.returncode != 0:
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "export intent ID did not produce a valid internal Git reference",
        )
    return ref


def validate_export_ref(repository: Path, ref: str) -> str:
    """Ensure ``ref`` is a valid branch or internal export reference."""

    if not isinstance(ref, str) or not ref or len(ref) > 384:
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE, "invalid commit export Git reference"
        )
    if ref.startswith(_HEADS_REF_PREFIX):
        return validate_export_branch_name(
            repository, ref.removeprefix(_HEADS_REF_PREFIX)
        )
    if ref.startswith(_EXPORT_REF_PREFIX):
        suffix = ref.removeprefix(_EXPORT_REF_PREFIX)
        if (
            not suffix
            or suffix.startswith("-")
            or ".." in suffix
            or "@{" in suffix
            or suffix.endswith("/")
            or suffix.endswith(".lock")
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in suffix)
        ):
            raise LlmCoordError(
                ErrorCode.REPOSITORY_UNSAFE, "invalid internal export Git reference"
            )
        check = run_git(repository, ["check-ref-format", ref], check=False)
        if check.returncode != 0:
            raise LlmCoordError(
                ErrorCode.REPOSITORY_UNSAFE, "invalid internal export Git reference"
            )
        return ref
    raise LlmCoordError(
        ErrorCode.REPOSITORY_UNSAFE,
        "commit export may only target refs/heads/ or refs/llm-coord/exports/",
    )


def resolve_export_parent(repository: Path, onto: str | None) -> str:
    """Resolve ``onto`` (or checkout ``HEAD`` when ``None``) to an exact commit OID."""

    if onto is None:
        result = run_git(
            repository,
            ["rev-parse", "--verify", "--end-of-options", "HEAD^{commit}"],
            check=False,
        )
        if result.returncode != 0:
            raise LlmCoordError(
                ErrorCode.CONFIG_INVALID,
                "checkout HEAD does not point to a commit; "
                "pass --onto REV or create an initial commit first",
            )
        return resolve_exact_commit(repository, _one_line(result))
    if (
        not isinstance(onto, str)
        or not onto
        or len(onto) > 256
        or onto != onto.strip()
        or onto.startswith("-")
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in onto)
    ):
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "invalid --onto Git revision",
            {"onto": onto},
        )
    result = run_git(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{onto}^{{commit}}"],
        check=False,
    )
    if result.returncode != 0:
        raise LlmCoordError(
            ErrorCode.CONFIG_INVALID,
            "could not resolve --onto revision to a commit",
            {"onto": onto},
        )
    return resolve_exact_commit(repository, _one_line(result))


def checked_out_branches(repository: Path) -> set[str]:
    """Return every ``refs/heads/...`` checked out (including unborn HEADs)."""

    branches: set[str] = set()
    head = run_git(repository, ["symbolic-ref", "-q", "HEAD"], check=False)
    if head.returncode == 0:
        target = str(head.stdout).strip()
        if target.startswith(_HEADS_REF_PREFIX):
            branches.add(target)
    listed = run_git(
        repository, ["worktree", "list", "--porcelain", "-z"], check=False, text=False
    )
    if listed.returncode == 0 and isinstance(listed.stdout, bytes):
        for field in listed.stdout.split(b"\0"):
            if field.startswith(b"branch "):
                ref = field[len(b"branch ") :].decode("utf-8", errors="surrogateescape")
                if ref.startswith(_HEADS_REF_PREFIX):
                    branches.add(ref)
    return branches


def read_export_ref(repository: Path, ref: str) -> str | None:
    """Return the commit an export ref points at, or ``None`` if absent."""

    validated = validate_export_ref(repository, ref)
    return _read_ref(repository, validated)


def assert_export_ref_absent(
    repository: Path,
    ref: str,
    *,
    branch_name: str | None = None,
    case_insensitive: bool = False,
) -> None:
    """Refuse if ``ref`` exists, is checked out, or collides with an existing ref."""

    validated = validate_export_ref(repository, ref)
    details: dict[str, object] = {"ref": validated}
    if branch_name is not None:
        details["branch"] = branch_name
    existing = _read_ref(repository, validated)
    if existing is not None:
        details["actual_oid"] = existing
        raise LlmCoordError(
            ErrorCode.TARGET_MOVED,
            "branch already exists; choose a new --branch name"
            if branch_name is not None
            else "export reference already exists; choose a new --intent ID",
            details,
        )
    if validated.startswith(_HEADS_REF_PREFIX):
        active = checked_out_branches(repository)
        if validated in active or (
            case_insensitive
            and any(item.casefold() == validated.casefold() for item in active)
        ):
            raise LlmCoordError(
                ErrorCode.TARGET_MOVED,
                "branch is checked out by a worktree; choose a new --branch name",
                details,
            )
    # Check ancestor and descendant D/F conflicts as well as case-insensitive
    # collisions before creating objects or recording an intent.
    parts = validated.split("/")
    for depth in range(3, len(parts)):
        ancestor = "/".join(parts[:depth])
        if _read_ref(repository, ancestor) is not None:
            raise LlmCoordError(
                ErrorCode.TARGET_MOVED,
                "branch name conflicts with an existing reference; "
                "choose a new --branch name"
                if branch_name is not None
                else "export reference conflicts with an existing reference",
                details,
            )
    all_refs = run_git(repository, ["show-ref"], check=False)
    if all_refs.returncode == 0 and isinstance(all_refs.stdout, str):
        folded = validated.casefold()
        for line in all_refs.stdout.splitlines():
            _, _, other = line.partition(" ")
            if not other:
                continue
            if other == validated or other.startswith(validated + "/"):
                raise LlmCoordError(
                    ErrorCode.TARGET_MOVED,
                    "branch already exists or conflicts with an existing reference; "
                    "choose a new --branch name"
                    if branch_name is not None
                    else "export reference conflicts with an existing reference",
                    details,
                )
            if case_insensitive:
                other_folded = other.casefold()
                if (
                    other_folded == folded
                    or other_folded.startswith(folded + "/")
                    or folded.startswith(other_folded + "/")
                ):
                    raise LlmCoordError(
                        ErrorCode.TARGET_MOVED,
                        "branch collides with an existing reference on this "
                        "case-insensitive filesystem; choose a new --branch name"
                        if branch_name is not None
                        else "export reference collides with an existing reference",
                        details,
                    )


def verify_export_tree_exists(repository: Path, tree_oid: str) -> bool:
    """Return True if ``tree_oid`` is present as a Git tree object."""

    if not isinstance(tree_oid, str) or not _OBJECT_ID.fullmatch(tree_oid):
        return False
    result = run_git(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{tree_oid}^{{tree}}"],
        check=False,
    )
    if result.returncode != 0:
        return False
    return _one_line(result).casefold() == tree_oid.casefold()


def verify_export_commit(
    repository: Path,
    commit_oid: str,
    *,
    expected_tree_oid: str,
    expected_parent_oid: str,
) -> bool:
    """Verify ``commit_oid`` exists with the exact expected tree and single parent."""

    if not isinstance(commit_oid, str) or not _OBJECT_ID.fullmatch(commit_oid):
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE, "recorded export commit ID is invalid"
        )
    commit_check = run_git(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{commit_oid}^{{commit}}"],
        check=False,
    )
    if commit_check.returncode != 0:
        return False
    if _one_line(commit_check).casefold() != commit_oid.casefold():
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE, "recorded export commit ID did not resolve"
        )
    tree_check = run_git(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{commit_oid}^{{tree}}"],
        check=False,
    )
    parent_check = run_git(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{commit_oid}^1"],
        check=False,
    )
    second_parent = run_git(
        repository,
        ["rev-parse", "--verify", "--end-of-options", f"{commit_oid}^2"],
        check=False,
    )
    if (
        tree_check.returncode != 0
        or parent_check.returncode != 0
        or second_parent.returncode == 0
        or _one_line(tree_check).casefold() != expected_tree_oid.casefold()
        or _one_line(parent_check).casefold() != expected_parent_oid.casefold()
    ):
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE,
            "recorded export commit does not match its expected tree or parent",
        )
    return True


def create_export_commit(
    repository: Path,
    *,
    tree_oid: str,
    parent_oid: str,
    message: str,
    identity: CommitIdentity,
) -> str:
    """Create one deterministic export commit without moving HEAD or any ref.

    Hooks and commit signing are disabled via ``run_git`` and ``--no-gpg-sign``.
    Caller is responsible for holding the checkout pin and common-store lock.
    """

    if not verify_export_tree_exists(repository, tree_oid):
        raise LlmCoordError(
            ErrorCode.REPOSITORY_UNSAFE, "export tree object is unavailable"
        )
    parent = resolve_exact_commit(repository, parent_oid)
    checked = _validate_commit_identity(identity)
    if not isinstance(message, str) or not message.strip() or "\x00" in message:
        raise LlmCoordError(ErrorCode.CONFIG_INVALID, "invalid commit export message")
    result = run_git(
        repository,
        [
            "-c",
            "i18n.commitEncoding=UTF-8",
            "commit-tree",
            "--no-gpg-sign",
            tree_oid,
            "-p",
            parent,
        ],
        input_data=message,
        extra_env={
            "GIT_AUTHOR_NAME": checked.author_name,
            "GIT_AUTHOR_EMAIL": checked.author_email,
            "GIT_AUTHOR_DATE": checked.timestamp,
            "GIT_COMMITTER_NAME": checked.committer_name,
            "GIT_COMMITTER_EMAIL": checked.committer_email,
            "GIT_COMMITTER_DATE": checked.timestamp,
        },
    )
    return resolve_exact_commit(repository, _one_line(result))


def create_export_ref(
    repository: Path,
    *,
    ref: str,
    commit_oid: str,
    reflog_message: str,
    branch_name: str | None = None,
    allow_existing_match: bool = False,
    case_insensitive: bool = False,
) -> ExportRefPublication:
    """Create one new export ref by compare-and-swap against absent.

    Never moves an existing branch or touches HEAD. When ``allow_existing_match``
    is True (resuming a durable write-ahead ref publication after a crash), an
    existing ref already pointing at ``commit_oid`` is accepted without rewriting.
    """

    validated = validate_export_ref(repository, ref)
    new_oid = resolve_exact_commit(repository, commit_oid)
    clean_log = "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in reflog_message)[
        :256
    ].strip()
    if not clean_log:
        clean_log = "loupe export"
    details: dict[str, object] = {"ref": validated}
    if branch_name is not None:
        details["branch"] = branch_name

    if allow_existing_match:
        existing = _read_ref(repository, validated)
        if existing == new_oid:
            return ExportRefPublication(
                ref=validated, commit_oid=new_oid, created=False
            )
        if existing is not None:
            details["actual_oid"] = existing
            raise LlmCoordError(
                ErrorCode.TARGET_MOVED,
                "branch already exists; choose a new --branch name"
                if branch_name is not None
                else "export reference already exists; choose a new --intent ID",
                details,
            )

    if validated.startswith(_HEADS_REF_PREFIX):
        active = checked_out_branches(repository)
        if validated in active or (
            case_insensitive
            and any(item.casefold() == validated.casefold() for item in active)
        ):
            raise LlmCoordError(
                ErrorCode.TARGET_MOVED,
                "branch is checked out by a worktree; choose a new --branch name",
                details,
            )

    update = run_git(
        repository,
        [
            "update-ref",
            "--no-deref",
            "-m",
            clean_log,
            validated,
            new_oid,
            "",
        ],
        check=False,
    )
    if update.returncode != 0:
        current = _read_ref(repository, validated)
        if allow_existing_match and current == new_oid:
            return ExportRefPublication(
                ref=validated, commit_oid=new_oid, created=False
            )
        details["actual_oid"] = current
        raise LlmCoordError(
            ErrorCode.TARGET_MOVED,
            "branch already exists; choose a new --branch name"
            if branch_name is not None
            else "export reference already exists or conflicts with an existing ref",
            details,
        )

    confirmed = _read_ref(repository, validated)
    if confirmed != new_oid:
        raise LlmCoordError(
            ErrorCode.INTERNAL_RECOVERABLE,
            "Git accepted the export ref update but confirmation did not match",
        )
    return ExportRefPublication(ref=validated, commit_oid=confirmed, created=True)


__all__ = [
    "CommitIdentity",
    "ExportRefPublication",
    "TaskRefPublication",
    "assert_export_ref_absent",
    "checked_out_branches",
    "create_export_commit",
    "create_export_ref",
    "create_result_commit",
    "format_commit_timestamp",
    "internal_export_ref",
    "publish_task_ref",
    "publish_validated_result",
    "read_commit_identity",
    "read_export_ref",
    "read_task_ref",
    "resolve_export_parent",
    "validate_export_branch_name",
    "validate_export_ref",
    "verify_export_commit",
    "verify_export_tree_exists",
]
