# Router runbook (TASK-2026-00297)

Start, stop, backup, recovery, key rotation and rollback to native
OpenCode. Every command below names the code it drives; paths are
SPEC §6.1 (`~/.config/free-router`, `~/.local/state/free-router`).
Run the CLI from the repo root as `./.venv/bin/python
openceo-core/model_routing/cli.py …`.

## Start

1. `free-router validate-config` (`config.validate_config`): policy,
   providers and secrets must all read `ok`. A missing secrets file
   or permissions wider than 0600 fail closed (`secrets.py`).
2. `free-router update --providers`, then `free-router update
   --benchmarks` (`refresh.run_update`): publish `catalog.json` and
   `rankings.json` plus immutable `history/` snapshots. A failed
   refresh keeps the previous snapshots byte-identical (T12) and
   appends a `refresh_failed` alert to
   `~/.local/state/free-router/alerts.jsonl`.
3. `free-router status` and `free-router models --profile free-review
   --top 5`: the snapshot ids must match the files just published.
4. Schedule the refresh only via the installer
   (`schedule.main`, dry-run by default):
   `./.venv/bin/python openceo-core/model_routing/schedule.py
   --dry-run` shows the single marked crontab block (Cron B every
   6 h, Cron A daily, both logging to `updater.log`); `--install`
   writes it idempotently. Activating it on the host is
   TASK-2026-00299.

## Stop

There is no router daemon to stop: the CLI and the crons are the
only scheduled surface.

1. `./.venv/bin/python openceo-core/model_routing/schedule.py
   --uninstall` removes the refresh block (`schedule.remove_block`);
   already-absent blocks report `nothing to remove`.
2. In-flight rounds keep their frozen snapshots and expire by TTL;
   nothing needs killing. To free one held slot explicitly:
   `free-router release --run-id … --round … --slot …`.

## Backup

Copy, never move, while the refresh lock is idle
(`update.lock` in the state dir; `run_update` takes it
non-blocking, so a backup never stalls a refresh):

- `~/.config/free-router/`: `policy.yaml`, `providers.yaml`,
  `catalog.json`, `rankings.json`, `history/`, `gateway.frozen`
  when present.
- `~/.local/state/free-router/`: `availability.sqlite`
  (reservations, cooldowns, error registry, audit, findings
  outbox), `alerts.jsonl`, `research_checkpoints/`,
  `updater.log`.
- `openceo-core/.env.free-router.local`: back up separately with
  0600 permissions; never store it next to logs or commit it.

## Recovery

1. Restore the files above, then `free-router validate-config`.
2. Crash recovery is lazy: expired holds read as absent on access
   (`AvailabilityStore.recover` drops them and reports the live
   ones; no CLI exposes it — the store heals on next use).
3. If a refresh died mid-publish, the previous `catalog.json` and
   its `history/` snapshot are intact (atomic temp+fsync+rename in
   `publish.atomic_write_json`); re-run the failed `update`.
4. Review the error registry after any incident: `free-router
   errors --since 24h --summary` (add `--state-dir` when the
   store lives outside the default), then `free-router cost-audit
   --since 24h` (exit 1 on billing evidence or broken receipts).
   Queued improvement findings are listed with `free-router errors
   --sync-findings` (report only; the inbox write happens where a
   store exists, `error_findings.drain_pending`).

## Interactive launcher (opencode-free-research)

Start an interactive TUI on the profile's best target instead of a
hand-opened session (`tui.prepare_tui_session`, TASK-2026-00308):

1. Publish first (`update --providers`, then `update --benchmarks`),
   and export the `FREE_ROUTER_*` variables the group B reserve
   needs: the TUI child inherits the launcher environment, so an
   unexported variable keeps its providers out of the order
   (`cli._tui_env_credentials`, names gate eligibility, values are
   never printed).
2. `free-router tui-launch --project-dir <dir>` creates the session,
   switches it to the best `free-research` target and replaces
   itself with `opencode --session <id> <dir>`. With `--print-only`
   (or `--json`) it prints the attach command instead of attaching.
3. After quitting the TUI, or between turns,
   `free-router tui-check --session <id> --project-dir <dir>`
   observes the session through the standalone API and routes the
   next turn to the next eligible target when it sees an explicit
   failure marker (`tui.observe_tui_session`,
   `tui.apply_next_turn_fallback`); `--after <message-id>` resumes
   from the reported watermark. A manual switch newer than the
   failure is kept, never overridden.

Limitation (addendum §5.3, §11.9): managed launcher sessions
only — a hand-opened TUI is not covered, and the fallback applies
to the next turn, never mid-turn. Audit events `tui_session_prepared`
and `tui_next_turn_fallback` keep ids, models and outcomes only.

## Key rotation

1. Edit `openceo-core/.env.free-router.local` in place, keep 0600,
   keep the `FREE_ROUTER_*` names (`secrets.load_router_secrets`
   refuses wider permissions and ignores unprefixed names, so the
   voice `GROQ_API_KEY` in `openceo-core/.env` is never picked up).
2. `free-router validate-config` must read `ok` for secrets.
3. Secrets load per invocation; restart the host service to be
   certain long-lived workers pick the new file up:
   `scripts/openceo-core-host.sh restart` (then `status`).
4. Never print, log or commit values; recorded fixtures are
   sanitized and a test scans them (`live.scan_for_secrets`).

## Rollback to native OpenCode

Ordered from least to most disruptive; every step is reversible.
This is addendum §11.11: back to a native free model in OpenCode,
with projects, prompts and verified sessions preserved (A11 replays
it offline).

1. Reviews: set `review.free_router.enabled: False`
   (`config_loader.py`): rounds run on the non-free waves only
   (no free slots; the manual list was retired in 00428).
2. Research: set `RESEARCH_FREE_ROUTER_ENABLED=false`
   (`settings.py`): synthesis falls back to the static model
   (`research_wiring.research_router_settings`); verified
   checkpoints under `research_checkpoints/` stay on disk for
   inspection.
3. OpenCode configs generated for the gateway roll back with
   `external.strip_gateway_provider` (what T20 applies after
   freezing); native OpenCode Free needs no credential, and a paid
   route fails instead of billing (addendum v1.2 §1). Group B
   provider entries merged into a project `opencode.json` are just
   config: delete the entries or restore the file from backup.
4. Security alert: `external.apply_security_rollback` freezes new
   gateway generations (`gateway.frozen`, `GatewayFrozenError`
   until `unfreeze_gateway`) and emits a `gateway_security` alert.
5. Scheduled refresh: `--uninstall` (above). The gateway itself
   stays in HOLD and is externals-only (SPEC §14.1,
   TASK-2026-00298): nothing installs or runs LiteLLM from this
   module, and no native `opencode` deployment ever enters
   `gateway.generated.yaml`.

## Freshness: free-router cron (TASK-2026-01038)

One pass, top to bottom, with command plus expected output. All
commands run from the repo root; no step needs `claudej`.

1. The block is installed once. `crontab -l` shows a single marked
   block (`schedule.render_crontab_block`):
   `# BEGIN free-router refresh (model_routing)`,
   `15 2 * * * <python> <cli> update --benchmarks >> <state>/updater.log 2>&1`
   (Cron A, daily),
   `20 */6 * * * <python> <cli> update --providers >> <state>/updater.log 2>&1`
   (Cron B, every 6 h),
   `# END free-router refresh`.
   Both lines share the one `updater.log`; times are host-local, so
   confirm the zone with `timedatectl` at activation. Reinstalling
   replaces the block instead of duplicating it (`schedule.install_block`).
2. Dry-run changes nothing:
   `./.venv/bin/python openceo-core/model_routing/schedule.py --dry-run`
   prints the block above plus
   `dry-run: no crontab change (use --install to apply)`.
3. The log is fresh. `tail -n 20 ~/.local/state/free-router/updater.log`
   (or `$XDG_STATE_HOME/free-router/updater.log`) ends with
   `<iso-utc> update --providers OK: catalog <snap> rankings <snap>`
   within the last ~6 h and
   `<iso-utc> update --benchmarks OK: catalog <snap> rankings <snap>`
   within the last ~24 h (`refresh._log_outcome`). Any `FAIL` line
   names the cause after the colon; follow it to step 5.
4. The snapshots agree.
   `./.venv/bin/python openceo-core/model_routing/cli.py status`
   reads `present` for config, state, policy, providers, catalog and
   rankings, plus `snapshot: <id>`. Then
   `free-router models --profile free-general --top 3` prints the same
   snapshot id in its header line; a mismatch means a consumer still
   holds a frozen round document (T12, by design) or a publish died
   mid-write (re-run the failed `update`; the previous files stay
   intact via `publish.atomic_write_json`).
5. Per-source freshness.
   `free-router sources --show-staleness` prints one line per provider
   (`cli._run_sources` over `refresh.source_staleness`):
   `<provider>: <n> entries, <m> verified, newest <iso-or-never>,
   ttl 6h, fresh|stale`.
   Every provider TTL is 6 h (`sources.SOURCE_TTLS`); naive persisted
   stamps read as UTC and the TTL boundary is inclusive (sched-harden,
   TASK-2026-01037). A trailing
   `catalog is stale: <reason>` line means the last good catalog keeps
   serving flagged stale. `--json` gives the same rows
   machine-readable. Stale plus a `FAIL` line in `updater.log` is the
   fail-closed contract, not data loss: the failed refresh kept the
   previous snapshots byte-identical (T12), appended the `FAIL` line
   and emitted a `refresh_failed` alert; a build with zero usable free
   routes likewise keeps the last good catalog flagged `STALE`
   (`refresh.update_providers`, `kept_last_good` alert).
6. Alerts. `tail ~/.local/state/free-router/alerts.jsonl`
   (`alerts.emit_alert`, one JSON line per event, never polled):
   `refresh_failed` (failed update, source `update --providers` or
   `update --benchmarks`), `no_free_models` (a successful refresh left
   zero usable deployments), `gateway_security` (gateway freeze, see
   Rollback step 4). No new lines since the last check is healthy.
7. AA major nights. When every Cron A run fails with
   `AA major moved; keeping previous`, Artificial Analysis shipped a
   new index major and no automatic recovery exists by design
   (`benchmarks.assert_same_aa_major` fails closed). This is Owner
   action OA-3 below (quarantine + re-baseline per REFRESH.md), never
   a code fix.

## Agendas: shared schedule kernel (TASK-2026-01038)

The kernel owns the only wait in the process; each domain agenda keeps
its collection, handler and rules, wakes the kernel, and runs on
per-agenda lanes so a slow handler never starves another agenda
(`schedule_kernel/kernel.py`, pinned with doubles by sched-harden,
TASK-2026-01037). Production registers, in boot order:

| Agenda | Registered when | Fires on |
|---|---|---|
| `research` | `RESEARCH_ENABLED` **and** `RESEARCH_SCHEDULER_ENABLED` (both default `False`, `settings.py`) | due research schedules (`research/schedule_agenda.py`, `lanes = 1` serial) |
| `horizon` | `HORIZON_ENABLED` (default `True`) | due horizon triggers (`horizon/schedule_agenda.py`) |
| `ceo` | always | due/backlogged CEO reasons (`ceo/schedule_agenda.py`); out-of-process writers poke `POST /api/ceo/wake` with `{"agenda": "ceo"}` (bearer, `main.py`) |
| `objectives-recovery` | always | due recovery parks (`objectives/schedule_agenda.py`); legacy parks are seeded at boot (`seed_recovery_parks`) |
| `dispatcher` | always | due dispatches; DeadlineWatch is the agenda's second `next_due` (`dispatcher_schedule_agenda.py`) |
| `mechanic-heartbeat` | always | heartbeat ticks (`mechanic/schedule_agenda.py`) |

1. Service up.
   `scripts/openceo-core-host.sh status` prints
   `openceo-core host is running under systemd (unit active).`
   plus the `release: {sha, dirty}` line. Any `WARNING` (two
   instances, wrong port owner, stray processes) stops the pass:
   fix the instance first, there is no second-opinion check.
2. Identity.
   `curl -s http://127.0.0.1:18765/health` returns
   `{"status": "ok", "service": "openceo-core", "release": {...}}`
   (`main.health`); the `release` matches the `status` line above.
3. All expected agendas registered.
   `scripts/openceo-core-host.sh logs 200` (i.e.
   `journalctl --user -u openceo-core-host.service`) shows one boot line
   `schedule-kernel started boot_id=<hex> agendas=[...]`
   (`kernel.start`). The list must contain every agenda the flags
   above imply: with research disabled and Horizon enabled it reads
   `['ceo', 'dispatcher', 'horizon', 'mechanic-heartbeat',
   'objectives-recovery']`; with both research flags on, `research`
   joins first. A missing name means its flag is off or its
   registration threw (the kernel logs and continues; one broken
   agenda never blocks boot).
4. `kernel.status()` is in-process only (no HTTP endpoint): `running`,
   `boot_id`, and per agenda `lanes`, `in_flight`, `next_due`, `hot`,
   `backoff_until`, `recovered` (claims reclaimed at boot),
   `last_error` (phase + class name, no payloads). Production evidence
   is therefore the boot line plus the per-agenda effects: free-router
   `updater.log` lines for the crons, the research inventory below for
   `research`, and the service log for CEO/dispatcher/recovery/horizon
   passes. A `last_error` with phase `next_due_not_claimable`,
   `foreign_boot_claim`, `duplicate_claim` or `claim_over_limit` is a
   contract breach worth an incident; anything else is a domain failure
   already counted in its lane.
5. Restart semantics (context for OA-1): `start()` runs
   `recover_at_boot` once per agenda before the loop; every agenda
   reclaims other-boot claims with a single catch-up per overdue item,
   never a burst (sched-harden pins this for `research` and for a
   generic second agenda).

## Research schedules: healthy inventory (TASK-2026-01038)

Source of truth: the `research_schedules` collection (`db/mongo.py`);
the agenda speaks to it through `next_due` / `claim_due` / `run` /
`settle` / `recover_at_boot`. Sched-harden pins the exact inventory
contract (`tests/test_schedule_operability_regress.py`, `_inventory`):

- List **unfiltered**, sorted by `next_run_at` ascending
  (`list_research_schedules` default sort, e.g. limit 1000): every
  row plus counts by `status` and by `run_state`.
- `nearest_claimable_due` = the minimum `next_run_at` over rows with
  `status: active` **and** `run_state: idle`. It must equal
  `agenda.next_due()` (the same single indexed query,
  `next_research_schedule_due_at`); a skew means the listing and the
  agenda disagree about what is claimable.
- Claim rule (atomic `find_one_and_update`, `claim_next_research_schedule`):
  `(status=active, run_state=idle, next_run_at <= now)`, oldest first,
  sealed with an incremented `fencing_token` and `claimed_boot_id`;
  `scheduled_for` freezes the executed due.
- Settle rule (`settle` = `_complete`/`_retry` with identical formulas):
  success clears the lease, records `last_run_at`/`last_result` and
  computes the next strictly-future `next_run_at`; failure retries
  with `backoff_seconds` up to `max_attempts` (default 3), then resumes
  cadence. A stale fence is ignored, never forced.
- Boot rule (`recover_research_schedules_for_boot`): with the single
  instance per flock, **every** `running` row whose `claimed_boot_id`
  differs from the fresh `boot_id` (including legacy rows without the
  field) is orphaned at once, with no age threshold: back to `idle`,
  lease cleared, `pending_reconcile: True`,
  `last_error: recovered_after_restart`, and one catch-up
  (`next_run_at = now`) per overdue active row. `expire_research_schedules`
  then moves actives past `expires_at` to `expired` (never deleted).

Healthy reads as follows (operator with host/Mongo access lists the
collection as above; field names, not a canned query, so the check
survives driver changes):

1. Zero rows `running` with a `claimed_boot_id` from another boot.
   Any such row after a restart means `recover_at_boot` did not run
   for `research` (flag off mid-boot, or the agenda failed to register).
2. `pending_reconcile` set on exactly the recovered rows, then cleared
   by their first catch-up settle (`_complete_updates` writes
   `pending_reconcile: False`). A row stuck `pending_reconcile: True`
   with a fresh `next_run_at` is waiting for its single catch-up, not
   broken; a row stuck with an old `next_run_at` never got reclaimed.
3. Overdue actives converge to one execution each: no row accumulates a
   burst for every missed interval, and `attempts` never exceeds
   `max_attempts` without resuming cadence.
4. `expired` rows stay for inspection (`dedupe_key` cleared, re-entry
   creates a new subscription); `cancelled` rows likewise.

## Owner actions, exact (TASK-2026-01038)

Every step below needs host access, a production flag, or a restart:
ticket executors never run them, they only record them here. Each
action names its trigger, its literal command, and its post-check.
No action uses or waits for `claudej`.

- OA-1 — Restart the core (after a merge, a flag flip, or key rotation).
  Trigger: any deploy or settings change. Command, from the main checkout:
  `scripts/openceo-core-host.sh restart`
  then `scripts/openceo-core-host.sh status`.
  The restart deploys only from a clean tree (writes `{sha, dirty}` to
  `.runtime/RELEASE` and aborts on tracked changes); the explicit
  override `OPENCEO_ALLOW_DIRTY=1 scripts/openceo-core-host.sh restart`
  starts with `dirty=true` recorded (TASK-2026-00367). Post-checks, in
  order: `status` reads active with no `WARNING`; `/health` release
  matches; the boot log shows the `schedule-kernel started` line with
  every expected agenda; the research inventory shows zero foreign
  `running` rows and `pending_reconcile` liquidated after the first
  catch-up (section above). The free-router crons need no restart:
  they run from the checkout, so the next Cron B after the merge
  already carries the new code.
- OA-2 — Install or remove the refresh block.
  Trigger: first activation (TASK-2026-00299 owns the host activation),
  path moves, or decommission. Commands:
  `./.venv/bin/python openceo-core/model_routing/schedule.py --dry-run`
  (review the two lines and the single log path),
  `timedatectl` (confirm the host zone; cron times are host-local),
  then `--install` (prints
  `installed free-router refresh block in the user crontab`) or
  `--uninstall` (prints `removed ...`, or
  `no free-router refresh block installed; nothing to remove` when
  already absent). Post-check: `crontab -l` shows the block exactly
  once (install) or not at all (uninstall); after an install, the next
  `updater.log` `OK` line arrives on schedule. Never wrap the cron
  lines in an outer `flock -n` on `update.lock`: `run_update` already
  locks in-process and a wrapper would self-lock every run.
- OA-3 — AA index major re-baseline.
  Trigger: every Cron A run fails with
  `AA major moved; keeping previous`. Commands (data, not code):
  back up `~/.config/free-router/rankings.json` to
  `/tmp/rankings-aaOLD-backup.json`, move the live file aside (e.g.
  into `history/` as `rankings-quarantined-aaOLD-<date>.json`), then
  either run once
  `./.venv/bin/python openceo-core/model_routing/cli.py update --benchmarks`
  from the main checkout or wait for the next `15 2 * * *` run
  (REFRESH.md § "AA index major moves"). Post-checks: one
  `update --benchmarks OK` line in `updater.log`, and
  `free-router models --profile free-general --top 3` serves the fresh
  order. Never compare quality scores across the major break; the
  provenance (`aa_index_version`) marks each baseline.
- OA-4 — Router flags (review + research routing).
  Trigger: paid-risk incident, bad ranking, or pilot gating.
  `review.free_router.enabled: False` in the project config
  (`config_loader.py`, default `True`; `free_router_settings`) takes
  reviews back to the non-free waves only (manual list retired in
  00428); `RESEARCH_FREE_ROUTER_ENABLED=false` (`settings.py`, default
  `False`; `research_wiring.research_router_settings`) drops research
  synthesis to the static model, keeping verified checkpoints under
  `research_checkpoints/` on disk. Both need OA-1 to take effect in
  long-lived workers. Post-checks: `validate-config` still `ok`;
  the next review round / research synthesis runs without free slots;
  `snapshot_max_age_hours` (default 30 both) unchanged unless the
  incident says otherwise.
- OA-5 — Agenda flags (research + horizon).
  Trigger: enabling the research pilot or silencing Horizon.
  Research registers only with **both**
  `RESEARCH_ENABLED=true` and `RESEARCH_SCHEDULER_ENABLED=true`
  (defaults `False`; `ResearchScheduleRuntime` skips registration
  otherwise, so nothing is recovered, claimed or executed);
  Horizon registers only with `HORIZON_ENABLED=true` (default `True`).
  Both need OA-1. Post-check: the `schedule-kernel started` boot line
  gains or loses the agenda name accordingly; for research, the
  inventory section above reads healthy within one catch-up.
- OA-6 — Key rotation record.
  Trigger: any `FREE_ROUTER_*` value change in
  `openceo-core/.env.free-router.local` (0600, names matter, values
  never printed). The Key rotation section above owns the file edit;
  the restart half is OA-1, and its post-checks apply plus
  `free-router validate-config` reading `ok` for secrets.
