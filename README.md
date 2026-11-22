<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/matharcs-logo-dark.svg">
    <img src="assets/matharcs-logo.svg" width="720" alt="MathARCS">
  </picture>
</p>

<h2 align="center">Collaborative mathematical research and formal verification</h2>

<p align="center">
  English | <a href="README.cn.md">简体中文</a>
</p>

<p align="center">
  <a href="docs/usage.md">Usage</a> · <a href="docs/solve-teams.md">Supervised Solve</a> · <a href="showcase/README.md">Result showcase</a>
</p>

**Coordinate research agents. Share mathematical evidence. Check formal proofs.**

**MathARCS — Autoformalization, Reasoning, and Collaborative Solving.** ARCS stands for **A**utoformalization, **R**easoning, and **C**ollaborative **S**olving.

MathARCS is a local research platform for multi-agent mathematical problem solving and automated formal verification. It connects problem discovery, collaborative exploration, formalization attempts, independent review and research reporting. Agents can develop proofs and counterexamples with computational tools; shared records preserve assumptions, dependencies and the evidence obtained at each stage.

Solve can coordinate a **global supervisor, autonomous research agents and a shared proof board**. The supervisor offers ideas and reviews evidence; researchers choose their own directions and share intermediate results. Find, independent Verify and Organize remain separate stages.

The platform supports sustained research with either one agent or a supervised team. Its objective is to produce inspectable mathematical arguments, reusable intermediate results and formal verification evidence where available. Lean checks and independent mathematical review are recorded separately, including the relationship between a formal statement and the original problem.

## Research workflows

### 1. Find: identify and assess research problems

> Identify precise mathematical questions with traceable sources and a documented research status.

Let it search the web, read original papers and problem lists, and check the exact statements, existing progress, and whether a solution has already appeared. It should then explain why a problem is worth attempting, given its scope, the available tools, and the research budget.

You can also supply a mathematical problem directly, from a bounded lemma to an open research question. The statement, assumptions, related work and intended scope become the basis for the research record.

**Find → your choice → Solve:** compare the shortlist’s difficulty, verification and Lean feasibility, then choose a problem yourself. The solver receives the selected Find dossier and research notes; the recommendation never starts solving automatically.

### 2. Solve: supervised research with shared proofs

> Start with one researcher; let several explore different routes when resources permit.

Give it a problem, some time, and access to tools. Let it decide how to proceed: search the literature, break down the problem, derive lemmas, write programs, run experiments, look for counterexamples, and change direction when an approach fails.

The supervisor receives the original problem and offers ideas. **Researchers choose their own directions**: they may accept, adapt or decline a suggestion without asking permission. They declare their current work on the board, check for overlap, and decide whether to reuse a result, collaborate or perform an independent check. Each keeps its own session and native tools. Intermediate theorems carry assumptions, proof steps and dependencies; the supervisor reviews exact evidence versions and offers further suggestions.

The board now separates compact theorem dependencies from on-demand proof archives. Researchers can register work, discover peers and voluntarily join observable channels; the supervisor can archive or restore entries without deleting evidence. [Proof graph and collaboration guide](docs/proof-board.md).

Users may optionally enable **supervisor coordination adjustments**: tune review timing, archive suggestions and collaboration guidance from observed research activity, with a versioned history and outcome assessments. This is off by default; see the [board guide](docs/proof-board.md#optional-coordination-adjustments).

```mermaid
flowchart TD
    P["Selected or supplied problem"] --> S["Global supervisor<br/>Suggest · review · synthesize"]
    S -->|"Original target + optional ideas"| R["Autonomous researchers<br/>Choose routes · keep native tools"]
    R -->|"Result signal"| S
    R -->|"Publish theorem + proof chain"| B[("Proof dependency graph<br/>Statements · assumptions · standing")]
    B -->|"Load derivations on demand"| A[("Proof archive<br/>Steps · sources · immutable versions")]
    R <-->|"Register work · join voluntarily"| C["Activity registry + peer channels"]
    C -->|"Inspect cooperation"| S
    S -->|"Archive / restore; no deletion"| A
    B -->|"Read relevant evidence"| R
    B -->|"Periodic review requests"| S
    S -->|"Review opinions + research synthesis"| B
    T["Time budget reached"] -.->|"Stop new assignments"| S
    S -->|"Finish active attempts, then close"| O["Solve summary<br/>Candidate proof / partial result / unresolved"]
    O -->|"Start separately"| V["Verify<br/>Independent proof, coverage and novelty checks"]
    V -->|"Optional"| H["Organize<br/>Chinese + English expert reports"]
    classDef agent fill:#e5f2ec,stroke:#2b7663,color:#173d33;
    classDef record fill:#f7f2e6,stroke:#a78b50,color:#493c24;
    class S,R agent;
    class B,O,A,C record;
```

A researcher's return is a **signal**, not the end of Solve. A complete claim goes to the supervisor for review. After a partial attempt, a free researcher can make one autonomous continuation ahead of review within the existing capacity and budget; ordinary partial signals are batched while peers work. Invitations, unread discussions and possible overlaps appear in a personal inbox. An accepted complete claim may close new assignments early; active researchers still return before the final summary. The optional **Use full Solve time budget** setting continues exploration and self-checking.

**The time budget stops new assignments, not ongoing research.** At three hours, for example, active attempts keep working until they return. The supervisor then reviews and saves the outcome without relaunching an unsuccessful researcher. Total duration can exceed three hours; explicit stop, provider failures and other configured limits still apply. By default, periodic board reviews wait for slot 1 to be free. An optional [dedicated supervisor connection](docs/agents.md#dedicated-supervisor) can review while every researcher is busy, adding at most one simultaneous call.

Enable this mode for a **new standalone Solve** by setting **Solve parallelism** to 1–32 in the browser, or `solve.coordination: supervised` and an explicit `solve.parallel_agents` in configuration. Set a group cap and separate connections on the [Agents page](docs/agents.md) if needed. A null parallelism setting retains native delegation; old saved tasks retain their allocation protocol. The automatic `run` command retains its existing workflow. See the [Solve guide](docs/solve-teams.md) for setup, budgets and recovery.

A research attempt may produce a complete candidate proof, a partial result, a counterexample or evidence against an approach. The platform preserves each outcome together with its assumptions, sources and verification status.

**Supervisor acceptance is a Solve opinion, not independent verification or a novelty certificate.** The proof graph makes evidence inspectable; it does not establish theorem equivalence or guarantee that agents avoid all repeated work.

### 3. Verify: assess proofs and formal evidence

> Evaluate the argument, its coverage of the original problem and the available verification evidence.

Ask an agent to review it in a separate review session. It checks the problem, candidate proof, and references for missing assumptions, circular reasoning, calculation errors, and counterexamples. It also checks whether the supposedly new result already exists.

When it finds a problem, send specific feedback back to the original research session for revision. When it cannot reach a conclusion, keep that uncertainty in the record.

**Passing an agent review is only preliminary evidence.** Finite experiments and model approval cannot replace a mathematical proof. Calling a candidate a reliable new result requires stronger proof checking, with formal verification where suitable and review by mathematics experts.

### 4. Organize: make the result readable by an expert

> The proof, experiments and review are scattered across files. How can someone assess the whole argument?

After Verify, optionally ask **Organize** to assemble a readable account of the original problem, assumptions, proof strategy, detailed argument, supporting materials and review findings. It produces **Markdown and PDF reports**, with a source manifest and compact materials for inspection.

The report keeps missing steps, failed checks and uncertain novelty visible. Organizing a result does not raise its verification level; it prepares the record for human review.

## Platform capabilities

MathARCS preserves each research agent's native tool use and session continuity, allowing agents to choose their methods within configured budgets. It organizes their work into research records that can be resumed, revisited and checked:

- **Continuous research:** preserve the same research session and working files, resume after interruptions, and add guidance along the way.
- **Supervised collaboration:** autonomous route choice, work declarations and voluntary channels within user-set limits; share versioned theorems, proof chains and review opinions.
- **Native tools:** use official Codex search, shell, computation, and file tools, with a dedicated MathARCS login and tool configuration.
- **Research budgets:** account for researcher and supervisor usage; in supervised Solve, stop new work at the time limit and let current attempts return for review.
- **Results and review:** save candidate proof versions, references, review feedback, and research reports, distinguishing progress, conjectures, and verification evidence.
- **Formalization and evidence checks:** agents can develop Lean proofs using their tools; Verify independently retrieves quoted sources, records original-problem coverage and rechecks attached Lean sources with bounded execution receipts. See the [evidence policy](docs/evidence.md).
- **Local browser workspace:** launch `matharcs serve` to find problems, start solutions, review proofs, organize expert reports, and manage research history from your browser.

The code provides four independent workflows: **`find`, `solve`, `verify`, and `organize`**. The `run` workflow connects finding, solving and verification; organizing is an explicit, optional follow-up. Finding produces reusable problem statements, solving saves candidate proofs, verification produces a separate review, and organizing prepares matching Chinese and English expert reports, each in Markdown and PDF.

Choose an entry point independently of the agent engine: use the **browser** or **terminal** with **Codex agent** (`codex`, native tools and sessions, authenticated by ChatGPT login or OpenAI API key) or **API agent** (`chat`, an independent Responses harness with persistent context and hosted tools). Configure each Solve slot separately on the [Agents page](docs/agents.md). Compatible Responses providers can be configured separately; other protocols require an adapter. See [backend and model configuration](docs/configuration.md).

New OpenAI agent configurations use **`gpt-6-astra` / `max`** across subscription and API connections. Each slot can override these settings; saved tasks retain their original model configuration.

Contributions can improve collaborative exploration, formalization workflows, proof reuse, verification evidence and reproducible research.

## Result showcase

[Explore the three publication candidates](showcase/README.md): coefficientwise log-convexity of Sun's beta polynomials, the cubic Franel tail, and equidistribution of four mesh patterns on involutions. Each case includes complete bilingual expert reports, a submitted proof, historical review evidence and a list of remaining manuscript work; available Lean sources and certificates are included. These are candidates for expert review and manuscript development, not three certified new solutions. Large dependencies and runtime caches are excluded.

The beta case has a historical replay receipt for its main Lean declaration, with dependency pins and statement-equivalence certification still missing. Franel has a written candidate without a full formal receipt; mesh has partial Lean verification. Novelty remains “potentially new” or “unknown.” These historical results are not an evaluation of the new supervised workflow; each case's review records explain its evidence limits.

## Get started

Start with the [browser quickstart](docs/usage.md#local-browser-workspace): install MathARCS, run `matharcs serve`, and open the printed address. Sign in through the **MathARCS account** panel for Codex, choose a model, then **Find → choose a problem → Solve → Verify**. Follow with [**Organize**](docs/usage.md#organize) when you want expert reading reports in Chinese and English. This workspace's login is separate from your ordinary Codex CLI / IDE login.

In the terminal, use [`find`, `solve`, `verify`, `organize`, or `run`](docs/usage.md#cli) with the same workspace and configuration. `run` automatically connects the research stages; separate commands let you choose the problem between Find and Solve and request a report after Verify.

- [Installation and usage](docs/usage.md): browser quickstart, terminal workflows, and stop/resume.
- [Backend and model configuration](docs/configuration.md): Codex login, API credentials, providers, models, and budgets.
- [Supervised Solve](docs/solve-teams.md): supervisor, autonomous researchers, proof board, time budget and recovery.
- [Resource requirements](docs/resources.md): RAM, disk and CPU planning, measured Lean usage, caches, and WSL settings.
- [Architecture and recovery](docs/architecture.md): persistent sessions, saved state, and separate reviews.
- [Validation methods and scope](docs/local-validation.md): how to check the system and what those checks establish.
- [Legacy structured protocol](docs/protocol.md): compatibility with old checkpoints and offline demos.
