<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/matharcs-logo-dark.svg">
    <img src="assets/matharcs-logo.svg" width="720" alt="MathARCS">
  </picture>
</p>

<h2 align="center">Autoformalization, Reasoning, and Collaborative Solving</h2>

<p align="center">
  English | <a href="README.cn.md">简体中文</a>
</p>

MathARCS is a local experiment platform for mathematical research with teams of AI agents.
You keep a **pool of agents** (Codex logins, API-key agents, Responses API endpoints) and
seat any number of them in two core workflows:

- **Solve** — *reasoning and collaborative solving.* A supervisor and autonomous researchers
  work on one problem around a shared proof board.
- **Formalize** — *autoformalization.* A team writes the result in Lean 4, and the controller
  itself recompiles and kernel-checks exactly the sources that were submitted.

Two single-agent assistants sit at either end: **Find** looks for publicly stated problems,
and **Organize** writes saved research up as a paper draft.

```mermaid
flowchart LR
    P[("Agent pool<br/>accounts · models")]
    F["Find<br/><i>assistant · 1 agent</i>"]
    S["<b>Solve</b><br/>supervisor + N researchers<br/>shared proof board"]
    A["<b>Formalize</b><br/>M formalizers → Lean 4<br/>controller kernel check"]
    O["Organize<br/><i>assistant · 1 agent</i>"]
    F -- "you choose a problem" --> S
    S -- "frozen proof" --> A
    S -. "paper draft" .-> O
    A -- "sources + receipt" --> O
    P -.-> F & S & A & O
    classDef core fill:#e3f4f1,stroke:#0a7f7a,color:#0b3b38;
    classDef aid fill:#f8fafb,stroke:#cfd8de,color:#3a4955,stroke-dasharray:4 3;
    class S,A core;
    class F,O aid;
```

## What a result means here

Every run records which of these rungs it actually reached, and never claims the next one.

| Evidence level | Who established it | What it is |
| --- | --- | --- |
| `CLAIMED` | the agent that wrote it | a claim |
| `TEAM_ACCEPTED` | the supervisor, reviewing the exact submitted version | another model session's opinion; can be wrong |
| `KERNEL_CHECKED` | the controller: sandboxed compile, kernel replay, axiom listing | a machine fact about the **formal statement** |
| human-confirmed | you | whether the Lean statement says what the problem says |

There is no separate "LLM verifier" stage. Rigor comes from review inside the team, from the
Lean kernel, and from keeping the one question a machine cannot settle — statement
faithfulness — in front of the reader. Novelty is not assessed by the platform.
[How each workflow works](docs/workflows.md).

## Quick start

```bash
conda env create -f environment.yml && conda activate matharcs   # or: pip install -e .[dev,research]
matharcs serve --open
```

In the browser: **Agent pool** → **Add an agent** → **Sign in with ChatGPT** on its card (a
login kept inside this workspace, separate from your normal Codex CLI) → **New task** → type a
problem → choose seats → **Start solving**. Tasks run in the background; close the page and
come back.

The same from a terminal:

```bash
matharcs agents add codex-a                             # a Codex agent with its own ChatGPT login
matharcs agents login codex-a                           # sign it in, inside this workspace
matharcs agents test                                    # one minimal request per agent: is it accepted?
matharcs agents usage                                   # usage left on each ChatGPT login, and its resets
matharcs solve --prompt "Prove that ..." --agents codex-a,codex-a --budget-time 2h
matharcs formalize --from-run run-xxxxxxxxxxxx          # needs Lean 4 + bubblewrap, see docs
matharcs organize --from-run run-xxxxxxxxxxxx           # zh + en manuscript, Markdown/PDF
matharcs find --query "open conjectures in combinatorics that could be formalized"
```

Formalize refuses to start on a machine that cannot run the controller's Lean check, so a
result is never labelled checked without one. [Setting up Lean](docs/workflows.md#formalize).

## Documentation

| | |
| --- | --- |
| [Usage](docs/usage.md) | install, browser workspace, every command, stop and resume, what a run directory holds |
| [Agents](docs/agents.md) | the pool, seats and supervisors, logins and API keys |
| [Workflows](docs/workflows.md) | how Solve, Formalize, Find and Organize work, and what each establishes |
| [Configuration](docs/configuration.md) | every `config.yaml` key, budgets, Lean and memory, upgrading from 0.1 |
| [Architecture](docs/architecture.md) | packages, checkpoints and recovery, isolation, testing |

[Result showcase](showcase/README.md): three candidates for manuscript development, kept as
historical records of the 0.1 pipeline.
