# Usage

English | [简体中文](usage.cn.md) · [Overview](../README.md)

## Install

```bash
conda env create -f environment.yml && conda activate matharcs
# or, in a virtual environment of your own (Python 3.11+):
pip install -e ".[dev,research]"
```

| You want | You also need |
| --- | --- |
| Codex agents | the official `codex` CLI on `PATH` |
| Responses API agents | an API key in an environment variable |
| Formalize | Lean 4 (`lean`, `leanchecker`), `bwrap` (bubblewrap) and `prlimit`; a prebuilt Mathlib for most mathematics — [details](workflows.md#formalize) |
| PDF manuscripts | `pip install -e ".[reports]"` and `playwright install chromium` |

A new workspace has no agents yet: add one and sign it in, on the **Agent pool** page or with
`matharcs agents add <id>` and `matharcs agents login <id>` ([Agents](agents.md)).
`matharcs doctor` reports what is ready locally: each pool agent, and the Lean check environment.
`matharcs agents test` then asks each agent's provider for one minimal reply.

## Browser workspace

```bash
matharcs serve            # prints the address; --open opens it, --port picks a port
```

The workspace is the directory you run it in (or `--root DIR`, placed before `serve`). The page
opens on the **Overview**; four more sections sit under *Research* and *Resources*:

- **Overview** — its head offers *New task* (*Add an agent* while the pool is empty). Figures:
  runs *Running* and needing *Attention* (failed, interrupted, paused or rate-limited), which
  open the Runs list under the same filter; results by evidence level; the pool. Below them are
  the research pipeline (each stage's runs and the most it can establish), recent runs, and
  next steps: an accepted proof no Formalize task has started from, and every kernel-checked
  formalization, whose Lean statement waits for you to read. The overview reads no sign-in or
  usage itself; it shows what the Agent pool page has read.
- **New task** — pick a stage of the pipeline, fill in its input, seat agents, start. The
  summary beside the form names the seats as the run will number them and the most evidence
  the stage can establish.
- **Runs** — every run as an experiment record: the evidence ladder, the team and proof
  board, results, live activity, the full record. The list filters by state (All, Running,
  Attention, Finished) and searches titles and IDs. *Formalize this* and *Write up* start the
  next stage from a finished run.
- **Agent pool** — add agents and sign them in; a summary counts them by kind, the ChatGPT
  logins signed in and, once you check usage, the logins out of it. Signed in means the
  credentials are kept in this workspace; *Test connection* checks whether the provider
  accepts them. [Agents](agents.md).
- **Problems** — problems you typed, imported or chose from Find.

Tasks run in detached background workers. Closing the page or the server does not stop them.

| Command | Effect |
| --- | --- |
| `matharcs serve --status` | list this workspace's running UI servers and their addresses; changes nothing |
| `matharcs serve --stop` | close them (all ports, or one with `--port`); research workers keep running |
| `matharcs serve --wsl-direct` | also accept the Windows host of a WSL machine; the default is loopback only |

Use the same `--root` / `--config` with `--status` and `--stop` as you used to start. After
updating MathARCS, run `matharcs serve --stop` once: a server the earlier version started still
serves the updated page, which then says so and sends it no changes. `--status` names such a
server, and `--stop` closes it too.

## Commands

Global options go first: `matharcs --root DIR --config FILE <command>`.

### Solve — a team works on one problem

```bash
matharcs solve --prompt "Prove that for every n ≥ 1 ..."
matharcs solve --problem odd-sum --agents codex-a,codex-a,codex-b --supervisor api --budget-time 3h
matharcs solve --from-find run-xxxxxxxxxxxx --problem <id from its shortlist>
```

`--agents` lists seats as pool ids; repeat an id for several sessions of the same agent.
Without it the team is `solve.agents` from `config.yaml` (one seat of the first pool agent if
unset).
`--message` gives the team a direction (a method to try first, what to emphasize); the
problem statement is never changed by it. Other options: `--max-calls`, `--max-groups`,
`--full-budget`, `--model`, `--reasoning-effort` (one-run overrides applied to every
selected agent).

### Formalize — Lean 4 sources, checked by the controller

```bash
matharcs formalize --from-run run-xxxxxxxxxxxx             # the accepted proof, else the latest
matharcs formalize --from-run run-xxxxxxxxxxxx --candidate candidate-xxxxxxxxxxxx
matharcs formalize --problem odd-sum --proof examples/odd_sum.proof.md
matharcs formalize --problem add-zero                      # statement only: find the proof too
```

Team options are the same as for Solve; without `--agents` the team is `formalize.agents`
(one seat of the first Codex agent in the pool if unset). Seats must be Codex agents; the
supervisor may be any.

### Solve then Formalize

```bash
matharcs run --prompt "..." --agents codex-a,codex-a --budget-time 2h
```

Runs Solve, and formalizes the result only if the supervisor accepted a complete proof.
The time budget applies to each stage. Before Solve starts, it checks that Formalize could
start: its seats (`--formalize-agents`, else as for `formalize`) and the Lean check.

### Find and Organize — one assistant each

```bash
matharcs find --query "open conjectures in combinatorics that could be formalized" --count 5
matharcs organize --from-run run-xxxxxxxxxxxx --language en --instructions "For a combinatorics audience"
```

`--agent ID` picks the assistant from the pool (without it: `find.agent` / `organize.agent`,
else the first pool agent). Find ends with a shortlist and never starts solving. Organize
accepts a Solve or a Formalize run and always writes Chinese and English.

### Everything else

| Command | Purpose |
| --- | --- |
| `matharcs agents [list\|add\|remove\|login\|test\|usage]` | manage the pool; `test` asks each provider for one minimal reply; `usage` shows each ChatGPT login's usage left and when it resets — [Agents](agents.md) |
| `matharcs add --statement/--file/--url` | save a problem; `--formal-target` pins the Lean proposition to prove |
| `matharcs problems` | list saved problems |
| `matharcs status [RUN] [--json]` | list runs, or show one |
| `matharcs resume RUN [--message ...] [--budget-time ...] [--max-calls ...]` | continue a checkpoint |
| `matharcs stop RUN` | stop gracefully |
| `matharcs report RUN [--show]` | regenerate the experiment record |
| `matharcs export RUN --format markdown\|json\|pdf\|bundle\|public_bundle [--output FILE] [--language zh\|en]` | export a record, or an Organize run's manuscript and materials |
| `matharcs init` / `matharcs doctor` | write a starter `config.yaml` / check local readiness |

## Stopping and resuming

- **Stop** asks the running agents to end their current turn and saves a checkpoint. Nothing
  already saved is lost.
- **Resume** continues the same conversations. `--budget-time` and `--max-calls` are new
  *totals*, not additions. `--message` gives a direction; a team keeps following it until
  you replace it.
- A team run that **ended at its time or call limit** continues as soon as you raise that
  limit. A run that **ended with an accepted result** (and any finished assistant) continues
  only with a new `--message`: the result stays on record, and the supervisor decides again
  with the direction in view.
- Commands exit non-zero when a run stopped on an error (a failed or rate-limited agent, a
  rejected checkpoint). Finishing, stopping and reaching a limit exit 0.
- A run **keeps its agents for life**. To use other agents or models, start a new run.
- In a team, the time budget stops *admission of new attempts*. Attempts already running are
  allowed to finish and are then reviewed, so a run can end somewhat after its limit.
- If a worker process dies, resuming recovers its saved receipt or its session; time while
  nothing was running is not charged.

## What a run directory holds

```
runs/run-xxxxxxxxxxxx/
  report.md                 the experiment record: inputs, agents, usage, outcome
  config.yaml               the frozen configuration, including the pinned seats
  metadata.json  checkpoints/  events.jsonl  metrics.json  usage.json
  candidates/               every submitted version, immutable
  tasks/<task>/<attempt>/   prompt, answer, visible progress, raw events, live text, receipt
  operator-messages.jsonl   messages sent from seat windows; deliveries are in the checkpoint
  workspace/                the first worker's workspace (its bulletin/ is the board view)
  solve-workspaces/<id>/    the other workers' and the supervisor's workspaces
  solve-board/materials/    files frozen when they were published on the board
  solve/summary.md          the team's closing summary
  formal/checks/<key>/      controller Lean check: logs and receipt.json
  discovery-context/        frozen Find dossier of the chosen problem
  organized/                report.zh.md  report.en.md  *.pdf  paper/  materials/  handoff/
```

SQLite (`.matharcs/state.sqlite3`) holds the authoritative checkpoints; the files above are
reproducible projections of it plus what the agents wrote.
