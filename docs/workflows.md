# Workflows

English | [简体中文](workflows.cn.md) · [Overview](../README.md)

Four workflows, one rule: **each stage starts from a frozen, hashed copy of what the stage
before produced, and reports only what it established itself.**

| Workflow | Who | Input | Output | Establishes |
| --- | --- | --- | --- | --- |
| [Find](#find) | 1 assistant | selection criteria | shortlist with checked sources | nothing about truth; a status claim with its evidence gaps |
| [Solve](#solve) | supervisor + N seats | a problem | candidate proofs, a proof board | `TEAM_ACCEPTED` at most |
| [Formalize](#formalize) | supervisor + M seats | a problem, usually with a proof | Lean sources and a check receipt | `KERNEL_CHECKED` for the formal statement |
| [Organize](#organize) | 1 assistant | a Solve or Formalize run | zh + en manuscript | nothing new; it reports the levels above |

## Solve

*Reasoning and collaborative solving.* A team works on one registered problem.

**Roles.** Each seat is an autonomous researcher with its own conversation, workspace and
native tools. The supervisor does not assign routes: it offers ideas, reviews evidence and
synthesizes. Researchers choose and declare their own directions, and may accept, adapt or
ignore a suggestion.

**The proof board.** Researchers publish results, questions, failed routes, objections and
retractions as immutable messages. A theorem message carries its exact statement,
assumptions, numbered proof steps with premises, and the board entries it depends on. From
these the controller computes each entry's standing:

- an **objection** or a **retraction** marks the target and everything that depends on it
  as *needs recheck*;
- the supervisor's review of an exact content hash makes it *accepted*, *needs work* or
  *rejected*; a theorem with open obligations cannot be accepted;
- archiving hides an entry from default discovery without deleting any evidence.

**The loop.** A researcher's return (progress, a candidate proof, or a stop) is a *signal*,
not the end of the task. The supervisor reviews when a complete claim arrives, when the board
has new theorems, and at a regular interval. The controller, not the supervisor, enforces
that:

- every complete claim is reviewed before more work is assigned (with `--full-budget`, where an
  acceptance does not end the run, idle seats go on meanwhile; the claim is still reviewed);
- a review names the exact candidate version (SHA-256) it read;
- only a candidate that itself claims full scope with no remaining obligations can be
  accepted, and only when every board theorem it relies on is accepted and unchallenged;
- an acceptance is withdrawn automatically if a later objection hits its sources.

Every submission stays on record with the seat that made it and its own review. When several
complete proofs are accepted, the most recently submitted of them is the run's *accepted
version*, the default input of Formalize and Organize (`formalize --candidate` picks another).

**Supervision deadline.** Each supervision call has its own deadline
(`supervisor_timeout_seconds`). If it is reached before a checkpoint comes back, the supervisor
is asked once more in the same conversation; a second miss in a row pauses the run.

**Time.** The time budget closes *admission of new attempts*. Running attempts finish and are
reviewed, then the supervisor writes the closing summary. With `--full-budget`, research
continues after an accepted proof (independent derivations, boundary cases) until then.

**What it establishes.** `TEAM_ACCEPTED`: another model session read the exact proof and
found no gap. That is useful and fallible. It is not a formal proof, and says nothing about
novelty. A result that matters should go on to Formalize.

## Formalize

*Autoformalization.* A team writes the result in Lean 4. **The controller, not an agent,
decides whether the Lean is correct.**

**Input.** One of: the accepted (else latest) proof of a Solve run, frozen and identified by
its hash; a problem with a proof you supply; or a bare statement, in which case the team
must find the proof too. `matharcs add --formal-target "<Lean proposition>"` pins the exact
proposition to prove, which settles statement faithfulness yourself, in advance.

**What formalizers are asked to do.**

1. *Statement first.* Write the main theorem and keep it fixed. Never strengthen a hypothesis
   or weaken the conclusion to make a proof go through; never add a hypothesis that makes the
   statement vacuous.
2. *Record the correspondence* for six facets — definitions, assumptions, quantifiers,
   domain, boundary cases, conclusion — each marked `MATCHED`, `DIFFERENT` or `UNRESOLVED`.
3. *Prove it* with no `sorry`, `admit`, new axioms, `native_decide` or unsafe code.
4. *Submit* the list of files, the module root and the names of the main theorems. Partial
   formalizations are welcome and are checked the same way.

Formalizing is also an audit of the informal proof: a step that cannot be formalized as
written is reported as a finding, not papered over.

**The controller's check** runs on the exact bytes of every submission:

1. **Freeze.** The listed files are read once (no symlinks, ≤ 20 files, ≤ 2 MB) into the
   checkpoint. These bytes are what is checked, reviewed, downloaded and later written up.
2. **Compile in a sandbox.** Bubblewrap, no network, read-only toolchain and libraries, one
   thread, and limits on time, memory, address space and output size. Files compile in the
   submitted order; only the expected `.olean` outputs move on.
3. **Replay with the kernel checker** (`leanchecker`) for every module.
4. **Inspect.** A small Lean program owned by the controller loads the modules as data and,
   for each named theorem, confirms it is a theorem defined in a submitted module and reports
   its **elaborated type** and the **axioms it depends on**.
5. **Decide.** The receipt is `KERNEL_REPLAYED` only if every step succeeded and the axioms
   are within `propext`, `Classical.choice`, `Quot.sound`. A `sorry` appears here as
   `sorryAx`, `native_decide` as `Lean.ofReduceBool`, a declared axiom by its name.

A failed check goes back to the formalizer that wrote it, with the failing step's compiler
output, on its next turn. The supervisor **cannot accept** a submission whose check did not
pass; the controller refuses the review. A check belongs to the attempt that submitted it:
it finishes within `formalize.lean.timeout_seconds` even when the run's time budget has ended.

**What the kernel check does not show** is that the Lean statement says what the problem
says. That is the supervisor's job here: comparing the *elaborated type the kernel reported*
(not the formalizer's description) with the original problem — vacuous hypotheses, weakened
conclusions, quantifier order, restricted domains, truncated natural-number subtraction,
coercions, local definitions that differ from the standard notion. Its acceptance is a
model's opinion. The last rung is yours: read the Lean statement.

**Outcomes** are worded by the controller: kernel-checked with the statement accepted;
partial (some declarations checked, the target not); nothing checked; or, only with
`formalize.lean.required: false`, a draft accepted **without** a kernel check, labelled
unverified everywhere.

**Setting up.** The check needs `lean` and `leanchecker` (a Lean 4 toolchain, for example
through elan), `bwrap` and `prlimit` on `PATH`. By default a Formalize task refuses to start
without them. For anything beyond Lean's core library, build Mathlib once and point the
check at the built libraries:

```yaml
formalize:
  lean:
    library_paths:            # relative to the workspace or absolute; typically
      - mathlib4/.lake/build/lib/lean
      - mathlib4/.lake/packages/batteries/.lake/build/lib/lean
      # ... one entry per dependency of Mathlib
```

Nothing is built or downloaded by the check, and these libraries are trusted. Formalizers are
told the same command and search path, so their own builds match the controller's. Importing
Mathlib needs several GB of RAM per process; see [Configuration](configuration.md#lean-and-memory).

## Seat windows

In a Solve or Formalize run, **Team & board → Open window** shows one seat, or the supervisor,
in its own browser tab, much as if you were running Codex yourself:

- its **workspace** as a read-only file tree and viewer (a symbolic link is named, never followed);
- its **turns** as they happen: the controller's prompt, reasoning summaries, commands and their
  output, file changes, searches and messages, streamed while a turn runs;
- a **message box**. While a Codex seat works, your message joins the running turn after its
  current step (Codex's own steering; nothing is interrupted). A Responses API seat receives it
  with its next tool results. An idle seat finds it in the prompt of its next turn. If the run
  is not running, the message waits until it is resumed.

Every message is recorded with the turn that received it and how. A run whose agents received
any says so beside its outcome, in its record and in the evidence statement of any manuscript
written from it: its results were not produced without human input. A message never raises an
evidence level.

## Find

An assistant searches problem lists and the literature and returns a ranked shortlist. For
each problem it must quote the original statement and its status evidence with a URL, a
locator and a short verbatim excerpt.

The controller then **fetches each cited source itself** (bounded in count, time and size;
PDFs are parsed in an isolated process) and checks that the excerpt really occurs there.
`OPEN` is kept only when the evidence supports it; otherwise the status becomes `UNKNOWN`
and the gaps are listed. Statement risks — ambiguous quantifiers, a chosen sub-case,
conflicting versions — are disclosed per problem.

The fetch refuses private and local addresses. Behind a proxy whose DNS answers every public
name with a placeholder (*fake-IP*, `198.18.0.0/15`), sources are fetched only through that
proxy: set `HTTPS_PROXY` or `.matharcs/network.json`, or every citation stays unchecked.

Find never starts solving. You choose a problem; its frozen dossier (sources, notes,
calculations) goes to the Solve team, bound to the problem's fingerprint.

## Organize

An assistant, in a fresh session with no access to the research conversations, writes a
paper-style manuscript in Chinese and in English from a **frozen dossier**: the problem, every
submitted version, the supervisor's reviews, Lean sources with their receipts, saved answers
and notes. For a Formalize run the linked Solve run is included.

Every manuscript opens with an **evidence statement generated by the controller** — the
level of each result, each Lean check with its toolchain and axioms — which the writing
agent cannot edit or omit. Outputs: Markdown and PDF per language, an optional LaTeX version
the assistant saves under `paper/`, a materials bundle with a hash manifest, a reader's
`START_HERE`, and a redacted text bundle for public sharing.

Writing raises no evidence level and repairs no proof: a possible repair is described as a
proposal for a new Solve task.

## Running experiments

A run is an experiment record: frozen inputs, the pinned team, budgets, every event, usage
per agent (`metrics.json`) and an outcome sentence that the controller writes from the
evidence. To compare configurations, change one thing at a time:

```bash
matharcs solve --problem P --agents codex-a                 --budget-time 1h
matharcs solve --problem P --agents codex-a,codex-a,codex-a --budget-time 1h
python scripts/compare_teams.py --problem P --team codex-a --team codex-a,codex-a --minutes 60
```

Counts and timings are observations, not a score of mathematical ability.
