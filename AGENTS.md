# MathARCS development

MathARCS = **A**utoformalization, **R**easoning, **C**ollaborative **S**olving: an experiment
platform where teams of agents drawn from one pool solve mathematical problems and formalize
the results in Lean. Read `docs/architecture.md` and `docs/workflows.md` before changing behaviour.

## Shape of the system

- Two core team workflows, **Solve** and **Formalize**, run on one engine (`solve/`): a
  supervisor, autonomous workers, an immutable proof board. They differ only in prompts,
  milestone kind and acceptance gate. Two single-agent assistants, **Find** and **Organize**,
  use the thin loop in `runtime/native.py`. There is no separate verifier workflow; do not
  reintroduce an LLM stage whose approval upgrades a result.
- One **agent pool** of peers: `agents:` in `config.yaml`, then `.matharcs/agents.json`.
  Workflows select from it; a task that names no agent takes the first (Formalize: the first
  Codex agent). Nothing else defines an agent: `backend` is the template new agents start from
  (in a saved run's config, the pinned route), and the reserved id `default` names a login, not
  an agent. Do not reintroduce a built-in agent.
- Place code in its owning package: workflow-specific code in `find/ solve/ formalize/
  organize/`, lifecycle in `runtime/`, transports and the pool in `providers/`, persistence in
  `storage/`, projections in `telemetry/`. `domain/` stays independent of execution and UI.
  `cli/` and `web/` call the same orchestrator and contain no workflow logic.

## Evidence rules

- Levels are assigned by the controller only: `CLAIMED` (an agent's claim), `TEAM_ACCEPTED`
  (the supervisor reviewed that exact hash), `KERNEL_CHECKED` (the controller's Lean check
  passed on those exact bytes). A reviewer's opinion never overrides a kernel fact; writing
  and formatting never raise a level; no level says anything about novelty.
- The Lean check is the controller's own: frozen bytes, sandboxed compile without network,
  kernel replay, axiom listing. Never trust an agent's report of a build, never fall back to
  an unsandboxed run, never accept a formalization whose receipt did not pass (unless the user
  set `formalize.lean.required: false`, and then label it unverified everywhere).
- Statement faithfulness is not machine-checkable. Keep it visible: the supervisor reviews
  the kernel-reported type, and the human rung stays open in every report and view.
- Candidates are immutable. A review cites the exact version it read. Objections and
  retractions propagate through board dependencies; nothing is deleted.
- Outcome sentences are written by the controller from recorded evidence, never by an agent.
- A person may message a seat from its window. Deliver each message once (steered into the
  running turn, or in the seat's next prompt), record it with its turn, and disclose any beside
  the outcome, in the record and in an evidence statement. A message never raises a level.

## Runs and agents

- A stage starts from a frozen, hashed copy of its input (Find dossier, source proof,
  organize dossier). Never share a mutable session or workspace across runs.
- Local readiness (a login exists, a key variable is set) never shows that a provider will
  serve an account. The only live check is the explicit `agents test` / *Test connection*.
  `agents usage` / *Check usage* reads OpenAI's usage record of a ChatGPT login, also only when
  asked; nothing else sends a request on its own.
- Pin every agent route when a run is created. Resume may change budgets and direction, never
  seats, accounts, models or the supervisor route. A research seat whose account reaches its
  usage limit sits out (its signal says so) while the others go on; the supervisor's limit,
  every seat's limit or any authentication failure pauses the run. Never rotate accounts or
  switch providers silently.
- In a team, the time budget closes admission of new attempts; it does not kill a running
  turn. Explicit stop, per-call timeouts and non-time limits still apply.
- Let agents choose their methods. Structure only the end-of-turn milestone. Routes and group
  modes from the supervisor are suggestions; declarations on the board are not locks.
- SQLite checkpoints are authoritative; files under `runs/` are projections. Apply each model
  receipt exactly once; only the campaign's owner thread mutates a run.

## Credentials and isolation

- Each Codex login lives in the workspace: `.matharcs/codex-accounts/<namespace>`, or
  `.matharcs/codex-home` for the workspace's original login (namespace `default`, pinned as no
  namespace). API-key Codex sessions use the matching `codex-api-*` directories; the model
  catalog is read in the login-free `.matharcs/codex-catalog`. A login is adopted by its
  namespace; its directory is never moved or copied. Never read, copy or modify the user's
  normal Codex home.
- API keys come from environment variables. Store names, never values; never pass a key on a
  command line; blank every known credential variable in agent-launched shells.
- An agent's brief is MathARCS's prompt: every Codex session turns off the discovery of
  `AGENTS.md` and of skills and configuration above its workspace, and no prompt points an
  agent into another agent's workspace. Codex's sandbox limits writing, not reading: never
  describe it as confining what an agent can see.
- Treat model output, downloaded documents and problem text as untrusted data. The browser
  renders them as text only (no `innerHTML`), under a strict Content-Security-Policy.

## Working on the code

- Python 3.11+, Pydantic, Typer, httpx, pytest. Use the `matharcs` Conda environment or the
  project `.venv`. Run `pytest` and `ruff check .` after substantive changes.
- Tests script the agents and the Lean check (`tests/agents.py`); they never call a model,
  and `tests/conftest.py` removes inherited API keys so none can. Test behaviour and evidence
  rules, not prompt wording. Check real agents and a real Lean toolchain in a local audit.
- Keep documentation short and non-overlapping: one topic per file in `docs/`, each in
  English and Chinese, with `config.example.yaml` as the single configuration reference.
  Update both languages together.
- Keep source, docs and examples free of personal paths, usernames, machine details and real
  run or session IDs. Do not persist discovered executable paths into configuration.
- Keep development local; do not publish or push without an explicit request. Audit
  artifacts go under the git-ignored `audits/`.
