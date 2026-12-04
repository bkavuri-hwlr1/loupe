# Loupe

Loupe is a coding agent for your terminal. Install on macOS 15 or newer
(Apple Silicon or Intel) with [Homebrew](https://brew.sh):

```sh
brew install bkavuri-hwlr1/tap/loupe
loupe
```

Type `/login` to connect a ChatGPT subscription, an OpenAI API key, or an
Anthropic API key. Both provider SDKs are included. Use `/model` to choose a
model, `/help` for commands, or `loupe demo` to preview the interface without
an account. Run Loupe in your Git project or use `/cd PATH` inside the app.

## Update

Finish active tasks, then type `/detach` in each conversation you want to resume.
Save the command it prints. `/exit` and Ctrl+D close the conversation permanently.

Optionally back up each profile's databases with `loupe db backup` or
`loupe --profile NAME db backup`. Stop the default daemon with `loupe daemon stop`
and every named profile's daemon with `loupe --profile NAME daemon stop`.
A daemon-unavailable message from the stop command means it is already stopped.

```sh
HOMEBREW_NO_INSTALL_CLEANUP=1 brew update
HOMEBREW_NO_INSTALL_CLEANUP=1 brew upgrade loupe
```

This keeps the old interpreter available if you missed a running daemon. Run
your saved resume command after upgrading. To find an open session's ID, use
`loupe --profile NAME session list --repo PATH`. Profiles, logins, and saved
sessions are preserved; do not reopen an upgraded profile with an older binary.

## Remove

After finishing active tasks, exit Loupe and stop each profile's daemon:

```sh
loupe daemon stop
brew uninstall loupe
```

Uninstalling keeps your local profiles, credentials, and sessions.

## Move from the MagnifioSearchEngine tap

Loupe used to be published from `magnifiosearchengine/tap`, which is no longer
maintained. Finish active tasks, exit open Loupe terminals, and stop each
profile's daemon before switching taps:

```sh
loupe daemon stop
brew uninstall loupe
brew untap magnifiosearchengine/tap
brew install bkavuri-hwlr1/tap/loupe
hash -r
loupe --version
```

Profiles, logins, and saved sessions are preserved.

## Move from the Magnifio Homebrew formula

Finish active tasks and exit open Magnifio terminals. Stop the daemon for each
profile before removing the old formula:

```sh
magnifio daemon stop
brew uninstall magnifio
brew install bkavuri-hwlr1/tap/loupe
hash -r
loupe --version
```

For another profile, run `magnifio --profile NAME daemon stop` before uninstalling.
Uninstalling the old formula preserves your profiles, logins, and saved sessions.
Remove it before installing Loupe because both formulas link the `llm-coord`
compatibility commands. Use `loupe` for new terminals and update shell aliases
that invoke `magnifio`.

## Move from a source or uv installation

Finish active tasks and exit open terminals. Stop each profile's daemon with
`llm-coord --profile NAME daemon stop`. For a checkout-only installation, run
`uv run llm-coord --profile NAME daemon stop` from that checkout instead. Then run:

```sh
uv tool uninstall llm-coord
brew install bkavuri-hwlr1/tap/loupe
hash -r
command -v loupe
loupe --version
```

The command should resolve inside your Homebrew prefix. A checkout-only
`uv run loupe` installation does not require `uv tool uninstall`. Remove any
custom shell aliases that still run the checkout. Existing state is reused.

## Troubleshooting

Run `loupe doctor` to check Python, Git, SQLite, and local state. Report
installation problems at
https://github.com/bkavuri-hwlr1/loupe/issues.

The public distribution includes readable Python application code; its source
is at https://github.com/bkavuri-hwlr1/loupe. No project
license has been selected; availability of a download does not itself grant
redistribution rights. Bundled dependencies retain their own license notices.
