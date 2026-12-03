# Loupe

Loupe is a coding agent that lives in your terminal. It shows concise progress
such as “Reviewing project files” and “Running checks,” followed by readable
assistant messages and results. Answers to questions appear while the model
writes them, with Markdown and syntax-colored code shown as complete blocks
arrive. When a task has edited files, its answer is previewed below the
conversation until Loupe accepts it, so a draft rejected by required checks
never enters your scrollback. If writing that answer is interrupted after the
files settle, the answer states only what happened; `/retry-answer` writes it
again without rerunning any edits. Routine
file reads, tool payloads, and reasoning text stay out of the conversation.
Answers remain in your terminal scrollback, with labeled dividers between
messages and a single “Done” after a task completes.

## Install on Mac

On macOS 15 or newer, with [Homebrew](https://brew.sh) installed:

```sh
brew install bkavuri-hwlr1/tap/loupe
loupe
```

Apple Silicon and Intel Macs are supported. Python and both provider SDKs are
included automatically; no source checkout or Python setup is needed.

For upgrades, removal, and migration from Magnifio or a previous `uv`
installation, see the [installation guide](packaging/README.md). Maintainers can follow the
[release guide](docs/macos-releases.md).

## Start here

```shell
loupe
```

Loupe opens immediately. Type `/login` whenever you're ready and choose:

- **Codex:** sign in through your browser with a ChatGPT subscription.
- **Anthropic:** enter a Claude API key in a hidden prompt.
- **OpenAI:** enter an OpenAI API key in a hidden prompt.

The provider picker also offers **Connect later**. Your account choice, model,
and effort level are remembered for the current profile. `/model` opens a
searchable list of models for the connected account, followed by the effort
levels that the selected model supports. `/effort` changes that setting later;
**Provider default** lets the service choose. Model and effort appear in the
header and `/status`. Opening `/model` automatically checks for newly available
models when its five-minute account cache expires. Use `/model --refresh` to
fetch the list immediately.

The picker opens at the recommended or newest models: Codex uses the provider's
priority, and API connections use model creation dates, with model versions as a
fallback when ordering metadata is missing. Older available models remain
selectable. Refreshing the list keeps your saved model and effort unchanged;
select a model and its effort setting, when offered, to switch.

Codex also gates visibility by client compatibility version. Loupe requests
version `0.155.0`. If a future release requires a newer compatible catalog
version, set `LLM_COORD_CODEX_MODELS_CLIENT_VERSION` to that `major.minor.patch`
version before launching Loupe, then run `/model --refresh`. This updates
discovery without changing the selected model or its supported effort controls.

The picker distinguishes models returned by the account from cached or reference
lists when discovery is unavailable. OpenAI API, Codex subscription, and Anthropic
connections use their own model lists and capability information. Models without
advertised effort controls do not get an invented effort menu.
Effort choices are also checked against what the connection accepts, including
cached lists. If a saved setting is no longer supported, use `/effort` to choose
another level. Provider failures show one error with a suggested next step.
Codex subscription requests retry connection failures up to twice before a
response begins. Timeouts, service rejections, and interrupted response streams
are not retried automatically.

You can switch accounts with `/provider`, enter a model ID directly with
`/model MODEL_ID`, inspect accounts with `/accounts`, or remove a saved login
with `/logout`. Changing provider, model, or effort starts a fresh conversation
after the current task is finished. Cancelling either picker preserves your
previous selection and conversation.

Start in your Git project folder, or choose one inside Loupe with `/cd PATH`.
The repository is registered automatically when you first use it. You can
explore the interface and connect accounts outside a Git repository too.

For development, install from this source checkout once:

```shell
uv tool install --editable '.[openai,anthropic]'
uv tool update-shell
```

Open a new terminal after installing. For checkout-only development,
`uv sync --all-extras` followed by `uv run loupe` works too. `loupe demo`
previews the conversation display without a model connection.

Before upgrading, let active tasks finish. Type `/detach` in each conversation
you want to resume and save the command it prints. `/exit` and Ctrl+D close a
conversation permanently. Stop every profile's daemon with `loupe daemon stop`
and `loupe --profile NAME daemon stop`.
Old daemons predating cross-profile authority ignore the new checkout lock.
Upgrade only after they stop; the next conversation starts the new daemon.
For Homebrew, set `HOMEBREW_NO_INSTALL_CLEANUP=1` during upgrade so cleanup does
not remove an interpreter still in use. See the
[0.1.0a5 upgrade notes](docs/release-notes/0.1.0a5.md), and the
[0.1.0a3 notes](docs/release-notes/0.1.0a3.md) when coming from 0.1.0a2 or
earlier. CI tests an existing profile against the candidate code with the
[in-place upgrade check](tests/fixtures/upgrade_in_place/README.md).
Loupe warns when the daemon is running different code: older code from before
an update, or code from another installation that shares the same profile.
`loupe daemon status` reports `matches_this_cli`. Subsequent in-app logins are
loaded on each new task without restarting the daemon.
Earlier events that stored only character counts cannot recover old text.

Existing `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` environment settings are also
recognized. Explicit provider/model flags remain available for scripts.
Naming your saved provider with `--provider` keeps its saved model and effort.
`--effort LEVEL` (or `default`) sets the effort for a new conversation
without changing your saved choice; use `/effort` to save one.
API keys use separate provider billing; a ChatGPT subscription connects through
the Codex option. `loupe --help` lists all commands.

Chat uses the whole repository as its default scope and displays it in the
header. Narrow it with `--scope src/ --scope tests/` or `/scope` during chat.
New chats start in **normal** mode: edits stay private until you review and
apply them. Choose a mode with `loupe --mode plan`, `loupe chat --mode auto`,
or `/mode plan`, `/mode normal`, and `/mode auto` inside the conversation.

| Mode | What the model can do |
| --- | --- |
| `plan` | Read and search the checkout, ask necessary questions, and propose a plan. Write tools and check commands are disabled. |
| `normal` | Prepare private edits and run configured checks. Inspect `/diff`, then use `/apply` to publish. |
| `auto` | Prepare edits, run required checks, and publish completed work automatically. Essential clarification questions remain available. |

Use `/mode` to see the current mode and choices. Switch between tasks; the
current task keeps its launch mode through disconnects and daemon restarts.
In the interactive editor, **Shift+Tab** cycles plan → normal → auto while
preserving your draft and cursor. Model, effort, and mode stay below the input,
separated by a violet divider. The editor follows the conversation without
padding to the bottom of the terminal; switching modes updates the status in
place without adding transcript lines.
The same status remains visible during task output and clarification questions.
Shift+Tab is disabled while answering a task's
question, and mode changes are refused while a task is running. Use `/mode`
when using plain input or a terminal that does not send Shift+Tab.
Plans remain in the conversation when you switch to normal or auto and ask the
model to implement them. Switching to auto does not apply older held proposals.
Existing sessions retain their prior behavior when upgraded or resumed.
`--publish review` and `--publish auto` remain aliases for normal and auto;
conflicting mode/publication flags are refused.

| In the conversation | What it does |
| --- | --- |
| Enter / Alt+Enter | Send the prompt / insert a new line |
| Shift+Tab | Cycle plan → normal → auto without submitting or clearing the draft |
| Up, Down / Ctrl+R | Navigate / search input history |
| `/` then type | Search command names and descriptions |
| Up, Down / Tab / Enter / Esc in the command menu | Browse without changing your query / fill in a command / run the selected command / dismiss the menu |
| Page Up, Page Down in the command menu | Browse six commands at a time |
| `/login [PROVIDER]` | Connect an account now or skip until later |
| `/provider`, `/accounts`, `/logout [PROVIDER]` | Choose an AI, inspect accounts, or remove a saved login |
| `/model`, `/models` | Search account models and select supported effort |
| `/model MODEL_ID`, `/model --refresh` | Set a model directly / refresh the account model list |
| `/effort [LEVEL]` | Choose thinking effort; `default` restores the provider default |
| `/mode [plan\|normal\|auto]` | Show or change the mode for future tasks |
| `/diff`, `/apply` | Inspect and publish the last task's prepared changes |
| `/cd PATH` | Choose a project folder |
| `/help`, `/status` | Show commands or workspace details |
| `/scope PATH...` | View or change editable paths; quote paths containing spaces |
| `/changes` | Show and acknowledge other sessions' published changes |
| `/tasks`, `/attach [TASK_ID]` | List this session's tasks / replay and follow a task |
| `/history`, `/clear` | Show prompts entered during this visit / clear the display |
| `/detach` | Keep the conversation available to resume; print the resume command |
| `/exit`, Ctrl+D | Close an idle session; preserve it if its task is still active |
| Ctrl+C during a task | Detach the viewer while the task keeps running |
| Ctrl+C twice within 2 seconds | Exit the CLI; preserve the session if a task is active |

The input editor supports multiline paste. Prompt history is in memory for the
current visit. Enter runs the selected command from the search menu immediately.
To add arguments first, press Tab to fill in the command, type the arguments,
then press Enter. `/clear` clears the display without resetting model context.
When essential information is missing, the model can pause and ask a question
in the same editor. Enter a free-text answer or the number of a suggested
choice; the task continues with your answer. Models are instructed to inspect
available context first and make routine implementation decisions themselves.
While a task runs, type `/stop` and press Enter to stop it, or press Ctrl+C to
detach. Other commands and messages wait until the task finishes; Loupe says so
rather than silently ignoring them.
At a question, `/stop` cancels the task and retains pending edits. Ctrl+C leaves
the question pending; `/attach TASK_ID` returns to it. Replaying an answered
question does not ask it again. Questions wait up to ten minutes; after that,
the model is instructed to explain any missing information instead of guessing.
To resume a detached conversation, use the command printed by `/detach`,
including its profile, repository and scope.

`loupe run "your task" --scope src/ --follow` follows a background task.
Add `--interactive` instead of `--follow` to let a one-shot run ask questions
and collect answers in the terminal. It implies following the task and cannot
be combined with `--json` or `--claim-only`. Background runs cannot ask questions.
To use modes for a one-shot task against the shared checkout, specify `--mode`:

```sh
loupe run "Plan the API change" --scope src/ --mode plan --interactive
loupe run "Implement the API change" --scope src/ --mode normal --follow
loupe run "Fix the typo" --scope docs/ --mode auto --follow
```

An explicit `run --mode` creates a durable shared conversation and prints its
resume command. Normal-mode proposals can be published with
`loupe task apply TASK_ID`. On a legacy checkout, `run` without `--mode` keeps
its isolated-worktree behavior and publishes a task result ref. Ordinary upgrades
keep this legacy regime. After explicit workspace cutover, sessionless coding
uses a durable one-shot shared session and publishes checked source batches to
the checkout; it creates no legacy claim and closes after its worker settles.
Mode runs cannot be combined with `--claim-only` or `--fixture-write`. See the
[workspace cutover guide](docs/workspace-cutover.md) for the irreversible
conversion preview, exact checkpoints, recovery and retained legacy history.

`loupe task watch TASK_ID` replays its conversation and follows live work.
`loupe --json task watch TASK_ID` produces the full newline-delimited event
trace, including tool calls and results, for explicit inspection.
`--plain`, piped output, and `TERM=dumb` provide a plain-text display; `NO_COLOR`
disables colors. JSON remains available for noninteractive commands.

The normal display hides reasoning text, routine tool arguments and results,
check logs, and token counters. One activity line describes the current action
without quoting the model's reasoning. Assistant answers and questions remain
complete; code blocks are syntax-colored, and failures show a short diagnostic.
Use `/diff` for changes, `/checks` for check logs, or the JSON event trace for
details. Hidden/internal reasoning, encrypted reasoning blocks, and signatures
are never displayed. The full provider-exposed transcript, including tool
arguments and results, is saved in owner-local task events; other sessions of
the same OS user can inspect it. Peer models receive coordination metadata,
not these transcripts. Operational daemon logs do not receive transcript text.
Saved API keys live in owner-only profile files outside the project. They are
entered separately from the prompt editor and never enter input history,
task events, or daemon RPC. Logging out removes the saved login; environment
credentials, if present, remain configured until removed from the environment.

The `loupe` and `louped` commands are the public names. The `llm-coord`
and `llm-coordd` aliases, Python distribution name and existing storage/config
paths remain compatible, so older commands in the reference below still work.

See [the terminal architecture decision](docs/adr/0008-loupe-terminal.md).

## Verified coding workflow

Configure named test, lint, and build commands with `loupe checks configure
--file checks.toml`. The agent runs required checks against private snapshots
containing its pending edits. Failed or stale verification retains the proposal
for review. `chat --publish review` also retains successful proposals until applied.

Use `/diff`, `/checks`, `/apply TASK_ID`, `/undo TASK_ID`, and `/stop` to inspect,
apply, revert, or stop individual tasks. Shared file tools now support directory
creation, deletion of regular text files, and renames. Ctrl+C still detaches.

See [the verified workflow guide](docs/verified-workflow.md) for configuration,
CLI equivalents, dependency setup, check gating, and recovery behavior.

### Commands in a sandbox

The agent can run commands, such as tests or a reproduction script, with the
`run_command` tool. Each command runs in a disposable copy of the checkout that
includes the task's pending edits, inside an operating-system sandbox (Seatbelt
on macOS, bubblewrap on Linux): no network, writes only to the copy, and the
real checkout, Loupe's own state, and common credential stores unreadable.
Dependency folders such as `.venv` and `node_modules` are available read-only.
By default Loupe asks before each command in an interactive session; you can
allow it once or for the rest of the task. Set `commands = "allow"` under
`[agent]` in the configuration file to skip the question, or `"off"` to disable
commands. Without a working sandbox the tool is not offered. See
[SECURITY.md](SECURITY.md) for the full boundary and its limits.

Commands and checks use a minimal environment by default. Opt into the opening
terminal's project variables with `agent.command_environment = "session"`.
Loupe filters provider credentials, retains private sandbox directories, and
screens secret-named values before recording output. See
[command environments](docs/command-environments.md) for names-only inspection,
reconnect behavior, and isolated path rewrites.

### Task plans

For work with several steps, the agent keeps a short checklist with the
`update_plan` tool. Each update is printed in the conversation, and the step in
progress stays above the status footer while the task runs. The plan is saved
with the task's checkpoint, so it survives a daemon restart and a context
summary. Plan mode, whose answer is itself a plan, does not use it.

### Exploration helpers

For broad questions, such as how a feature is wired through the codebase, the
agent can hand a read-only question to a helper with the `explore` tool. The
helper runs in its own model context with read-only tools, sees the task's
pending edits, and returns a short report, so the main conversation stays
focused. Several explorations in one turn run in parallel, and the
conversation shows each one as it finishes. When the task offers them, helpers
can run commands in its disposable sandbox and fetch public pages under its
domain policy. Command and domain approvals ask you through the parent task,
and task-wide approvals and fetched pages are shared. Helpers cannot edit or
ask general questions; plan-mode helpers cannot run commands. Their tool calls
and tokens count toward the task. Set
`explore = false` under `[agent]` in the configuration file to turn them off.

Helpers use low reasoning effort, which keeps explorations fast and cheaper,
and never use more effort than the task itself. Set `explore_effort` under
`[agent]` to another level, such as `"medium"`, or to `"task"` to give helpers
the task's own effort. Models without effort levels ignore the setting.

### MCP servers

Loupe can offer the agent tools from Model Context Protocol servers you
configure. Each task starts its own stdio servers or connects to configured
Streamable HTTP endpoints:

```toml
[mcp.servers.docs]
command = ["npx", "-y", "@example/docs-mcp"]
env = { DOCS_TOKEN = "..." }  # passed to this server only
approval = "ask"              # or "allow"
timeout = 120                 # seconds per call
# cwd = "/absolute/path"      # defaults to your home directory
# read_only = true            # offer this server in plan mode too
```

For HTTP, use `url` instead of `command`; remote endpoints must use `https`
(plain `http` is accepted only on localhost). Header values come from environment
variables in Loupe's process; the configuration contains only their names:

```toml
[mcp.servers.reference]
url = "https://mcp.example.com/mcp"
headers = { Authorization = "REFERENCE_MCP_AUTH" }
read_only = true
```

Servers run outside Loupe's scope enforcement with your privileges, so by
default Loupe asks before the first call to each server in a task: allow once,
allow that server for the rest of the task, or deny. A server that needs
approval is not offered when no one can answer. Plan mode starts and offers
only servers you mark `read_only = true`; this is your assertion about their
behavior, since Loupe cannot enforce it on external servers. A stdio server
gets a minimal environment plus the variables you configure, never Loupe's own
credentials, and does not run in your checkout unless you set `cwd`.

When a server advertises resources or prompts, the agent also gets
`mcp__NAME__resources_list`, `resources_read`, `prompts_list`, and `prompts_get`
(all with the same `mcp__NAME__` prefix). List calls accept a `cursor` returned
as `nextCursor`; reads take a `uri`, and prompt retrieval takes a `name` and
optional string `arguments`. Results reach the model labelled as external
data, screened for secrets, and limited in size; prompts remain tool output
and binary content is omitted. HTTP accepts JSON and SSE responses, sends no
ambient cookies or proxies, refuses redirects, and ends its session with the
task. Header values and server logs never enter events. The conversation
shows which servers started and why any could not.

### Hooks

Hooks run your own commands around the agent's tool calls. They run like the
agent's commands, in a sandboxed copy of the checkout with the task's pending
edits and no network, so a hook never changes your files directly:

```toml
[[hooks.pre_tool]]
match = ["write_file", "apply_patch"]  # tool names; patterns like "mcp__*" work
command = ["./scripts/guard.sh"]       # reads the call from $LOUPE_HOOK_INPUT
timeout = 30
name = "path guard"                    # optional; shown in the conversation

[[hooks.post_edit]]
match = ["*.py"]                       # edited paths
command = ["ruff", "format", "{paths}"]
```

A `pre_tool` hook gets the tool name and arguments as JSON in the file named
by `LOUPE_HOOK_INPUT`. Exiting with status 2 blocks the call, and its output
becomes the reason the agent sees; other failures are reported but do not
block. A `post_edit` hook runs after an edit to a matching file, with
`{paths}` replaced by the edited paths. Changes it makes to those files are
staged like the agent's own edits, so you review them before they apply, and
the agent is told to read the file again. The conversation shows when a hook
blocks a call, updates a file, or fails. For checks that must pass before a
task finishes, use the project's configured checks.

### Web pages

The agent can read public web pages, such as a library's documentation, with
the `web_fetch` tool. By default Loupe asks before the first page from each
domain in a task: allow once, allow that domain for the rest of the task, or
deny, and the question shows the full address. Domains you trust can be read
without asking:

```toml
[agent]
web_fetch = "ask"                                   # or "allow", or "off"
web_domains = ["docs.python.org", "*.readthedocs.io"]
```

Only http and https addresses on public hosts can be read, never your own
machine or private network, and redirects are checked the same way. Requests
carry no cookies or credentials. Pages arrive as text, limited in size and
screened for recognized secrets, and the agent treats them as information
rather than instructions. The conversation shows which domains were read.

Behind a proxy, Loupe uses `HTTPS_PROXY` / `HTTP_PROXY` and `NO_PROXY` from its
environment, or `web_proxy = "http://proxy.example:8080"` under `[agent]`. The
proxy must accept HTTP CONNECT without a password. Loupe checks each address
itself and asks the proxy to connect to that IP address, not the hostname, so
a proxy that allows sites by hostname will refuse, and many proxies allow
CONNECT only to port 443, refusing plain `http://` pages. A proxy setting that
includes a password stops `web_fetch` with an error rather than connecting
directly.

### Repository instructions and long conversations

Put build, test, and style guidance for the agent in an `AGENTS.md` file (the
cross-tool convention) or a Loupe-specific `LOUPE.md`. Loupe reads them from the
repository root and from each directory leading to the task's claimed scopes;
deeper files take precedence. Files are size-limited, must pass the same source
policy as model reads (ignored, symlinked, or secret-bearing files are skipped),
and cannot widen a task's tools or scopes.

When a conversation approaches the model's context window, or a provider
rejects a prompt as too long, Loupe asks the model to summarize the earlier
history and continues from that summary. The conversation shows a short notice
when this happens. Run `/compact` while no task is running to summarize the
conversation yourself. The status line shows how full the context window is,
and `/usage` reports the conversation's prompt, cached, output, and reasoning
tokens, including how many of them explore helpers used. Requests also use provider
prompt caching (Anthropic automatic caching and an OpenAI/Codex
`prompt_cache_key`) so repeated context is cheaper and faster.

## Coordination architecture

This repository is the early foundation for a provider-neutral terminal coding
agent with coordination built into its harness. Think of a small, extensible
coding-agent CLI in the spirit of Pi, except every instance working on the same
local repository discovers the others through a per-user daemon and exchanges
durable coordination state before publishing changes.

The product is a coding agent with Anthropic and OpenAI provider adapters.
The harness, tool loop, durable execution state, and coordination lifecycle are
independent of the selected provider.

> **Project status:** an early, developer-runnable safety foundation. The local
> coordinator, daemon, storage, Git broker, supervised agent harness, durable
> multi-prompt sessions, interactive task stream, execution path, and crash
> recovery work end to end. Shared chat sessions prepare private edits
> concurrently, including overlapping scopes, and publish bounded multi-file
> batches into the checkout. [Isolated conversations](docs/isolated-workspaces.md)
> use private worktrees with bounded runtime hydration and exchange source batches
> with shared sessions. [Optional local lexical search](docs/lexical-search.md)
> and the [deterministic code graph](docs/code-graph.md) are available through
> explicit CLI commands. The optional agent lexical-retrieval tool is implemented;
> its completed live comparison keeps indexing off and semantic search gated.
> Measured live collaboration results
> and their limits are in the
> [implementation status](docs/implementation-status.md).

The Python distribution remains `llm-coord` for compatibility; the user-facing
product and terminal command are Loupe and `loupe`.

## What the project is intended to provide

- Durable, fenced claims over repository path scopes in the legacy regime.
  Eligible shared-session tasks prepare concurrently; overlapping work involving
  an exclusive claim retains FIFO scheduling. Explicit workspace cutover uses
  claim-free executions bound to the physical checkout and regime generation.
- A per-user daemon that is the sole writer to coordination authority.
- Shared chat sessions with private candidate edits and exact-base publication;
  linked Git worktrees for legacy background tasks and the fixture driver.
- Independent scope and base validation before shared publication, and trusted
  Git change-set validation for linked-worktree results.
- Shared results applied to the checkout without changing HEAD, the index, or
  refs; Loupe never commits on its own during tasks or publication. Explicit
  `loupe change export` commands can write portable patches/bundles or create
  one exact-base commit (and optional new local branch) without touching HEAD,
  the index, the working tree, or any existing ref. Legacy background results
  remain retained on internal refs for explicit integration.
- Local lexical retrieval, exact-vector retrieval, and a bounded relational
  knowledge graph, all able to degrade safely when optional components are
  unavailable.
- A provider-neutral coding-agent harness with replaceable model adapters, so
  coordination correctness does not depend on a hosted model or SDK.
- Local recovery, audit events, handoff context, and bounded retention.

The coordinator is designed for cooperative processes owned by the same user.
It is not a hostile-code sandbox and does not turn a local agent process into a
security boundary.

## Architecture at a glance

The planned architecture has four deliberately separated responsibilities:

1. `llm-coord` is a thin CLI and never mutates Git or SQLite authority directly.
2. `llm-coordd` owns coordination state, scheduling, reconciliation, and trusted
   Git operations through a versioned local RPC protocol.
3. Each editing task has a durable execution with independently checked scopes.
   Legacy tasks hold fenced claims; converted workspace tasks bind to the exact
   physical checkout and regime generation. Shared tools prepare private
   candidates; legacy background tasks use managed linked Git worktrees.
4. Repository knowledge is stored separately from coordination authority so
   indexing work cannot delay claim renewal or corrupt scheduling state.

Local persistence has three independently migrated SQLite stores. Control is
required; knowledge and vectors are optional and are not created by default:

| Database | Purpose | Authority |
| --- | --- | --- |
| `control.sqlite3` | tasks, legacy claims/fences, workspace executions, cutover intents, sessions, workspaces, events, handoffs, and publication journals | authoritative |
| `knowledge.sqlite3` | sources, documents, chunks, FTS, user memory, and graph facts | mixed; user memory authoritative, repository projections rebuildable |
| `vectors.sqlite3` | embedding metadata and vector projection | disposable and rebuildable |

Repository-derived lexical discovery and deterministic graph facts are
implemented. The table also includes the planned memory and vector roles.

`loupe db backup` writes verified online copies of control and optional stores
that already exist into a fresh timestamped directory under the profile's
`backups` directory. Absent optional stores appear under `omitted`; backup does
not create them. Use `--out DIR` to choose the parent. The directory is
owner-only (`0700`), files are `0600`, and output lists each path and its
`integrity_check` result. Each database is a separate snapshot, including
committed WAL pages; a failed run can leave a private partial directory for
diagnosis. `db status` and `db check` also report absent optional stores without
creating them.

`loupe db prune --older-than 30d` previews what pruning would remove for tasks
settled more than 30 days ago: streamed model output, tool results, command and
check output, and the parts of saved execution checkpoints nothing reads again
(a provider conversation already saved to its session, and file contents a
published change wrote to the checkout). Add `--apply` to remove them and run
SQLite `VACUUM`. Task records, complete answers, summary events, check results,
usage totals, and recovery journals remain; an interrupted answer keeps its
conversation so `/retry-answer` can still rewrite it. Live tasks, held
proposals, unfinished finalization, uncertain checks, and unresolved
publication or cleanup are excluded. Pruning adds an audit event to each
affected task; an interrupted compaction can safely be repeated.

`loupe config show` lists the active daemon's effective settings with their
source (`default`, `config file`, or selected `profile`). Saved changes pending
restart appear separately. Secret-bearing values, including MCP environment
values, are redacted. `loupe config set agent.commands allow` validates a key
and text or TOML value before atomically saving it. For arrays, quote the TOML
expression: `loupe config set agent.web_domains '["docs.python.org"]'`.
Keys follow TOML dotted-key notation, including quoted parts for names containing
punctuation. Invalid values leave the original file untouched; `show` keeps the
active values visible even if the saved file is invalid. Successful edits rewrite TOML
formatting and comments; run `loupe daemon restart` to activate saved settings.
A symlinked config file, as dotfile managers create, is read normally, but
`config set` will not replace it; edit the file it points to.
The configuration file is shared by profiles; the selected profile identifies
the daemon whose current values are shown.

The daemon protocol uses versioned, four-byte length-prefixed JSON messages over
an owner-only Unix domain socket. The first supported platforms are macOS and
Linux. Windows transport and worktree behavior are deferred.

## Optional local lexical search

Enable repository discovery in the shared configuration, then restart the
selected profile's daemon and build an index for a registered checkout:

```sh
loupe config set knowledge.index lexical
loupe daemon restart
loupe repo add .
loupe index build --repo .
loupe search lexical SharedBatchPublisher --repo . --explain
loupe graph neighbors workspace/batches.py --repo . --edge tests
```

The default is `knowledge.index = "off"`. Search is local and uses no provider
or embedding service. Results cite exact source revisions, line ranges and
content identities; changed files are labeled stale. It is an explicit discovery
command, independent of the agent's existing file tools and publication checks.
Use `index status`, `index rebuild` and `index drop` to inspect, rebuild or
unsubscribe a checkout. See the [lexical search guide](docs/lexical-search.md)
for JSON output, source exclusions, immutable-version boundaries and recovery.
The [code graph guide](docs/code-graph.md) covers imports, tests, Python
definitions and accepted-batch links, including evidence and parser limits.

## Current technology decisions

- Python `>=3.12,<3.15`, managed and locked with `uv` once project packaging is
  bootstrapped.
- Standard-library `argparse` for the CLI and `asyncio` for local orchestration.
- Direct standard-library `sqlite3` access rather than an ORM.
- Pydantic 2 only where boundary DTO validation justifies the dependency; core
  domain logic should remain plain Python where practical.
- Optional local SQLite FTS5/BM25 lexical discovery, disabled by default.
- Planned `none` and exact-vector modes; `sqlite-vec` remains deferred until its
  packaging and corruption/recovery behavior pass the supported-platform test
  matrix.
- A small provider-neutral coding-agent harness with a stable provider/session
  protocol. It is intentionally extensible without adopting a general agent
  framework as a runtime dependency.

The rationale and consequences are recorded in the architecture decision
records, beginning with [ADR 0001](docs/adr/0001-runtime-and-packaging.md).

## Product defaults under development

The initial safety-oriented defaults are:

- plain-text parsing is always available as an ingestion fallback;
- legacy background task results remain on internal refs until explicitly
  integrated; shared chat and converted workspace results publish into the checkout;
- clones sharing a normalized remote identity coordinate by default, with an
  explicit local-only identity override;
- terminal task records are retained for 30 days and bounded handoff records
  for 90 days;
- indexing task memory is opt-in;
- shell execution uses a restrictive approval policy;
- model planning, vectors, plugins, and automatic integration remain outside
  the first safety-critical vertical slice. Optional lexical and graph discovery
  are implemented independently of coordination authority.

## Repository documentation

- [Detailed implementation plan](docs/llm-cli-implementation-plan.md)
- [Implemented and deferred boundaries](docs/implementation-status.md)
- [Explicit legacy-to-workspace cutover](docs/workspace-cutover.md)
- [Optional local lexical search](docs/lexical-search.md)
- [Runtime and packaging ADR](docs/adr/0001-runtime-and-packaging.md)
- [Daemon RPC ADR](docs/adr/0002-daemon-rpc.md)
- [Storage split ADR](docs/adr/0003-storage-split.md)
- [Linked worktrees ADR](docs/adr/0004-linked-worktrees.md)
- [Vector index ADR](docs/adr/0005-vector-index.md)
- [Product defaults ADR](docs/adr/0006-product-defaults.md)
- [Coding-agent product boundary ADR](docs/adr/0007-coding-agent-harness.md)
- [Contributing guide](CONTRIBUTING.md)
- [Security policy and threat model](SECURITY.md)

## Current runnable vertical slice

For development, use `uv run` after registering a Git repository. Shared chat
sessions publish into the working checkout. On an unchanged legacy checkout,
a background `run` without a session uses a detached linked worktree and
publishes only to `refs/llm-coord/tasks/<task-id>`. After explicit workspace
cutover, that command uses a one-shot shared session and publishes checked
batches into the checkout. Upgrading alone never changes the regime.

```shell
uv run llm-coord init
uv run llm-coord repo add /path/to/repository
uv run llm-coord run "document the retry flow" --repo /path/to/repository --scope docs/
uv run llm-coord task events TASK_ID
```

The coding-agent harness supports three optional providers:

| Provider | Install | Authentication | Default model |
| --- | --- | --- | --- |
| `anthropic` | `uv sync --extra anthropic` | `ANTHROPIC_API_KEY` or `ant auth login` | `claude-opus-5` |
| `openai` | `uv sync --extra openai` | `OPENAI_API_KEY` | `gpt-5.3-codex` |
| `codex` | `uv sync --extra openai` | ChatGPT subscription OAuth | `gpt-5.6-terra` |

To use your ChatGPT subscription with this CLI's own harness and coordination:

```shell
uv sync --extra openai
uv run --extra openai llm-coord auth login codex
uv run --extra openai llm-coord auth status codex
uv run --extra openai llm-coord repo add /path/to/repository
uv run --extra openai llm-coord chat --repo /path/to/repository --scope docs/ --provider codex
```

Login opens a browser. For a device-code login, add `--device` and follow the
printed instructions (device login must be enabled in your ChatGPT settings).
Use the same `--profile` for login, repository registration, and chat. Restart a
daemon running an older version once after installing this provider; subsequent
logins, logout, and token refresh are picked up on the next model request without
a restart.

For a quick test with an existing file-backed Codex login, use
`llm-coord auth login codex --from-codex`. This explicitly copies only the
current access token from `$CODEX_HOME/auth.json` (default `~/.codex/auth.json`).
It never copies or rotates Codex's refresh token or changes Codex's login.
This temporary login expires; use the normal browser/device login for a
refreshable session. Keychain-only Codex logins require normal login here.

`llm-coord auth logout codex` removes this profile's local credentials; it
does not revoke other apps' logins or cancel an already running model request.
Credentials live in an owner-only file under the profile's state `auth/`
directory, outside the repository, task database, conversation history, and
checkpoints. Refresh token rotation is serialized across workers/processes.

The `codex` provider sends model requests directly to the ChatGPT Codex
subscription endpoint. Our harness still owns tools, scopes, private edits,
publication, and recovery; it does not launch the Codex CLI or its agent loop.
It consumes your subscription allowance and never falls back to API-key billing.
Available models and limits depend on your plan. Set `--model` explicitly when
needed; the older `gpt-5.3-codex` API default is not a subscription default.
The OAuth/transport integration follows the public Codex/OpenCode protocol;
this endpoint can evolve separately from the public Platform API.

To keep both SDKs installed, include both extras when syncing or running with `uv`.
For example, with `OPENAI_API_KEY` set in your shell:

```shell
uv sync --extra anthropic --extra openai
uv run --extra anthropic --extra openai llm-coord --profile openai-test repo add /path/to/repository
uv run --extra anthropic --extra openai llm-coord --profile openai-test chat \
  --repo /path/to/repository --scope docs/ --provider openai
```

Use a fresh profile or stop the existing daemon before starting from the shell
where you set the key: a running daemon keeps its original environment and
loaded code. The `openai` provider uses a Platform API key with API billing;
it does not read cached Codex/ChatGPT login credentials. See
[OpenAI authentication](https://developers.openai.com/codex/auth/).

Select an adapter/model per task or new session with `--provider` and `--model`,
or set `[agent] provider` and `model` in the profile configuration. An explicit
provider override uses that provider's default model unless `--model` is also
given. Existing sessions retain their provider and model; start a new session
to switch. Anthropic remains the default provider for unconfigured profiles.

The OpenAI adapter uses the Responses API with `store=false`, preserves native
tool calls and encrypted reasoning in local checkpoints, and rejects incomplete
responses before executing their tools. Both providers retain terminal tool
results so follow-up prompts and restarts have complete conversation history.
The same scope enforcement and publication checks apply to both.

Without a usable adapter or credential, the run fails with
`PROVIDER_UNAVAILABLE` before model-directed edits. Two diagnostic paths share
the lifecycle: `--fixture-write PATH=CONTENT` runs the deterministic fixture
driver, and `--claim-only` acquires or queues a claim without starting the harness.
These two diagnostic mutations require a checkout that remains in the legacy
regime; converted checkouts retain their old records for inspection and export.

On the legacy background path, the agent may read eligible source anywhere in its
worktree but may only write inside the claimed scopes. Both reads and file
mutations honor the [source exclusions](SECURITY.md#secrets-and-privacy).
A write outside the claimed scopes returns a
correctable tool error and never reaches the filesystem. Because a driver that
writes around the tool surface is still possible, publication independently
revalidates the real Git object graph, so
the tool boundary is a guardrail and trusted validation is the guarantee.

A legacy task attempt is finished once its claim reaches a terminal state. Requesting
another claim for it is refused rather than silently returning the dead one;
`llm-coord task retry TASK_ID` opens a new attempt, and re-running then
compare-and-swaps the task ref forward from its previous result. Conversation
tasks cannot be retried this way: ask for the change again in the conversation.

`run` returns once the daemon has durably scheduled the work; it does not hold
the request open while the worker runs. Any local session can poll `task events`
with its last sequence using `--after SEQUENCE` to see durable claim,
worktree, validation, publication, and failure transitions.

A legacy background run never changes the target branch. Its confirmed result keeps
the claim reserved until an explicit discard or future verified integration.

If the daemon is killed during a linked-worktree execution, the next boot
resolves what it left behind before serving anything, deciding each abandoned
attempt against the repository rather than against elapsed time. A reference
that still names exactly what the publication meant to replace proves the
swap never happened, so the reservation is released and its waiters wake;
a reference already
holding the result means the swap did happen, so the publication is confirmed.
Anything else is unknown, and an unknown outcome stays blocking: the claim
holds no lease, so no amount of elapsed time retires it, its managed worktree
is kept as evidence, and `llm-coord task recover` re-decides it once an
operator has established what the repository actually contains.

Agent runs are bounded: a two-hour wall clock, a 500 tool-call cap, and 64 KiB
per tool result. In the legacy regime, the work lease is renewed on a timer
for as long as the driver runs, and a lost lease prevents publication. Workspace
executions instead revalidate their physical binding and regime generation. A model request that fails in transit (a dropped
connection, a timeout, or a provider-side error) is sent again up to three
times, and the conversation says so each time. Time the computer spends asleep does not count
against a lease, so a laptop that sleeps mid-task resumes the task on waking.

`llm-coord chat --scope docs/` opens a durable session. The model conversation
spans prompts, but each mutation is its own durable task. Legacy claims are
fenced per attempt; workspace executions validate their physical binding and
regime generation. A session task settles its execution when its result is
published, so the next prompt can proceed. Releasing is not discarding -- the
published result stands and the task is recorded as completed. Each session
still accepts one live task at a time, while different shared sessions can
prepare edits to the same files concurrently.

In the legacy regime, new shared-session attempts use optimistic scheduling
when their registered driver supports recoverable shared edits and enforces scopes. Each claim binds
to its exact shared workspace. Pre-migration attempts, sessionless runs, fixture
tasks, and claim-only requests keep exclusive scheduling. An overlapping
exclusive claim, including an older queued claim, remains a FIFO barrier. The
daemon starts queued work when that barrier clears; migration never changes
the scheduling mode of an existing attempt. Converted workspace executions use
advisory intents and independently validated publication without legacy claims;
retained legacy queued claims never activate after cutover.

With the built-in `coding_agent` harness, a shared session reads current source
from the actual checkout and overlays its own unpublished edits. Full-file
replacement requires a prior read; `apply_patch` obtains a validated read when
needed. Tool writes remain private in the execution checkpoint until the task
finishes. The daemon then independently checks execution authority and every
edited file's observed base before publishing the batch, including the claim in
the legacy regime or physical binding/generation in the workspace regime. A subsequent prompt keeps
the saved conversation and reads the updated shared checkout.

Before each model request, a shared task refreshes its checkout revision,
other sessions' active intentions, and committed file paths since the last
update the model received. Overlaps are marked against the task's scopes.
These facts also arrive with tool results during a running task, so the model
can learn about another session's publication before deciding its next action.
The terminal shows `refreshed checkout context` when new context is delivered.

The model's event cursor survives checkpoints, restarts, and subsequent prompts
independently of the terminal's `/changes` acknowledgments. Updates are advisory
snapshots; file reads and final publication still recheck current state. Context
contains metadata rather than source bodies or other sessions' prompts. A
pending update above 1,000 events or 16 KiB is refused explicitly instead of
silently dropping changes. Bounded scans at model boundaries detect external
changes to observed files and deliver path-only notices. Manual Git
reconciliation remains planned.

Try this with the configured provider, then inspect the task IDs printed by chat:

```shell
uv run llm-coord chat --repo /path/to/repository --scope docs/
uv run llm-coord workspace status /path/to/repository
uv run llm-coord task events TASK_ID
uv run llm-coord task watch TASK_ID --after SEQUENCE
```

A batch supports at most 50 paths, 256 KiB per regular file, and 4 MiB of
retained original and candidate bytes per task. Shared tools can replace binary
files using strict base64 and create, retarget, or delete contained relative
symlinks. Binary and symlink edits retain exact bases and never merge after a
base change. Link targets must remain within the task's scopes; absolute, escaping,
protected, ignored, and chained targets are refused. Missing parent directories
can be staged within scope. Ignored runtime files and nested repositories are
excluded from shared source tools. Named checks run in private snapshots with
explicitly configured dependency setup. `validate_changes` checks scope and
stale bases; it does not run program tests. See the
[verified workflow guide](docs/verified-workflow.md) for the typed file tools.

A successful batch advances the workspace by one revision and one checkout
event, without changing HEAD, the index, or refs. A preflight conflict retains
the entire candidate batch and publishes none of its files. No-op and read-only
tasks do not allocate a publication revision. Optimistic scheduling changes
when private work can begin; publication still runs through the daemon's short
barrier and rechecks every candidate base. A stale batch fails with its complete
proposal preserved for inspection; asking again in the conversation redoes it
against the current files. Revisions and event histories remain local to each
profile. [Cross-profile checkout ownership](docs/cross-profile-authority.md)
prevents cooperating profiles from publishing concurrently; clean handoffs
re-observe current source and report a history gap.

`llm-coord task watch TASK_ID --after SEQUENCE` follows any task from any
session. The stream is a replay of the durable event table rather than a live
subscription, so attaching late misses nothing and reconnecting resumes exactly
where it stopped. Detaching never touches the work.

The built-in coding-agent harness checkpoints its provider-native session plus
neutral loop state after each model response and tool result. The checkpoint is
bound to the selected adapter and model. If the daemon stops during a turn, its
next boot resumes the same execution: a shared session restores its private
candidate bytes and observed bases, while a background execution resumes its
locked managed worktree. An interrupted tool is never replayed blindly; the
resumed model receives an uncertainty result and inspects its tool-visible
state before deciding what to do.

Shared publication has a durable batch journal. After a crash, recovery can
finish a partially applied batch when each path still matches either its
recorded base or result. Any third state blocks the checkout for operator
attention rather than overwriting that file. After resolving the discrepancy,
`llm-coord task recover` retries recovery. Ordinary readers that do not honor
the daemon's barrier may observe a multi-file apply in progress.

On a legacy checkout, sessionless background and `--fixture-write` paths retain
their linked-worktree/internal-ref behavior, including starting tasks at the target
ref. Converted checkouts use shared one-shot sessions for sessionless coding and
refuse fixture/ref mutations; existing legacy history remains inspectable.

`llm-coord workspace status` reports the workspace a checkout coordinates
through -- its mode, epoch, and revision -- along with what shared mode cannot
promise: only cooperative sessions honoring the publication barrier see a
multi-file batch atomically, and an editor or test run reading paths directly
may observe an apply in progress. `loupe chat --workspace isolated` creates a
private linked worktree from the checkout's current source and receives shared
changes at safe points. Source proposals publish through the same checked batch
journal; normal mode retains them for `/apply`. Runtime files remain private.
`loupe workspace hydrate PATH --plan` previews runtime hydration without copying
files. See [isolated workspaces](docs/isolated-workspaces.md) for exact-file secret
consent, conflict resolution, recovery, and current runtime limits.

Scripts and other terminals can change an existing conversation's workspace:

```sh
loupe session switch SESSION_ID --to isolated --approve-secret .env
loupe session switch SESSION_ID --to shared --hold
```

Returning to shared mode requires an explicit `--publish`, `--hold`, `--export`,
`--retain`, or `--discard` choice. Global `--json` reports the switch classification
and resulting binding. Pending switches can be confirmed with their exact
bootstrap sequence or rolled back; see the
[workspace-switching guide](docs/isolated-workspaces.md#switch-from-scripts-or-another-terminal).

Loupe never commits on its own, but you can explicitly export a held proposal,
staged candidate, or published batch as a Git binary patch, a JSON bundle, or an
exact-base commit (and optional new local branch):

```sh
loupe change export TASK_ID --to /absolute/change.patch
loupe change export TASK_ID --format commit --branch review/my-change --message "Export reviewed change"
```

Commit exports never touch `HEAD`, the checkout index, the working tree, or any
existing ref; see [source exports](docs/isolated-workspaces.md#export-source-changes).

The initial broker commands make that boundary inspectable:

```console
llm-coord workspace read SESSION_ID docs/guide.md
llm-coord workspace stage SESSION_ID docs/guide.md --content-file /tmp/guide.md
llm-coord workspace publish SESSION_ID CANDIDATE_ID
```

`stage` performs a brokered read, retains the UTF-8 replacement in private
content-addressed storage, and returns its candidate ID. `publish` rechecks the
exact base identity, atomically replaces one regular file from Git-internal
staging, advances the workspace revision, and appends the checkout event. A
stale candidate is retained with durable divergence evidence instead of
overwriting a newer file.

The shared harness integration is exercised by scripted-provider end-to-end
tests using real Git repositories and filesystem changes, including follow-up
prompts, conflicts, and recovery. Those tests make no remote model calls and
do not establish a speed or quality advantage over one agent.

## License

No project license has been selected yet. Unless and until a license file is
added, the repository should not be assumed to grant redistribution rights.
