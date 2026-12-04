# Isolated workspaces

An isolated conversation uses a private linked worktree containing the selected
checkout's current source. Opening it copies current working bytes, including
dirty tracked files, deletions, ordinary untracked files, contained source
symlinks, and binary source. The primary checkout's files, index, branch, and
HEAD stay unchanged. The private index starts at the selected HEAD; it does
not reproduce the primary checkout's staged-versus-unstaged split.

```sh
loupe workspace hydrate . --plan
loupe chat --workspace isolated --approve-secret .env
```

The preview is read-only. Its secret approvals do not authorize a later
conversation: repeat an exact `--approve-secret PATH` on the command that opens
the isolated conversation. Multiple files require repeated flags. Opening without
consent still succeeds: each unapproved secret is omitted with an exact-path
notice naming `--approve-secret PATH`. Checks that need that file may fail;
reopen with the flag to supply it. Consent is bound to that one new conversation; it cannot be added during resume, applied
to shared mode, or reused automatically after switching models.

The same flags work with `loupe session open --workspace isolated`. Runtime
consent names paths only. Do not put secret values in command arguments.

## Source and runtime

The source snapshot includes current working bytes, independent of Git's index.
Creation crosses the publication barrier, checks pending recovery, scans prior
outside-edit observations, and captures a bounded source manifest. It pins HEAD
and Git configuration origins, ignore rules, attributes, and local/global
exclude-file identities. A changed policy or source snapshot invalidates
creation. Git filters, submodules, protected source files, and unborn repositories
require an explicit supported adapter or an initial commit; this implementation
refuses them instead of running a filter or fetching objects.

### Admission counts

The defaults admit up to 50,000 source paths and inventory up to 100,000 entries:

```toml
[isolated]
source_max_paths = 50000
hydration_max_entries = 100000
```

Both settings accept positive integers up to 100,000. Count refusals name
`isolated.source_max_paths` or `isolated.hydration_max_entries` and the active
limit. Inventory counts include ordinary source, directories and administration;
100,000 source files therefore cannot fit the 100,000-entry ceiling. The 4 MiB
metadata, depth 64 and 10-second inventory limits still apply. Source capture
retains its 256 MiB per-file and 1 GiB total bounds; hydration copies retain the
limits below. Increasing a count never bypasses another bound, source identity
checks, no-follow traversal, secret screening or exact-file consent.

The preview uses the selected profile's saved hydration count; explicit
`--max-entries` wins. Restart the daemon after changing these settings so new
opens, safe points, runtime discovery and switching use the same effective
admission counts.

Shared session admission accepts up to 50,000 source paths. Clean ownership
handoff checks up to 100,000 paths in either mode, covering the highest
configurable isolated count even when a different profile takes over. If a
clean checkout stopped accepting tasks under 0.1.0a4's 20,000-path handoff
limit, upgrade and resume the existing session. The next handoff rechecks
source and retains its workspace and proposals. Cutover has separate
[checkpoint budgets](workspace-cutover.md#preview-every-mapping-before-applying).
See the [handoff and cutover measurements](experiments/authority-scale-c24-2026-11-17.md).

Every one of these counts starts from one `git ls-files` listing of tracked
and nonignored untracked paths. That listing has its own budgets: 16 MiB of
Git output and 30 seconds. Long path names can exhaust the byte budget below
the path-count limits; 100,000 paths averaging about 170 bytes exceed it. An
overrun is a `REPOSITORY_UNSAFE` refusal that names the operation and the
budget, for example `shared session admission could not list source paths:
Git exceeded its 16 MiB byte budget for path names; …`. Its details carry
`budget` (`bytes` or `time`) and `limit_bytes` (16777216) or `limit_seconds`
(30), never a path count. Isolated admission and its later source captures
report `isolated source capture`. A clean handoff reports `clean handoff` with
`CHECKOUT_FOREIGN_RECOVERY_REQUIRED`, like a count refusal. The task that
needed the checkout is refused and nothing is parked. At daemon startup,
recovery skips that checkout, so the daemon starts and its open isolated
workspaces and in-flight shared executions stay as they were; the next task
or restart retries the handoff. To fit the byte budget, ignore generated
untracked files or shorten long path names; for the time budget, let disk
activity settle. Then retry. Cutover reports the same message with
`CUTOVER_BLOCKED`.

The [recorded synthetic admission experiment](experiments/isolated-admission-c18-2026-10-30.md)
explains the defaults and the remaining 100,000-file refusal. These are count
limits, not promises that every checkout layout or body size fits other bounds.
The existing 20,000-entry optional generated-process-output classifier remains
bounded separately. Larger process workspaces can retain ordinary unknown build
output as recovery evidence. Private-source scrubbing keeps its five-second and
1 GiB bounds and uses the configured inventory count. Protected value receipts
retire only after the whole scrub completes; an incomplete scrub preserves the
worktree and receipt for a later recovery attempt and reports that deferral.
A stable ordinary leaf can be ruled out from its pinned byte length only when
it is too short to contain any retained private value. Other leaves retain
validated screening; all leaves charge their actual size and inventory count.

### Runtime copies

Ignored runtime is copied privately under the hydration policy:

- An ignored ordinary regular file receives a verified COW clone on a supported
  same-device filesystem, or a private byte copy. The clone probe modifies only
  disposable Loupe-owned files. Cross-device copies use private byte copying.
- A likely secret, such as `.env`, is optional. Without exact-file consent it
  is omitted, its path remains reserved as runtime, and the opening notice names
  `--approve-secret PATH`. An approved file receives a private copy with
  permissions no broader than `0600`, under private directories.
- Every file is read through no-follow descriptors and checked for source/path
  changes. File, apparent-byte, allocation, inventory, and free-space limits apply.
- Ignored `node_modules`, `.venv`, and `venv` roots use a directory adapter.
  The preview remains bounded without listing their descendants; materialization
  streams up to 200,000 entries and 5 GiB through no-follow descriptors, under a
  60-second copy budget. Files use private COW clones or copies, never hardlinks.
  Relative dependency links remain inside that tree or point at ordinary source
  packages copied into the same private workspace. Secret, excluded, administrative,
  and outside-checkout targets are refused.
- Virtualenv launchers, activation scripts, editable-install paths, and venv
  configuration are relocated into each private snapshot; other runtime data
  retains exact bytes. External Python links must match pinned `pyvenv.cfg`
  home/executable metadata and name a regular native Python executable. The
  adapter validates metadata without executing the interpreter. Command
  sandboxes expose that base interpreter read-only, including a different
  installed Python version. No installer runs automatically.
- Credential files inside dependency trees, such as a `.aws` directory or a
  `credentials.json` data file, are omitted with an exact-path notice unless
  individually approved. Library code named like a credential, such as
  `anthropic/lib/credentials/` or `google/auth/credentials.py`, is copied, since
  imports need it. Special files, escaping links, nested
  repositories, and unsupported mounts are refused. Administrative paths are
  excluded entirely.

Hydrated paths remain runtime-only even if a task changes `.gitignore`. Runtime
exclusions also reserve case and Unicode-normalization aliases: `LOCAL.DATA`
cannot expose hydrated `local.data` on a case-insensitive filesystem. This rule
is deliberately conservative on case-sensitive filesystems too; differently
cased source names cannot reuse a protected runtime path. Actual filesystem
paths are never rewritten. Runtime bytes do not enter ordinary model file tools,
source artifacts, source manifests, or proposals. Closing a conversation does
not copy runtime changes back to the primary checkout.

To keep one runtime file or directory before closing the session, preview an
explicit local export:

```sh
loupe workspace runtime export .env --session SESSION_ID --to /absolute/new.env
loupe workspace runtime export .env --session SESSION_ID --to /absolute/new.env --yes --allow-secret
loupe workspace runtime export build --session SESSION_ID --to /absolute/new-build --yes
```

The preview shows type, byte size, entry count and sensitivity. Nothing is copied
without `--yes`; likely secrets additionally require `--allow-secret`, even when
hydration was approved earlier. Sensitivity combines path names with bounded
local content screening for recognized credentials, including secrets late in
a file. Every invocation screens current bytes again. Export reads the live private runtime, including
regenerated files, while the session is idle. The destination's parent must
already exist and the destination must be new. The CLI resolves symbolic links
in that parent path first (macOS `/tmp` and `$TMPDIR` are links); the daemon
then refuses any link that appears in the resolved path during the copy. Export publishes a complete file
or tree atomically and never replaces an existing destination. Files and
directories have owner-only permissions. Failed copies remove their staging
entries and leave the destination absent.

Export into any linked shared checkout requires `--into-checkout`; tracked
source paths and their parent directories remain protected. A new destination
there must be ignored, so the source scanner cannot ingest exported runtime
bytes. Coordinator state,
Git administration and private workspaces cannot be destinations. Symlinks,
special files, source paths, changing trees and entries over the hydration
budgets are refused. Runtime contents never enter model context, source artifacts
or the source ledger. Only type, byte size, entry count, sensitivity and the
export disposition enter a redacted checkout event; source and destination names
are not recorded.

For checkout destinations, staging stays in the source session's verified
private Git directory. That directory and the destination must be on the same
filesystem; a cross-filesystem checkout export is refused before copying bytes.
This keeps in-progress copies out of source scans. Interrupted staging remains
private and is removed when the owning isolated workspace closes, including
after a daemon restart. For other destinations, staging uses their parent.

To make an exported file project source, first export outside the checkout, then
manually change ignore/tracking policy and place the reviewed file yourself.

## Explicit dependency rebuilds

When a dependency tree is too large to copy, contains an escaping store link,
or lives outside the checkout, configure a private rebuild in the shared
`config.toml`. Quote `.venv`: an unquoted dotted TOML key is a different table.

```toml
[isolated.rebuild]
".venv" = {argv = ["uv", "sync", "--frozen"], network = true, timeout_seconds = 120}
"node_modules" = ["npm", "ci", "--offline"]
```

The setting approves exactly these installer commands for new isolated
conversations in daemons that load this shared configuration. Restart each
daemon whose policy should change; other running daemons retain their loaded
settings. There is no default installer and no inferred command from package
manifests. A shorthand argv denies network access and has
a 60-second timeout. A table accepts `argv`, boolean `network` (default `false`),
and `timeout_seconds` from 1 through 300. `network = true` permits outbound IP
connections only during that installer, including local endpoints; it does not
enable networking for ordinary model commands or checks. Configure at most 16
nonoverlapping roots, each ending in `.venv`, `venv` or `node_modules`, with
1–64 argv items and at most 8 KiB of combined argument text. Roots must be
checkout-relative, ignored by Git, and contain no tracked source. Nested roots,
such as `web/node_modules`, work when the installer argv targets that directory.
Configuration can also be saved with a quoted key:

```sh
loupe config set 'isolated.rebuild.".venv"' '["uv", "sync", "--frozen"]'
loupe daemon restart
loupe workspace hydrate . --plan
```

The preview shows `rebuild` without traversing or copying the primary root,
including a missing root or an escaping primary symlink. Opening first pins and
validates ordinary source and copied runtime, then runs the explicit argv with
the private worktree as its current directory. The command sandbox permits
writes only under that dependency root, a disposable private home/cache and
the explicitly enabled installer-cache namespace described below.
Source, the primary checkout, provider credentials and Loupe state remain
protected. Installers that need other writable build outputs must be configured
for an appropriate dependency-root layout. Opening consent still controls any
copied credential files, including `.env` and `.npmrc`.

Installed trees have a 200,000-entry, 5 GiB apparent/allocation, depth-64 and
256 MiB per-file limit. Bounded metadata observations during execution stop an
installer when an observed limit is exceeded; final no-follow validation checks
all entries and links. This is not a filesystem quota, so a process can briefly
exceed a limit between observations. Escaping links, special files, mounts and
administration are refused; supported base-Python and copied-source package
links retain their existing validation rules. Installer output uses the normal
signature and actual-private-value screener, with a 64 KiB capture cap and at
most 2 KiB of screened diagnostics in a failure notice. Successful opening names
each privately rebuilt root. A failed installer leaves no partial root and the
conversation still opens with a notice; checks requiring that dependency may
then fail.

Rebuilds are durable creation steps. Recovery removes incomplete roots and the
journal-owned installer home before retrying the frozen command and network
policy. The journal stores configuration and compact metadata receipts, never
installer output or runtime bodies. A completed root changed before recovery
is preserved for attention. Later primary source edits arrive through ordinary
incoming synchronization. Primary dependency changes do not replace an
explicitly rebuilt root, and refresh never starts an installer. Held proposals
retain private generations as usual; closing disposes rebuilt dependencies once
no task or held proposal needs them.

Opening records the durable `rebuilding` stage under the publication and
physical-authority mutation locks, then releases them and the daemon dispatch
lock before running installers. Only a live ownership pin remains, preventing
another profile from taking over that checkout. Unrelated RPCs, commands,
checks and shared publication continue while the opening caller waits. A
concurrent open for the same session is refused promptly as setup already
running; it does not restart the installer or change its checkout binding.

Finalization reacquires the locks, verifies the private source and creation
identity still match, records the runtime receipts and marks the workspace
ready. Unexpected private source changes are preserved and quarantine the
workspace for recovery; edits in the primary checkout arrive through normal
incoming synchronization. Isolated opening/resume waits for the active daemon's
configured installer budget plus a bounded creation margin; other RPC timeouts
are unchanged. Every installer still has its configured time cap. Each open
uses a disposable installer home. Without the cache setting below its cache
is also disposable.

### Private installer cache

A profile can reuse downloaded artifacts between fresh isolated worktrees:

```toml
[isolated.rebuild]
cache = true
cache_max_bytes = 536870912
".venv" = ["uv", "sync", "--frozen"]
```

The cache is opt-in and private to the profile. The installer receives
`XDG_CACHE_HOME`, `UV_CACHE_DIR`, `npm_config_cache` and `PIP_CACHE_DIR` under
its selected namespace in the profile data directory. Its home still starts
empty and is removed afterwards. `UV_LINK_MODE=copy` prevents uv from linking
installed files to cached artifacts; completed cache artifacts and installed
trees with shared hardlinks are refused. Use only installers that verify the
lockfile and artifact hashes, such as `uv sync --frozen` and `npm ci`. A cache
does not grant network access or replace lockfile verification.

The default cap is 512 MiB, configurable from 64 KiB through 5 GiB. Cache
observations are bounded to 200,000 entries, depth 64 and five seconds; at most
32 namespaces remain after idle pruning. Least recently used namespaces are
retired first when the byte or namespace cap is exceeded. These are observed
limits, not a filesystem quota. An installer can briefly exceed them before
being stopped.

Installers sharing a namespace run one at a time, so one cannot consume a
second installer's temporary hardlinks. Different namespaces can build
concurrently. At namespace capacity, a new input waits for idle eviction before
installation. Shared lifetime leases keep pruning out until every installer
has stopped; after execution, a bounded exclusive validation must finish
before the workspace becomes ready. Waiting and installation hold neither
the daemon dispatch lock nor the publication lock. The configured positive
installer timeout also bounds cache admission and postflight waits; a
busy-cache failure removes the partial dependency root and names the prune
or disable command. The trusted supervisor retains the leases through
daemon-death teardown, including a TERM-ignoring installer; installers never
inherit lease FDs. Linux namespace containment may stop the writer promptly;
the lease still lasts until trusted supervisor teardown completes. A queued
installer rechecks the requested private-input
identity after acquiring its namespace lock, and reselects if a preceding
writer invalidated or rotated that namespace while it waited.

Model commands, managed background processes and configured checks cannot
read or write this cache. Checks retain their existing access outside the
cache, including network policy and ordinary output writes. A profile with
cache material or enabled caching requires a working command sandbox for
checks. If no sandbox is available, checks intentionally refuse to run so that
downloaded artifacts remain private. Turning caching off alone does not remove
this requirement while cache material remains. That protection lasts through
the daemon lifetime, including an explicit cache purge and a later installer.
Restore a working sandbox, or follow the disable, restart, purge and restart
steps below to resume checks without one. Cache-off profiles with no cache
material keep the previous check behavior.

All actual private output values, including ordinary values under non-secret
keys, contribute to a private HMAC input identity. A changed input set selects
its own namespace; returning to an earlier input set reuses its namespace if
it has not been invalidated or evicted. Private values and cache bodies are
absent from SQLite and recovery receipts. The HMAC key and cache metadata stay
in private profile files. Changed inputs during an install invalidate that
namespace's reusable identity.

Use `loupe workspace cache prune` to prune within the cap while installers
are idle, or `loupe workspace cache prune --all` to clear downloaded artifacts
and reset corrupt head/key metadata. A busy cache is preserved with an exact
retry command. Global lock files keep their inode identities. Durable
protection survives incomplete cleanup and prepared/replayed cache-enabled
rebuilds. To return fully to cache-off check behavior, disable the setting,
restart, purge and restart again:

```sh
loupe config set isolated.rebuild.cache false
loupe daemon restart
loupe workspace cache prune --all
loupe daemon restart
```

## Tasks and checks

Model reads and edits operate on the isolated source and its private proposal.
Approved model commands use disposable snapshots of the private source and
pending edits. Required checks verify the proposed source batch on the current
primary checkout in a disposable snapshot. Both receive exact private copies of
the isolated session's hydrated runtime files. Changing `.env` in a check does
not change either the session's `.env` or the primary checkout. Command changes
are discarded; file-tool edits remain the proposed source.

Command and check output remains available when ignored cache or build files
are present. Before output reaches the model, events, or check records, Loupe
redacts actual copied credential-file values and sensitive configuration values.
Values under secret-like keys (`PASSWORD=xy`) are redacted at any length; other
values, such as `DEBUG=true` or `PORT=8000`, only when at least eight characters
long, so ordinary output stays readable. Dependency trees are library code and
are not scanned for values, apart from approved credential files inside them;
screened source fixtures contribute only values of eight or more characters.
Known secret signatures are screened as well. Screening buffers complete lines,
so a value split across stdout reads cannot escape. Hook file returns containing
private values are refused. Private values are held only in memory for screening.
Runtime verification uses a process-keyed fingerprint; a daemon restart safely
makes old runtime check evidence stale.

Repeated checks reuse digests only while full file metadata still matches, and
reuse secret-classification booleans only for exact source content identities.
A verified COW/copy transfers its digest to that destination's exact metadata;
any later write invalidates it. Pinned private dependency snapshots use at most
four copy workers with eight files in flight. Source and target descriptors stay
pinned, source paths are rechecked, and all queued work drains before failure or
cleanup. Every invocation still receives its own writable private runtime.

On macOS/APFS, a clone of Loupe with its actual virtualenv (6,576 regular targets,
including interpreter links) ran repeated `.venv/bin/python -c pass` checks in
1.43–1.47 seconds, down from 3.03 seconds; cold runs were 1.79 seconds versus
3.91 seconds. These are full `CheckRunner.run` measurements including Git worktree
creation, private runtime copying, source checks, output screening, and cleanup,
with no provider request. Other filesystems retain private-copy fallbacks.

Commands use Loupe's minimal child environment by default. Opt into the
opening or resuming terminal's project variables with
`agent.command_environment = "session"`. Values pointing into the primary
checkout require an exact hydrated private equivalent; missing or escaping
paths refuse the launch with variable-name-only diagnostics. Held apply uses
its retained runtime generation. See
[command environments](command-environments.md) for filtering, names-only
inspection, output screening, reconnect behavior, and temporary owner-only
terminal capture for retained apply after the origin closes. Dependency
rebuilding requires the explicit shared setting above. An isolated session does
not grant additional access to provider credentials.

Configured MCP servers follow the same approval and plan-mode rules as shared
sessions. They remain external authority, outside the worktree's scope and
sandbox enforcement; isolation does not make them safe to trust. Exploration
helpers retain their read-only broker view and have no MCP access.

## Managed background processes

Agents can use `start_process` with an argv and checkout-relative cwd, inspect its
screened output with `process_output`, and end it with `stop_process`. Processes
run in the isolated session's private worktree. Pending file-tool edits are
installed there before launch; they still require normal checks and publication.
Stop existing processes before installing another pending file-tool overlay. Shared sessions refuse process starts. Between
tasks, switch with `/workspace isolated` to use them. Exploration helpers cannot
start or stop processes; plan mode permits output inspection only.

The `agent_commands` approval setting applies. An interactive process-start
approval is separate from approval for disposable `run_command` snapshots.
Processes use the same operating-system sandbox, C9 command environment and
secret-output screening as commands. They can write the private worktree and
their private home, but cannot read the primary checkout or provider state.
Each process retains at most 64 KiB of screened output; output inspection returns
the last 8 KiB and indicates truncation. Oversized lines are omitted. Recognized
secret material withholds remaining output, while actual copied private values
are replaced with `[private value]` before storage or model output. Managed
writers redact short private configuration values in output too. A private,
owner-bound receipt keeps credential-like launch-time values protected after the
original runtime changes or disappears and across daemon restarts. Source files
containing those values are withheld from file reads, searches, source artifacts
and publication; values already present in accepted opening source remain
usable. Only credential-like values guard source: recognized secret signatures,
values of secret-named keys (such as `*_TOKEN` or `PASSWORD`) that are more than
a plain word or number, mixed-case values with digits, and long opaque tokens.
Ordinary settings such as `PORT=3000`, `NODE_ENV=development` or a hostname stay
usable in source, so starting a dev server with a `.env` does not block code
that mentions its port. A refusal says how to recover: remove the value from
the file, or start a fresh isolated workspace. The receipt stays
outside SQL, source artifacts and model access, and is scrubbed by owned cleanup
once live work and held proposals release the workspace.

Ordinary command networking remains denied, including TCP/IP localhost listeners.
For local server/client workflows, both tools receive `LOUPE_PROCESS_SOCKET_DIR`,
an owner-only directory for this workspace's Unix-domain sockets. A server can
bind a socket there and `run_command` can connect from its disposable snapshot.
Other workspaces cannot read this directory. Export useful runtime files with
`workspace runtime export` before closing; scratch socket files are retired with
the workspace.

List and stop processes from the owning session's profile:

```sh
loupe workspace process list --session SESSION_ID
loupe workspace process stop PROCESS_ID --session SESSION_ID
```

Use global `--json` for structured records and `--profile PROFILE` for a
non-default profile. Notices include the exact profile-aware stop command.
Stopping ends the whole owned process group, first with SIGTERM and then SIGKILL
after a grace period. Closing the session stops its groups before cleanup. A mode
switch refuses while any process is starting, running, stopping or awaiting
identity verification, and names each process and its stop command. This notice
also applies just after a task finishes while its worker is settling. Incoming
source sync, runtime refresh and private cleanup wait with the same notice while
a process may still write. Process start, output and stop do not hold the daemon
or publication locks while waiting. Closing a daemon before process storage
initialization does not open or query a process database. Admission batches Git
metadata queries while retaining fresh checkout discovery and every authority
check. Git operations that can transform files keep their content-filter checks.

Migration 33 records the owner, binding generation, PID, process start identity
and process group. On restart Loupe stops a surviving group only when all process
identity checks match. It never signals a reused or unverifiable PID. Such a
record remains visible and blocks private mutations; retry its displayed stop
command after inspecting and ending the original process manually. Loupe only
retires it once it can verify the old group is gone. Held proposals continue to
retain their private files until apply or discard releases them. Newly generated
ignored runtime is scrubbed only under a verified unchanged opening ignore
policy; changed policy or unknown ordinary source preserves the private tree
for inspection. Runtime bytes never enter source recovery archives.

## Receive and publish source

Before model requests, checks, commands, and publication, Loupe receives complete
shared batches in event order and compares the current primary source for edits
made outside Loupe. Regular files with unchanged device, inode, mode, size,
mtime, and ctime reuse their stored source identity without rereading or
re-storing the body. The filesystem scan runs outside the publication lock;
its result is discarded if a publication races it. A crossing save or an
unavailable path keeps its last accepted version, reports a bounded path-only
deferral, and retries at the next safe point without failing the task. Unrelated
source changes can still advance. Where native file watchers run, a safe point
rereads only the paths they report and keeps every other identity from its
previous complete scan; anything a watcher cannot vouch for gives a full scan.
See [native file watchers](file-watchers.md).

Outside changes of any size reach the private worktree, including a branch
switch or a large lockfile update. A safe point applies them as consecutive
journaled steps of at most 50 paths and 4 MiB each; one larger file, up to the
capture's 256 MiB per-file limit, travels alone. Removals apply first, so a
file can become a directory of the same name. If a private file or link sits
where a directory now belongs, that subtree is deferred with a path-only notice
until the private path is resolved; the rest of the change still arrives.

A directory present when the isolated workspace opened can also become a file.
Loupe recognizes its implicit parent directories only from accepted source
children, after a no-follow check proves the private subtree still matches.
Unknown private entries stop this check before their bodies or subtrees are
read. Those directory identities are journaled before removing the subtree, and
the file arrives in a later journal. Private edits, added files or directories,
deletions, and changed links keep the directory in conflict. A directory that
changes after the check is deferred rather than recreated by normalization.

Ordinary safe points and private catch-up after confirmed auto publication or
held apply release the publication lock between complete journals. The next
step receives intervening published batches and captures current primary source
again, so an outside edit or publication replaces the remaining plan. A crash
between steps resumes from the last confirmed manifest. Retained-proposal
preparation and workspace-switch classification keep their existing atomic
barriers.

Screened source fixtures, such as tests containing fake credentials, synchronize
privately when their local copy is unchanged. Their bodies stay out of ordinary
source artifacts, proposals, and model file tools. A prepared journal stores only
identities and random staging tokens; incoming bodies live under the owned
private worktree's Git administration with `0700` directories and `0600` files.
If both copies changed, Loupe preserves the private file, retains the incoming
version there, and reports that path once. The conflict survives restart;
repeating a safe point does not repeat its notice. Recovery validates staged
content and recognizes only its frozen before/after identities. Incoming opaque
transitions keep the existing 8 MiB changed-path limit; a larger path is deferred
with a path-only notice while unrelated changes advance. Closing the
session removes this staging with its private Git registration.

Unchanged private paths receive the incoming version, including operator edits
already incorporated into another session's batch since this session's accepted
snapshot. Clean three-way text merges preserve private edits alongside incoming
changes when they share the accepted base. Binary and symlink changes retain
exact identities and do not merge. An outside edit that changes a path between
file, symlink, and directory kinds replaces an unchanged private path. A shared
batch with such a change, or one that meets a changed private path, remains a
conflict requiring explicit resolution.

An overlap preserves the private file and retains the incoming source artifact.
Unrelated paths can still advance. The conflict survives restart and later
incoming batches; publication stops until the preserved path is explicitly
resolved. Edit the source to the intended combined result and rerun its checks.
An incoming directory deletion preserves a container with private children;
move the children to their intended location and remove the empty container to
resolve that directory conflict. Recovery never recursively deletes it.

Auto mode publishes the checked, scoped source delta through the same batch
journal used by shared sessions. The primary checkout's HEAD, index, and refs
remain unchanged. Normal mode freezes a proposal for `/diff` and `/apply`.
Applying a held proposal merges it onto the current primary source and reruns
required checks with its retained private runtime generation and frozen check
configuration. Later private edits are preserved rather than added to that held
proposal. `/undo` reverses the published batch with exact-base validation and synchronizes the private source.
These operations remain available after daemon restart. A published task's
exact-base undo also remains available after its closed private workspace has
been retired; it uses retained publication data against the shared checkout.

Publication retains the shared limits: 50 paths, 256 KiB per regular file, and
4 MiB of retained original and candidate bytes. They limit what a session
publishes, not the outside source it receives. Runtime paths never enter source
proposals, including after ignore-rule changes or alternate path spellings.
The manual single-file publication RPC remains shared-only; isolated tasks use
batch publication.

## Recovery

Incoming source transitions are journaled before any filesystem write. Recovery
accepts only each path's recorded before or after state and checks all paths
before continuing. An unrelated third state is preserved for inspection instead
of being overwritten. The accepted source manifest and local transition journal
remain separate from the private worktree's detached Git HEAD.

Prepared source journals retain their complete replay manifest. Confirmation
advances the accepted manifest and generation, records each unresolved path's
complete conflict step, and clears the journal manifest in one SQLite
transaction. Only the latest eight applied rows per workspace remain for
diagnosis. Earlier conflicts keep their exact incoming and local artifact hashes
and private staging tokens independently of that window. A later step for the
same path replaces or clears its conflict using the existing resolution rules.

The schema upgrade validates and replays existing applied steps before retiring
them, including repeated paths and later resolutions. Unreadable evidence aborts
the whole upgrade; prepared rows stay unchanged. SQLite reuses the freed pages;
this upgrade does not vacuum or shrink an existing database's physical file.
Candidate artifacts and proposal references keep their existing lifetime.
Screened incoming staging belongs to the private Git registration and is removed
with that registration when its owned workspace is retired, including staging
left after a crash between confirmation and unlink.

A confirmed primary publication remains successful if private catch-up cannot
complete. The task records that private synchronization needs recovery; later
recovery confirms the published batch independently of the private error.

Each creation phase has a durable intent: planned, registered, source materialized,
optional dependency rebuilding, runtime hydrated, then ready. Interrupted rebuilds
recover from their frozen journal after partial roots and installer homes are
removed; completed receipts are validated before activation. After a daemon
crash, a ready workspace is reopened only when its exact registered worktree,
base HEAD, lock, and private ownership marker still match. Runtime exclusions are restored before model access.

Closing a conversation retires its private worktree and Git registration once
no task is running and no held proposal or unresolved publication still needs it.
A held proposal keeps its private runtime across close and daemon restart so
`/apply` can rerun its checks. Applying or discarding the last held proposal lets
cleanup proceed. Published undo history uses retained source changes and does not
need to keep runtime copies.

An incomplete creation is retired only when its existing source paths are
recognized creation output. A crash between Git registration and the private
ownership marker can be recovered when the worktree is empty apart from its Git
pointer and has the expected private lock reason. Copied runtime, dependency
roots, and screened source fixtures are disposable Loupe-owned files: cleanup
unlinks them through no-follow descriptors, including copies in owned recovery
archives. It never copies runtime changes back to the primary checkout.

Recovery moves ordinary source evidence through no-follow directory descriptors
into a private `.recovery-WORKSPACE_ID/files/` archive under Loupe's managed
worktree directory. This preserves later writes through an already-open source
file descriptor and removes only empty source directories. A crash after moving
a nested source file can resume from the archive. The source evidence persists
after retirement, outside source artifacts and model tools, under an owner-only
directory. Copied private runtime and screened source are not retained there.
Startup also scrubs recognizable private inputs from older owned archives.

Unknown files, directories, links, changed creation bytes, or ambiguous ownership
stop retirement. The remaining worktree and ordinary source evidence are
preserved, and the workspace is quarantined with the archive location in its
reason. Newly added files and replacements discovered during cleanup are
preserved too. Recovery never recursively removes the source worktree. Known
retired creations can be retried with the same session ID; ambiguous states need
operator inspection.

The private worktree is a cooperative filesystem boundary. Shell programs with
arbitrary same-user capabilities are not treated as hostile code. Normal command
approval and sandbox policies still apply.

### Runtime refresh and retained proposals

Isolated sessions recheck ignored runtime metadata at safe points before model
turns, commands and checks. A stable primary update replaces an unchanged
private copy; a private edit on both sides is preserved and produces one
path-only conflict notice. Changes during a running command, check or hook wait
until a later safe point. Dependency roots are inspected recursively by stat
receipts, so changes below an unchanged directory timestamp are detected without
reading unchanged file contents. New ignored inputs use the ordinary hydration
budgets and adapters. A change in ignore rules cannot turn a previously pinned
runtime input into source.

For example, with `local.data` already ignored, open
`loupe chat --workspace isolated`, then edit `local.data` in the primary checkout.
The next prompt or check adopts that stable update if the private copy is
unchanged. Editing both copies keeps the private version and reports
`Runtime conflict; preserved private copy: local.data` once for that primary
change, including across restart.

Discovery uses the configured hydration count (100,000 entries by default),
with 4 MiB of metadata, depth 64, and 10 seconds. Each runtime root's recursive
stat scan is separately bounded to 200,000 entries, depth 64, and 60 seconds. New regular-file
copies retain the 256 MiB per-file and 2 GiB aggregate apparent/allocation budgets;
dependency copies retain the adapter limits described above. See
[ADR 0009](adr/0009-isolated-runtime-hydration.md) for the full copy policy.

An incomplete inventory, unstable input, or copy failure emits a refresh deferral
and retries at a later safe point. Any prepared installation must recover before
another command or check can snapshot runtime. Unchanged stat-only refresh
medians were 62 ms at 10,000 dependency files and 213 ms at 50,000, from three
passes per size in a disposable synthetic repository. These measure detection,
not changed-tree copying; see the
[measurement record](experiments/runtime-refresh-c8-2026-10-18.json).

Exact `--approve-secret PATH` consent given when opening a conversation also
allows that file's later stable updates. Without opening consent, an appearing
or changed likely-secret file is reported and remains absent. Dependency
credential files still need their own exact-file consent. Notices contain paths,
never runtime values or secret digests.

Retaining a proposal freezes a private runtime generation and its check
configuration. `/apply` checks current shared source plus the held proposal
against that generation, including after a daemon restart. The live session can
adopt newer runtime without changing the held proposal's inputs. A changed
retained generation is refused rather than silently accepted.

Refresh stages private copies outside the shared publication lock. Installation
journals its before/after stat receipts, then atomically renames individual roots
under the publication lock. After a crash, recovery completes the recorded
whole generation before another action can use it; unrecorded staged copies are
discarded. Unexpected later private edits are preserved and require recovery.
When publication authority is attached, an installed receipt survives staging
cleanup until that authority acknowledges it; a later private write blocks that
acknowledgment and retains the recovery evidence.
Runtime contents never enter source batches, the source artifact store or
knowledge indexes. Frozen runtime copies remain only while their workspace and
retained proposals need them; closing a conversation removes the owned runtime
generation directory after those proposals have settled.

## Change a conversation's workspace

Between tasks, `/workspace isolated` creates a fresh private worktree through
Loupe's normal exact-source hydration and optional rebuild path. Use repeated
`--approve-secret PATH` options for exact ignored runtime files that need consent.
The same conversation, provider history, agent mode, and held proposals continue.

`/workspace shared` returns to the selected checkout. Unpublished source or held
proposals require one explicit choice:

- `--publish` in auto mode freezes a proposal, checks it with its private runtime
  and the session's command environment, and publishes through the normal fenced
  workflow. Failed or stale checks block the switch.
- `--hold` freezes private source as a proposal for `/apply TASK_ID`. Existing
  held proposals keep their original source workspace and protected runtime.
- `--export` creates an owner-only Git binary `.patch` and a self-contained `.patch.json`
  sidecar with exact before/result
  identities, modes, symlinks, binary bodies, and retained proposals. Runtime and
  screened source bytes are excluded.
- `--retain` keeps the old private worktree, including after the conversation
  closes. A later isolated switch creates a new worktree.
- `--discard` explicitly retires the candidate from the active conversation.
  Ordinary source is preserved by the existing safe cleanup/archive path.

Changed runtime alone requires `--retain` or `--discard` after a summary that
contains no runtime contents. Changed private source excluded by secret screening
also requires `--retain` or `--discard`. Unresolved incoming conflicts block every
choice.
Running tasks, ambiguous recovery, pending launches, active exports, commands,
refreshes, and workers that have not actually exited also block switching.

The RPC uses `workspace.switch_mode` with an owner-supplied `switch_intent_id`,
then `workspace.confirm_switch` with the returned exact bootstrap sequence.
Until confirmation, the source binding remains current and durable fences block
new tasks, retries, and edits. Confirmation increments the workspace binding
generation, revokes old read observations and context cursors, and preserves
conversation history. No task attempt changes mode: only later tasks use the new
binding. Clients must refresh the generation before launching them.

Intents persist requested, prepared, target_creating, transferring, confirming,
confirmed, rollback_pending, rolled_back, and attention_required states. Retrying
an intent returns its recorded target and never allocates a second worktree or
publishes its proposal twice. Resume returns the pending target bootstrap after
a lost response. An ownership handoff, a changed workspace identity or epoch,
or a changed private source or runtime requires attention rather than accepting
a stale bootstrap. Shared checkout source is not frozen: other sessions, editors
and Git may keep changing it during a switch. A new isolated target receives
those changes through incoming sync, and publication still checks exact bases.
A stopped switch names its intent; later task refusals repeat it. Use
`/workspace rollback SWITCH_INTENT_ID` to keep the source binding and retain an
abandoned target for inspection. Confirmed switches cannot reopen their source
binding; make a new switch instead. Clean and disposed workspaces remain eligible
for safe close-time cleanup; only deliberately retained or still-needed proposal
runtime stays pinned.

### Switch from scripts or another terminal

The standalone command uses the same conversation and mode-switch RPCs as chat:

```sh
loupe session switch SESSION_ID --to isolated
loupe session switch SESSION_ID --to isolated --approve-secret .env
loupe session switch SESSION_ID --to shared --hold
loupe --json session switch SESSION_ID --to shared --retain
```

Every `--to shared` invocation requires exactly one of `--publish`, `--hold`,
`--export`, `--retain`, or `--discard`, including a clean private workspace.
The dispositions have the same meaning and restrictions as the chat command
above. Dispositions apply only to shared targets; exact-file `--approve-secret`
consent applies only to a new isolated target. Invalid or missing choices are
refused locally before contacting the daemon. The result includes the private
state classification, runtime summary, binding generation, and any retained
proposal or export paths. Existing retryable refusals retain exit status 75.

The command prepares and confirms one exact target bootstrap. Supply
`--switch-intent-id ID` with `--to` to give a script a stable request identity;
retrying the same intent and arguments returns the recorded switch rather than
creating another worktree or publishing twice. A recorded result describes that
intent, even if a later switch has changed the conversation again.

After an interrupted request, inspect the pending intent and its
`bootstrap_sequence`, then acknowledge that exact sequence or roll it back:

```sh
loupe --json session resume SESSION_ID
loupe session switch SESSION_ID --confirm SWITCH_INTENT_ID --sequence SEQUENCE
loupe session switch SESSION_ID --rollback SWITCH_INTENT_ID
```

`session resume` exposes pending state without confirming it. Confirmation needs
both the intent ID and its exact target bootstrap sequence. Rollback keeps the
source binding; `rollback_pending` means an active switch worker still needs to
settle. Errors include profile-aware inspection and rollback commands. Each
operation uses the selected profile's locally retained session secret, without
opening a replacement conversation or asking for provider credentials.
For a session opened under a named profile, include that profile on the switch
and every retry, for example `loupe --profile work session switch SESSION_ID
--to isolated`.


## Export source changes

Export a held task proposal, a staged workspace candidate, or a published batch
as a portable patch, a content-addressed bundle, or an explicit Git commit (and
optional new local branch) without publishing it again:

```sh
loupe change export TASK_ID --to /absolute/new-change.patch
loupe change export CANDIDATE_ID --kind candidate --format bundle --to /absolute/new-change.json
loupe --json change export BATCH_ID --kind batch --to /absolute/new-batch.patch --intent export-review-1
loupe change export TASK_ID --format commit --branch review/my-change --message "Export reviewed change"
loupe --json change export BATCH_ID --format commit --onto HEAD~1 --intent export-commit-1
```

Loupe infers the source kind when the ID is unambiguous. Use `--kind proposal`,
`--kind candidate`, or `--kind batch` to disambiguate. Held proposals retain the
frozen files and original runtime protections of their task attempt, including
a proposal retained by a workspace switch. Later edits to the shared checkout
do not change a published batch's exported result.

The default `--format patch` writes a Git binary patch suitable for
`git apply --check` and `git apply` on the exact base. It preserves binary files,
executable modes and symlinks. Patch generation requires the exact before bytes;
if an older receipt cannot supply them, Loupe refuses rather than inventing a
base. Empty-directory-only changes also require a bundle. Use a bundle with a
new intent in either case.

`--format bundle` writes one JSON file with `format: loupe-source-bundle`,
version 1, a `files` manifest and a `bodies` map. Each entry records its relative
path and exact before/after identities. Body references are SHA-256 keys; values
in `bodies` are base64 bytes. A missing historical before body is represented by
its exact before identity and a null body reference. This is an exchange format;
Loupe does not provide a bundle import command. Each final artifact is limited
to 64 MiB.

`--format commit` builds one exact-base Git commit in a temporary private index
and prints its commit ID and target reference. Loupe never commits on its own
during tasks or publication; this format runs only when explicitly requested:

- `--branch NAME` creates the new local branch `refs/heads/NAME` at the exported
  commit. Without `--branch`, Loupe records an internal reference under
  `refs/llm-coord/exports/` so Git garbage collection keeps the commit reachable.
- `--onto REV` selects the parent commit; the default is the checkout's current
  `HEAD` commit.
- `--message TEXT` sets the commit message; if omitted, Loupe writes a default
  message naming only the source kind and ID.
- Each changed path's recorded before identity must match that path in the parent
  commit (content, mode, symlink target or absence). Mismatches are refused with
  the affected paths and a pointer to `--onto` or a patch export; Loupe does not
  perform a three-way merge. Paths subject to Git content conversions
  (`.gitattributes` filters/EOL/ident or `core.autocrlf`) and explicit directory
  markers are refused.
- Commit export never modifies `HEAD`, the checkout index, the working tree, any
  existing branch or tag, or remotes. Existing or checked-out branch names are
  refused and never moved. Git hooks and commit signing do not run. Open sessions
  and native watchers do not treat the export's ref as an outside Git operation
  or source edit.
- Author and committer identities come from Git's configured identity
  (`user.name` and `user.email`, with repository config overriding user global
  config); Loupe refuses clearly when identity is unset.
- `--to` and `--into-checkout` are valid only with `--format patch` or `bundle`;
  `--branch`, `--onto`, and `--message` require `--format commit`. Pushing, pull
  requests, and multi-commit series exports remain outside this command.

For file formats (`patch` and `bundle`), `--to` must name a new file with an
existing parent. Loupe never overwrites an existing destination, including an
unrelated file with identical contents.
It publishes with a hard link, which cannot replace a file, so the destination's
filesystem must support hard links. On exFAT, FAT and some network shares the
export is refused with that reason and leaves no temporary file behind.
Exporting into any discovered checkout requires `--into-checkout`; temporary
bytes are staged privately in its Git administration and must be on the same
filesystem as the destination. Private workspaces, Git administration and Loupe
storage remain unavailable as destinations. The resulting file is owner-only.
Runtime files and source containing recognized secrets or retained private
runtime values are refused with a path-only reason across all formats. Exported
bodies never enter the export journal or operational logs; screened artifacts
remain in the profile's private export storage.

Use a stable `--intent ID` and the same profile when a script may retry. Retrying
the same ID and arguments resumes its durable receipt: for file exports it
returns metadata for the same complete file without rewriting it; for commit
exports the intent fixes the parent commit, identity, message, target ref, and
commit timestamp so retrying after a crash at any step reproduces the exact same
commit ID and creates at most one reference (leaving at most unreferenced Git
objects before completion). A refusal includes the intent ID for an unchanged
retry. Changed arguments require a new intent. Changed staging files,
destination files, parent identities, or externally moved export refs require
inspection and are never silently adopted.
