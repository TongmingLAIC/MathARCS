# Architecture

English | [简体中文](architecture.cn.md) · [Overview](../README.md)

## Packages

```
src/matharcs/
  config.py        the configuration schema: pool, teams, assistants, limits; 0.1 migration
  domain/          Pydantic contracts: Run, Problem, Candidate, FormalSubmission, milestones
  providers/       how an agent is reached: Codex app-server, Responses API; the pool; credentials
  runtime/         orchestrator (create / drive / resume / stop), the single-assistant loop,
                   prompts, milestones, budgets, resource admission
  solve/           the team engine shared by Solve and Formalize: campaign loop, attempts,
                   receipts, proof board and bulletin, supervisor contracts
  formalize/       source handoff, submission freezing, the controller's Lean check
  find/            discovery handoff and independent source-evidence checks
  organize/        dossier capture, evidence statement, Markdown/PDF export, bundles
  storage/         SQLite checkpoints and confined file I/O
  telemetry/       activity projections, metrics, the experiment record
  tooling/         the controller's own source fetching and its isolated helper process
  cli/  web/       the two front ends; both call the same orchestrator
```

Dependencies point inward: `domain` knows nothing about execution or UI; `cli` and `web`
contain no workflow logic. Solve and Formalize differ only in their prompts, their milestone
kind and their acceptance gate.

## One run, end to end

1. **Create.** The orchestrator validates the input, resolves the selected agents from the
   pool into pinned seats, freezes any handoff (Find dossier, source proof, organize
   dossier) and writes the first checkpoint.
2. **Drive.** A resource gate admits the run. Find and Organize use a thin loop: prepare a
   prompt, call the agent, read its milestone, apply it. Solve and Formalize use the campaign:
   an owner thread schedules supervisor and worker turns in a thread pool; worker threads
   only produce *receipts*, and only the owner thread changes the checkpoint.
   A Codex turn is one `codex app-server` process in the seat's own conversation. Its
   notifications are recorded in the shape `codex exec --json` used, its streamed text apart;
   a person's message from a seat window is steered into the running turn (see
   [Seat windows](workflows.md#seat-windows)).
3. **Milestones.** An agent is free between milestones. At the end of a turn it registers one
   small JSON object (progress, selection, candidate, formalization, organization, stop).
   Nothing else about its work is structured.
4. **Finish.** The outcome sentence is written by the controller from the evidence, the
   experiment record and metrics are regenerated, and the run is marked completed.

## Checkpoints and recovery

- SQLite holds one authoritative JSON checkpoint per run plus an event log. Files under
  `runs/<id>/` are projections and agent output.
- Every model call writes its prompt before it starts and a receipt when it returns. A
  receipt is applied exactly once; replaying one is a no-op.
- After a crash, `resume` reads the saved receipt if there is one. Otherwise it stops the
  identified orphan process, records an interrupted attempt with unknown usage, and continues
  the same agent conversation. A hosted Responses call that is still running is polled
  rather than started again.
- Candidates are immutable. Each is written once, and later stages recheck its bytes against
  its hash before using it.

## Trust boundaries

- **Agents are untrusted authors.** Their output, downloaded documents and problem text are
  data. The browser renders all of it as text.
- **Codex agents** run in Codex's own `workspace-write` sandbox; there is no unsandboxed
  fallback. It limits **writing**: each agent can write only in its own workspace inside the
  run directory. It does not limit **reading**: an agent's commands can read whatever the user
  running MathARCS can read, including other agents' workspaces and the logins under
  `.matharcs/`, and they have network access unless `native_network_access: false`. Run
  MathARCS as a user that holds nothing an agent must not see.
  Where that sandbox cannot run (a container that forbids user namespaces), an agent may set
  `codex_sandbox_mode: danger-full-access` explicitly; it is never chosen automatically, and
  its commands can then also write anywhere that user can, so isolate the machine itself.
- **An agent's brief** is MathARCS's prompt. Codex loads no `AGENTS.md` from the workspace or
  above it, and no skills or project configuration from above it, so a workspace kept inside
  a repository does not inherit that repository's instructions. What you place in an agent's
  login directory (such as `.matharcs/codex-accounts/<namespace>/AGENTS.md`) or in
  `~/.agents/skills` does apply.
- **Submitted Lean** is compiled only inside bubblewrap without network, with a read-only
  toolchain and resource limits. Submitted modules are inspected as data.
- **Credentials.** Logins live in private directories under `.matharcs/`; API keys come from
  environment variables whose names, never values, are stored. Nothing falls back to another
  account, provider or login.
- **The local server** binds to loopback, checks `Host` and `Origin`, requires a per-process
  token for every change, and sends a strict Content-Security-Policy. A seat window shows that
  seat's workspace read-only and never follows a symbolic link out of it.
- **Evidence levels** are assigned by the controller. A reviewer's opinion never overrides a
  kernel fact, and formatting never raises a level.

## Testing

```bash
pytest                 # scripted agents and a scripted Lean check; no model is called
ruff check .
```

`tests/agents.py` provides the scripted supervisor, workers, assistants and Lean check used
across the suite; `tests/test_arcs_pipeline.py` runs the whole chain on them. The browser
tests need Playwright's Chromium and are skipped without it.

What the suite establishes: scheduling, checkpointing, recovery, handoffs, gating and
presentation behave as specified. What it cannot establish: that a model proves anything, or
that a real Lean toolchain is installed correctly — run `matharcs doctor`, then a small
`matharcs formalize --problem add-zero` (see `examples/`) on the target machine.
