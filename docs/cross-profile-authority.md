# Working across profiles on one checkout

Loupe allows one cooperating publisher per physical checkout under an OS account.
Profiles keep separate credentials and histories; ownership prevents their
publication barriers from overwriting each other's same-base changes. This is
ADR 0010's bounded physical ownership contract. Ordinary upgrades retain the
legacy claim-backed execution regime and all task refs. The explicit,
irreversible [workspace cutover](workspace-cutover.md) advances a reviewed
checkout through `legacy → transition → workspace`; it is never automatic.

[ADR 0011](adr/0011-claim-free-start-for-new-checkouts.md) (accepted) describes
first registration for new checkouts. Package G6 adds durable registration
provenance, the account-wide legacy inventory, six-case classification and the
v3 marker parser; regime selection and v3 marker writes remain deferred to G7.

## Inspect or observe from another profile

```sh
loupe --profile work --json workspace status .
loupe --profile benchmark --json workspace observe src/example.py --repo .
loupe --profile benchmark doctor
```

Status includes `authority.state`, `owner_profile`, PID/process-start evidence,
the opaque unfinished-journal locator when present, and
`cooperative_read_barrier`. States distinguish `owned`, `observed_only`,
`recovery_required`, `foreign_recovery`, and `identity_changed`.

`workspace observe` reads ordinary source without opening an editable session.
Its response explicitly reports `cooperative_read_barrier: false` and
`edit_capability: false`. It may observe a multi-file publication in progress;
it never records an edit base or grants staging authority. Ignored runtime,
private paths and recognized secret material remain excluded. Histories, staged
proposals, status and doctor remain inspectable when mutation is blocked.

## Acquisition, idle handoff and workers

Opening/resuming an editable session, launching work, applying/undoing a proposal,
and managed publication/recovery acquire ownership. Model reads and preparation
participating in the cooperative barrier hold pins too. An actual running or
queued worker retains its pin through cancellation of its asyncio waiter and
shutdown bookkeeping. Active legacy reservations also prevent idle release.

Another operation in the same profile waits for a live mutation on that checkout
without holding the authority manager's global lock. Acquisition then revalidates
physical identity, database binding and the final marker. A dirty marker left by
an operation that has stopped still requires exact recovery.

When pins and active reservations drain, a clean owner releases after 30 seconds
idle. Background advisory scans do not reset that clock. An open conversation or
settled held proposal does not own a checkout forever. Releasing ownership keeps
the held proposal's private runtime available for a later `/apply`.

A new ownership period verifies the checkout and database binding, re-observes
stable current source, advances the workspace epoch and emits a bounded
history-gap notice. The model and terminal are told to re-read source. Loupe does
not reconstruct another profile's intermediate publications. Retained proposals
keep their original bases and still require normal merge/check/base validation.
The handoff checks up to 100,000 source paths in either profile. If the checkout
grew beyond that count, the refusal reports the observed count and limit.
Shared sessions and new sessionless runs admit up to 50,000 paths. See the
[scale measurements](experiments/authority-scale-c24-2026-11-17.md).

Symlink aliases to the same physical root/admin objects contend on one key.
Independent clones have different keys. Linked user worktrees have separate
checkout keys and a shared short Git-store lock for shared administration.
Submodule checkouts and clones created with `git clone --separate-git-dir` are
also supported: their `.git` file must point to a self-contained administration
directory with no `commondir` pointer. Linked worktrees still require their
matching back-pointer and common-directory relationship.

## Stable refusals and recovery

| Error | Meaning and next step |
| --- | --- |
| `CHECKOUT_OWNED_BY_OTHER_PROFILE` | A kernel lock is held. Inspect the named owner or wait for clean idle release; retry is safe. |
| `CHECKOUT_FOREIGN_RECOVERY_REQUIRED` | A dirty/unknown marker or invalid database binding requires the recorded owner's journal. Stop and diagnose through that owner; another profile cannot replay or clear it. |
| `CHECKOUT_IDENTITY_CHANGED` | Root/admin objects or their Git relationship changed. Stop mutation and explicitly repair/re-register after inspecting the preserved state. |

For a known original owner with an intact database and journal:

```sh
loupe --profile OWNER task recover
loupe --profile OWNER --json workspace status .
```

Startup uses the same gate before any recovery side effect. Batch and manual
publication recovery require exact before/after path proofs; legacy publication
uses its exact execution/ref intent. Sessionless claims and executions retain
early authority journals bound to their physical checkout, so registering another
clone with the same remote cannot retarget retry or recovery. A third path state,
missing or ambiguous anchor, missing journal, unknown Git effect or mismatched
binding retains attention. An affected checkout does not prevent inspection or
work on an independent checkout.

Dirty is written and fsynced before an applicable journal or checkout side
effect. Clean is written only after durable events and verified final results.
A crash before the owning journal exists is intentionally not inferred to mean
"nothing happened". Shutdown can release a drained process's kernel descriptor
while retaining its dirty marker; this never grants a clean handoff.

There is no automatic authority repair/rebind command in G2. Do not delete,
unlink, replace or chmod authority files to bypass an error. Preserve the owning
profile's database, candidate/runtime evidence and opaque journal locator while
investigating an unresolved state.

## Storage and guarantee limits

The authority root is the account directory returned by
`getpwuid(geteuid()).pw_dir`, followed by `.llm-coord/physical-authority/v1`.
`HOME`, XDG variables, profile directories and `LLM_COORD_*` overrides cannot split
that lock domain. Files/directories must be owned and private, have no symlink
components and use verified supported local filesystem semantics. Checkout/admin
storage must also have supported local identity/locking semantics.

The current supported filesystem names are `apfs`, `hfs`, `ext2`, `ext3`, `ext4`,
`xfs`, `btrfs`, `zfs`, `tmpfs` and `overlay`. The authority root, checkout, Git
administration directory and common Git store must each pass this check.
Refusals name the detected filesystem, for example `detected 'virtiofs'`.

Other names fail closed under ADR 0010 until their identity, locking and durable
replacement semantics have been verified. This includes `9p` and `drvfs` (such
as WSL `/mnt/c`), `virtiofs` (used by some devcontainers), `exfat`, `ecryptfs` and
FUSE filesystems, even if managed operations worked there before G2. Keep the
checkout and account authority root on supported local storage; the authority
root cannot be redirected with environment variables. Status, doctor and
read-only observation remain available to diagnose a refusal. Adding support
for another filesystem requires an explicit change to this contract.

The lock inode is held with `flock`; PID metadata, including process start time,
is diagnostic. Loupe never unlinks a lock inode to bypass live ownership or a
dirty journal. The explicit [maintenance flow](#inspect-and-prune-ownership-records)
may retire a verified dead, clean, unbound record only while holding both its
ownership lock and the account-wide maintenance barrier.
Versioned, checksummed, atomically replaced and fsynced markers contain physical
identity and opaque journal metadata, never source/runtime bytes or secret
content hashes. Each control database has a random instance ID bound to an
external private witness and its physical database object. A copied/replaced
SQLite object or missing witness cannot inherit authority merely by reusing a
profile name.

An in-place manual restore that preserves the database inode and instance ID can
roll back both local witnesses and is unsupported. G2 provides no general
anti-rollback proof, restore-generation migration, global cross-profile revision
stream or old-binary downgrade fence. Stop old daemons and upgrade every
participating profile: pre-G2 binaries ignore this protocol. Arbitrary same-UID
programs and raw editor/Git writers are outside the cooperative guarantee and
retain the documented external final-check/rename race boundary. Network-backed
or unknown filesystem semantics fail closed.

## Inspect and prune ownership records

```sh
loupe workspace authority status
loupe --json workspace authority prune
loupe workspace authority prune --apply
loupe workspace authority prune --include-other-profiles
```

`status` explains why each account-wide record is retained. `prune` is a dry run
until `--apply`; it removes only an unlocked, valid clean record whose recorded
checkout path is gone or now identifies a different physical checkout. This
profile's database bindings always preserve a record, including a missing
checkout. Transition/workspace markers (v2 cutover and v3 first-registration
markers) are permanent regime tombstones and are never pruned, even with
`--include-unrecorded`: moving a checkout must not restore legacy authority for
a new profile. Before retiring an eligible legacy record, `prune --apply`
records or updates its durable provenance record under `provenance/<key>.json`
with `marker_pruned: true`, so a later move or profile switch can never mistake
a pruned physical checkout for a new one. Dirty/attention markers, corrupt
storage, unknown contents and uncertain identity remain for diagnosis. No
command clears a live ownership lock or repairs a journal. The diagnostic path
does not select the ownership key or adopt history.

A profile sees only its own database bindings. A record last owned by another
profile or installation is therefore preserved as `other_profile` unless you add
`--include-other-profiles`. Use it only for profiles you no longer use, or when
you know the checkout was deleted rather than moved: a profile that still binds
a removed record refuses that checkout ("authority marker is missing for a
previously bound checkout"). Prefer running `prune` from the profile that last
owned the record, which the status output names.

Old records without a recorded path are listed and preserved by default. Use
`prune --include-unrecorded` to preview them explicitly, then add `--apply` to
retire eligible records. Every record written before this release lacks a path,
so their checkouts may still exist. Lock-only records without a valid clean marker still
require diagnosis. A short maintenance lock serializes retirement with opening a
new ownership lock. Upgrade all participating Loupe profiles before maintenance;
older binaries do not observe this maintenance barrier. Do not manually remove
lock files while a daemon can acquire ownership.

Managed operations require a verified supported local filesystem: `apfs`, `hfs`,
`ext2`, `ext3`, `ext4`, `xfs`, `btrfs`, `zfs`, `tmpfs` or `overlay`. Refusals include
the detected filesystem and this supported set in text and JSON details. `9p`
and `drvfs` (including WSL `/mnt/c`), `virtiofs`, exFAT, eCryptfs and FUSE remain
unsupported. Move the checkout and authority storage to a supported local
filesystem; warning-only operation is not enabled.


The daemon advertises `workspace.authority.maintenance.v1` for status/prune and
`workspace.cutover.recovery.v1` for the explicit forward-only recovery flow.
Clients can inspect `system.ping` capabilities before offering these commands;
capability discovery does not bypass physical ownership or journal validation.

## Registration provenance and legacy inventory (G6)

To establish whether a physical checkout has ever been registered under an OS
account without inspecting other profiles' private conversations:

- **Durable provenance.** Each acquired, transitioned or pruned physical key
  retains a checksummed, owner-only record at
  `<authority-root>/provenance/<physical-key>.json` and a monotonic local row in
  `checkout_registration_provenance` (control migration 36). Provenance tracks
  whether the key was ever registered, its monotonic regime and origin
  (`legacy`, `cutover` or `first_registration`), recorded paths and whether a
  legacy marker was retired by `authority prune`. It survives idle release,
  daemon restart, profile handoff, path renames and `authority prune`.
- **Account-wide legacy inventory.** Read-only inventory collection merges
  durable provenance, live markers, published participating-profile snapshots
  (`<authority-root>/inventory/profiles/<database-instance-id>.json`), this
  profile's registration tables, and strictly read-only peer profile scans gated
  by a SQLite authorizer that permits only registration and authority metadata
  tables (never sessions, tasks, events or checkpoints). Registrations whose
  paths no longer resolve without a physical-key binding are retained as
  unresolved registrations.
- **Fail-closed six-case classification.** Read-only classification
  distinguishes `old`, `missing`, `moved`, `pruned`, `new` and `ambiguous`
  checkouts without mutating authority state or choosing a regime. Any
  unresolved registration, unreadable/unsafe peer profile, corrupt provenance or
  inventory file, broken database binding or identity conflict fails closed as
  `ambiguous` (never `new`).
- **Version-3 first-registration marker format.** Version 3 defines a
  checksummed workspace marker with `regime_origin = "first_registration"`,
  `execution_contract = "workspace_v1"`, a `first_registration_id` and decision
  metadata, omitting cutover's `regime_intent_id` and `regime_checkpoint`.
  Pre-G6 (`0.1.0a4`/`0.1.0a5`) readers refuse unknown versions, so G6 parses and
  protects v3 markers as permanent tombstones while refusing all v3 writes until
  G7.
