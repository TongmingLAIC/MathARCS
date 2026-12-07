# Configuration

English | [简体中文](configuration.cn.md) · [Overview](../README.md)

`config.yaml` in the workspace root is optional; every key has a default. The annotated
reference is [`config.example.yaml`](../config.example.yaml). `matharcs init` writes a short
starter file. Command-line options and the browser form override it for one run, and each
run stores its own frozen copy.

## Sections

| Section | Controls |
| --- | --- |
| `backend` | not an agent: the settings a new agent starts from — `mode` (`codex` / `chat`), `codex_auth`, `model`, `reasoning_effort`, web search and network access |
| `agents` | pool agents defined here — [Agents](agents.md) |
| `solve`, `formalize` | the team: `agents` (seats), `supervisor`, `max_groups`, `supervisor_timeout_seconds`, `board_review_interval_seconds`, `adaptive_coordination` |
| `formalize.lean` | the controller's Lean check: `required`, `command`, `library_paths`, time and memory limits |
| `find`, `organize` | the assistant (`agent`); Find's source fetching and the size of the dossier it hands to Solve |
| `budget` | time, model calls, tokens, `solve_until_budget_exhausted`, `allow_api_billing` |
| `resources` | how many runs and Lean checks may run at once; memory guards |
| `tools` | limits of the controller's own source fetching |
| `model_providers` | named OpenAI-compatible Responses endpoints |

## Budgets

- `max_wall_time_minutes` counts active time, not time spent queued or stopped. For a team
  it closes admission of new attempts; running attempts finish and are reviewed.
- `max_iterations` is the number of model calls across all agents of a run, supervision
  included. One call is always kept in reserve for the closing review.
- `max_input_tokens` / `max_output_tokens` are checked between calls. If a limit is set and
  some call did not report its usage, the run pauses rather than guess.
- `allow_api_billing: false` refuses any task with an API-billed agent.
- `solve.supervisor_timeout_seconds` bounds one supervision call; `null` lets a long review
  finish. An agent's own `native_turn_timeout_seconds` (in its `backend`) bounds one worker
  turn (default: unbounded).

## Lean and memory

`formalize.lean` configures the controller's check, not what agents run in their own shells.

| Key | Meaning |
| --- | --- |
| `required` | `true`: refuse to start Formalize when the check cannot run here. `false`: collect drafts that are labelled unverified |
| `command` | the `lean` executable; `leanchecker` must be in the same toolchain |
| `library_paths` | prebuilt library directories (Mathlib and its dependencies); trusted, never rebuilt |
| `timeout_seconds` | total time for compiling, replaying and inspecting one submission |
| `memory_mb` | Lean's own `-M` threshold per process |
| `address_space_mb` | virtual address-space ceiling per process; must comfortably exceed `memory_mb`, because Lean reserves stacks and maps libraries |
| `max_object_mb`, `max_total_object_mb` | size limits on compiler output |

Importing all of Mathlib takes about 6.5 GB of resident memory per Lean process and about two
minutes per check (measured with Lean 4.36), in the agents' shells as well as in the
controller's check; the defaults (`memory_mb: 8192`, `address_space_mb: 32768`) allow for it.
A check stopped by these limits ends as `MEMORY_LIMIT` and names the setting to raise.
Plan for that memory times the number of Formalize seats, and keep
`resources.max_concurrent_formal` at 1 unless the machine is large. On WSL, raise the VM's
memory in `.wslconfig` first. `resources.memory_soft_limit_mb` stops a run cooperatively when
its sampled process-tree memory exceeds the limit; `min_available_memory_mb` delays a start
while the machine is short of memory.

## Model providers

```yaml
model_providers:
  lab:
    label: Lab gateway
    chat: {base_url: https://llm.example.org/v1, api_key_env: LAB_API_KEY, tools: []}
    models:
      - {id: lab-large, reasoning_efforts: [low, high], default_reasoning_effort: high}
agents:
  - id: lab
    backend: {provider: lab, model: lab-large}
```

A provider must speak the Responses API; `tools` lists the hosted tools it supports (an
empty list means none). Agents with a custom endpoint have no default model: name one.

## Upgrading from 0.1

A 0.1 `config.yaml` still loads; removed keys are dropped and moved ones are translated:

| 0.1 | 0.2 |
| --- | --- |
| `backend`, the agent of every task | not an agent, only the settings a new agent starts from: add one to the pool (`codex_identity: default` keeps the login in `.matharcs/codex-home`) |
| `solve.parallel_agents: N` | still accepted: N seats of the first pool agent; prefer `solve.agents` |
| `solve.agent_slots`, `solve.supervisor_backend` | pool agents the team selects (`solve.agents`, `solve.supervisor`); `.matharcs/agents.json` is read as before |
| `verification.lean_command`, `lean_library_paths` | `formalize.lean.command`, `library_paths` |
| `verification.fetch_sources`, `max_sources`, … and `discovery.*` | `find.*` |
| `budget.max_external_cost_usd: 0` | `budget.allow_api_billing: false` |
| `backend.mode: work` | `codex` |

Removed, with an explicit error if still selected: the structured protocol
(`execution: structured`), manual handoff (`mode: manual`), allocation scheduling
(`coordination: allocation`). Also removed: the Verify workflow, the old find→solve→verify
`run`, `submit`, `demo`, and the options `--mode`, `--execution`, `--parallel-agents`.

Runs saved by 0.1 cannot be opened by 0.2. They are neither migrated nor modified: their
files stay under `runs/`, and `matharcs status` and the browser say how many were skipped.
