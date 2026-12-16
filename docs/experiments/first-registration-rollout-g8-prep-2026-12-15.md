# G8 Preparation: ADR 0011 Offline Rollout Evidence and 5-Pressure macOS Smoke Soak

This record documents the offline ADR 0011 rollout, compatibility, scale, and
5-pressure soak evidence prepared for package G8 ahead of shipping `0.1.0a6`
and running the final human-gated G8 checks. The product default remains
`workspace_claim_free_first_registration = False` in
[`src/llm_cli/config/models.py`](../../src/llm_cli/config/models.py).

## Offline ADR 0011 Evidence Passed

### 1. Upgrade, pre-`0.1.0a6` downgrade, `0.1.0a6` rollback-release, and re-upgrade matrix

Verified in [`tests/integration/test_first_registration_rollout_g8.py`](../../tests/integration/test_first_registration_rollout_g8.py)
(`test_upgrade_downgrade_rollback_and_reupgrade_matrix`) and the G7 suites
([`tests/unit/test_first_registration_g7.py`](../../tests/unit/test_first_registration_g7.py),
[`tests/integration/test_first_registration_commands_g7.py`](../../tests/integration/test_first_registration_commands_g7.py)):

- **Multi-checkout fixture:** exercises (a) a used `legacy` (`v1`) checkout with
  completed session history and a held `awaiting_review` proposal, (b) a
  converted `cutover` (`v2`) checkout, (c) a genuinely new `first_registration`
  (`v3`) checkout with both shared and isolated sessions, (d) a bound checkout
  with a missing physical marker failing closed with
  `CHECKOUT_FOREIGN_RECOVERY_REQUIRED`, and (e) a two-profile
  first-registration race agreeing on the same `first_registration_id` plus a
  persistence-boundary crash (`first_reg_dirty_marker_saved`) that blocks foreign
  takeover and replays cleanly to the same `v3` decision.
- **Pre-`0.1.0a6` (`v1/v2`-only reader) downgrade:** simulated against the `v3`
  checkout; managed writes (`acquire`, `session.open`, `task.run`) refuse
  cleanly with `CHECKOUT_FOREIGN_RECOVERY_REQUIRED` while leaving `marker.json`
  (`v3`), `first-registration.json`, `provenance/<key>.json`, the SQLite ledger,
  and the private isolated worktree intact and byte-identical. Re-upgrading
  immediately restores shared and isolated sessions across `v3`, `v2`, and the
  held `legacy` proposal.
- **`0.1.0a6` rollback-release (`workspace_claim_free_first_registration = False`):**
  a fresh `DaemonService` with default settings operates existing `v3`
  `first_registration` checkouts end-to-end across shared edits (`auto` and
  `normal` apply/undo), isolated sync/publication, sessionless one-shot
  `loupe run` (`oneshot_` session closed on settlement, zero legacy claims),
  `workspace status` / `workspace cutover status` reporting
  `regime = "workspace"` and `regime_origin = "first_registration"`, cross-profile
  clean handoff (`alpha` -> `beta` -> `alpha` with `history_gap` notice), daemon
  restart, and `workspace authority prune --apply` preserving the `v3`
  `regime_tombstone`. Brand-new physical checkouts opened under that rollback
  daemon start in `legacy` (`v1`, `claim_backed_v1`).

### 2. 50,000-path admission-limit session, offline drift, and handoff (`v3`)

Verified in [`tests/integration/test_first_registration_rollout_g8.py`](../../tests/integration/test_first_registration_rollout_g8.py)
(`test_50k_first_registration_session_and_offline_drift_handoff`, parametrized over
`shared` and `isolated`, alongside
[`tests/integration/test_large_checkout_handoff.py`](../../tests/integration/test_large_checkout_handoff.py)):

- Opens a fresh 50,000-file repository (`DEFAULT_ISOLATED_SOURCE_MAX_PATHS`)
  with `workspace_claim_free_first_registration = True`, confirms `v3`
  `first_registration` initialization and zero legacy claims.
- Runs initial tasks, performs a clean idle release (`observed_only`, clean `v3`
  marker), applies offline drift while unowned (edited file, deleted file, and
  added file), verifies drift observation (`workspace.external_changed` in
  `shared` mode; private worktree sync in `isolated` mode), restarts and
  resumes, hands off at 50,000 paths to a second profile (`beta`), and reacquires
  on `alpha` with all subsequent tasks succeeding.

### 3. 5-pressure macOS soak smoke and negative controls

`scripts/soak.py` now wires `--first-registration-checkout` and negative control
`--inject-first-registration-fallback`, and `--all-pressures` enables all five
pressures (`--cutover-checkout`, `--first-registration-checkout`, `--watchers`,
`--isolated-process`, `--ownership-loss`).

4-minute macOS FSEvents smoke run:

```sh
.venv/bin/python scripts/soak.py --duration 240 --all-pressures --seed 20261215 --output docs/experiments/soak-smoke-g8-prep-2026-12-15.json
```

Raw records:
- Summary and samples: [soak-smoke-g8-prep-2026-12-15.json](soak-smoke-g8-prep-2026-12-15.json)
- Per-cycle JSONL curve: [soak-smoke-g8-prep-2026-12-15.samples.jsonl](soak-smoke-g8-prep-2026-12-15.samples.jsonl)

Outcome (`status = "passed"`):
- **Duration and restarts:** 251.32 s active / 251.32 s wall on macOS (`darwin`,
  Python 3.12.13, AC Power), 15 completed cycles, 1 crash/restart, 0 clock gaps.
- **Lanes:** `shared`, `isolated` (with managed build process),
  `workspace-shared`, `first-reg-shared`, `first-reg-isolated`, plus 15
  sessionless one-shot tasks (`first_registration_oneshots = 15`) on
  `first_registration`.
- **Regimes and provenance:** 51 regime/origin/provenance/claim checks passed
  across `legacy` (`v1`), `workspace` (`v2`, `cutover`, gen 2), and
  `first_registration` (`v3`, `first_registration`, gen 1,
  `first_reg_7f6a0782a7b265043e58387725b637b2`, durable `provenance/<key>.json`
  and `checkout_registration_provenance` intact, 0 legacy claims).
- **Native watchers (macOS FSEvents):** 45 bursts, **270 / 270** outside edits
  reported (0 unhealthy skips, 0 unverified reads, max report latency 4.14 s; 0
  polling fallbacks and 0 watcher losses across all 3 checkouts).
- **Isolated build output:** 15 private build outputs verified, 115 published
  batches checked, 0 build leaks.
- **Cleanup and RPC latency:** 811 main daemon RPC calls (p50 13.64 ms, p95
  244.17 ms, p99 727.58 ms, max 868.36 ms), `disposable_root_removed = true`.

Resource bounds and high water (16 samples including final):

| Metric | Bound | macOS smoke high water |
| --- | ---: | ---: |
| SQLite database and sidecar bytes | 134,217,728 | 3,805,184 |
| Candidate bytes | 134,217,728 | 19,153 |
| Open descriptors | 256 | 74 |
| Threads | 48 | 10 |
| RSS bytes | 805,306,368 | 57,425,920 |
| RPC p99 | 5,000 ms | 729.31 ms |

End-to-end negative controls and short-interval ownership-loss/handoff coverage
in [`tests/unit/test_soak.py`](../../tests/unit/test_soak.py) (40 passed):
- `--inject-lost-write` -> `published change lost or corrupted`
- `--cutover-checkout --inject-regime-change` -> `regime or origin changed unexpectedly`
- `--first-registration-checkout --inject-first-registration-fallback` -> `regime or origin changed unexpectedly for first_registration`
- `--watchers --inject-missed-watch-event` -> `outside edit not reported ... while watchers were healthy`
- `--isolated-process --inject-build-leak` -> `build output reached a publication`
- `--ownership-loss --inject-ownership-hold` -> `ownership was not handed back by soak-peer`
- `--all-pressures --max-cycles 2 --idle-every 1 --takeover-every 2 --idle-release-seconds 5` -> exercises idle release, `soak-peer` takeover/publication/handback, and `checkout.authority_handoff` `history_gap` notices across all 3 checkouts including `first_registration`.

## Remaining 24-Hour Plugged-In Mac Soak Command

Run plugged in on AC power with the product's real 30-second idle release:

```sh
caffeinate -i .venv/bin/python scripts/soak.py --duration 86400 --all-pressures --require-ac-power --seed 20261215 --output docs/experiments/soak-24h-g8.json
```

## Remaining Human-Gated Steps to Finish G8

1. **Ship `0.1.0a6` first** with `workspace_claim_free_first_registration = False`
   so the rollback-capable release is published.
2. **Complete the 24-hour plugged-in Mac soak** using the command above and
   record its summary and `.samples.jsonl` curve.
3. **Run 1 live signed-in coding task** with a supported live driver on a fresh
   `first_registration` checkout, resume from a second session, and inspect the
   resulting proposal.
4. **Approve flipping `workspace_claim_free_first_registration` to `True`** in
   [`src/llm_cli/config/models.py`](../../src/llm_cli/config/models.py), along
   with the CLI help, README, release notes, and claim-command deprecation
   timeline updates.
