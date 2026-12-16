# AGENTS.md — Contrato operativo raíz (Tier S F7a)

Repo-root instructions. Every CLI in the Tier S roster reads this file
directly; prompts never paste it.

Sesiones del Owner: lee CLAUDE.md.

### Layout

- `openceo-core/` — orchestrator (Python, FastAPI, LangGraph), tests in `tests/`
- `openceo-core/agents/dev/tier_s/` — Tier S engine (F1–F7): single-ticket
  cycle, plan, gates, models, stores, telemetry
- `openceo-core/orchestration/` — shared orchestration both engines import:
  one-shot executors, review pool/rounds, findings, inbox, knowledge
- `openceo-core/app_session.py` — one fenced Musej answer for a local application (JSON in, JSON out)
- `openceo-core/objectives/` — company objective engine (execution state, planner models)
- `openceo-core/company_mandate.py` — company mandate + owner escalation policy
- `openceo-core/ops/` — deterministic project-creation library behind the operations skill
- `openceo-core/mechanic/` — default handler for stalls the engine did not foresee: generic stall rule, musej verdict, closed action vocabulary
- `openceo-react/` — dashboard (React 19 + Vite + Tailwind v4)
- `openceo-voice/`, `openceo-voice-android/` — realtime voice + Android app
- `workflows/` — deterministic Tier-0 YAML workflows
- `catalog/` — single agent catalog (index + cards + staff); loader `openceo-core/catalog.py` (Pydantic, fail-closed, boot gate)
- `projects/<project>/project.yaml` — per-project config (validated)
- `docs/work/TASK-2026-000NN-tema.md` — temporary ticket research (delete after)

### Python

- Always use the root venv: `./.venv/bin/python -m pytest …`
- Never create venvs in `/tmp`; never force-install into system python
- Compile-check touched files: `python3 -m py_compile <files>`

### Validate changed behavior

- Run `./.venv/bin/python scripts/test-changed.py` for local edits. Add `--base main` for branch commits or `--list` to preview.
- Add the relevant pytest file or node when Git and the filename matches miss coverage. For frontend changes, validate the affected UI behavior and build if relevant.
- Prefer unit tests and use mocks or simulated CLIs for integration. Mark complete workflows `e2e` and real-provider tests `live`. Run those and the full suite on a separate, explicit validation request.

### Service (host mode)

Use `scripts/openceo-core-host.sh restart|status`.

The core runs only as the user unit `openceo-core-host.service`
(TASK-2026-00510): `start`/`stop`/`restart`/`status`/`logs` always go
through `systemctl --user`/`journalctl` and fail with the install command
when the unit is missing; there is no script start path (single flock in
`.runtime/openceo-core-host.lock`, exit 3). The unit runs
`openceo-core-host.sh foreground`, restarts `on-failure` (`RestartSec=10`,
burst 5 per 600s, no retry on exit 3), records every stop in
`.runtime/last-exit.json` via `ExecStopPost=record-exit.sh`, and fires
`openceo-alert.service` (core-independent: spool, syslog, optional
webhook) on failure, including budget exhaustion. Migrate with
`scripts/openceo-systemd-migrate.sh install|uninstall|status`
(TASK-2026-00370).

`restart` deploys only from a clean tree: it writes the SHA to
`.runtime/RELEASE` (`{sha, dirty}`) and aborts on tracked changes; the
explicit override `OPENCEO_ALLOW_DIRTY=1` starts with `dirty=true`
recorded. The core exposes that identity in `/health` (`release`) and in
the boot log (TASK-2026-00367).

### Tier S executor contract

**Scope: this contract applies ONLY when your prompt names you a Tier S executor (builder/reviewer). Owner sessions follow CLAUDE.md §9 instead; executors never follow §9.**

- Work on the checked-out branch; NEVER commit, push, rebase, stash, or
  change branches. Only the orchestrator commits (squash) and merges.
- Orchestrator files live in `.openceo/` (PLAN, FINDINGS, FIX, HANDOFF,
  status; objectives engine: `objectives/<id>/`, `PLANNER_RESULT.json`,
  `OBJECTIVE_CLOSURE.md`). `.openceo/` is the orchestrator-wide scratch
  (TASK-2026-00136). Read them; write only the artifact your prompt names.
- Gates are run by the orchestrator; report failures with file + line.
- Reviewers: read-only worktrees, reports on stdout in §16.4 format (specified in the review request).
- One ticket = one session; no transcripts or diffs in prompts.

### Standing rules

- No polling or Mongo/API sweeps: react to CRUD events only. Single
  exception: the mechanic heartbeat (TASK-2026-00510).
- Fix the class of problem, never one live case: a stalled or failed
  execution gets no ticket-specific branch. Waits, retries and give-ups
  go through the generic stall rule and the mechanic
  (`openceo-core/mechanic/`); add code only when the mechanic cannot
  handle the class, and prefer a new mechanic tool over a new situation.
- Jardal ERP owns business state (`Task`/`Project`); Mongo owns execution.
  Never create Mongo-only tickets: internal creation goes through the
  ticket API (Jardal ERP first). Bounded exception: Horizon personal tasks
  are not company tickets and stay Mongo-only (no business mirror);
  any work on a company project/repo goes to Jardal ERP first.
- No secrets, credentials, or personal data in notes or temp docs.
- Conventions over configuration: mirror sibling code, reuse its helpers.
- Work rules live in the vault practices/ index (CLAUDE.md §1); zone rules in `.claude/rules/`.
- Real pilots TASK-2026-00219 and TASK-2026-00224 stay in TASK-2026-00233
  for dedicated Owner sessions with their dependencies complete.
