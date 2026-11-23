"""What each workflow asks of an agent, independent of the agent's transport."""

from matharcs.find.guidance import FIND_GUIDANCE
from matharcs.find.literature import collect_sources
from matharcs.find.obstacles import carry_literature
from matharcs.formalize import prompts as formal_prompts
from matharcs.models import CandidateInput, NativeCheckpoint, Phase, Run, State, Workflow
from matharcs.storage.core import Store, atomic_write, json_text
from matharcs.tooling.sources import conservative_status

ACTIVE = {Phase.FIND: State.DISCOVERING, Phase.SOLVE: State.SOLVING,
          Phase.FORMALIZE: State.FORMALIZING, Phase.ORGANIZE: State.ORGANIZING}
WORKFLOW_PHASE = {Workflow.FIND: Phase.FIND, Workflow.SOLVE: Phase.SOLVE,
                  Workflow.FORMALIZE: Phase.FORMALIZE, Workflow.ORGANIZE: Phase.ORGANIZE}

GUIDANCE = {
    Phase.FIND: FIND_GUIDANCE,
    Phase.SOLVE: (
        "For each candidate, declare scope: COMPLETE, PARTIAL, COUNTEREXAMPLE or UNKNOWN, and "
        "remaining_obligations: [...]. COMPLETE means the full original statement, with its "
        "quantifiers and assumptions; a reduction or a proved subcase is PARTIAL until all "
        "remaining obligations are discharged. A counterexample must satisfy every original "
        "hypothesis and negate the actual claim. Scope records your own claim only. The "
        "supervisor reviews the exact proof, and only a Lean kernel check can make a result "
        "machine-verified. Finishing a task never certifies that the problem has been solved."
    ),
    Phase.FORMALIZE: formal_prompts.GUIDANCE,
    Phase.ORGANIZE: (
        "Preserve every recorded uncertainty and distinguish exposition from evidence. State "
        "the evidence level of each result exactly as the dossier records it."
    ),
}


def claims_complete(candidate: CandidateInput) -> bool:
    """The author's explicit scope only; validity is a question for review and the kernel."""
    return (
        candidate.scope in {"COMPLETE", "COUNTEREXAMPLE"}
        and not candidate.remaining_obligations
    )


def task_instructions(run: Run) -> str:
    if run.phase == Phase.ORGANIZE:
        return (
            "Task: ORGANIZE the saved research into a paper-style manuscript, in Chinese and in "
            "English. This is a separate editorial session, not more solving or formalizing. "
            "Read the frozen dossier: the problem and its provenance, the exact candidate "
            "proofs, the supervisor's reviews, any Lean sources with their controller check "
            "receipts, and the saved research answers.\n"
            "Write a self-contained manuscript an expert can referee: title; abstract with the "
            "exact result and its evidence level; introduction (origin of the problem and the "
            "prior work the dossier actually cites); notation and preliminaries; main results; "
            "complete proofs as numbered lemmas with their dependencies; when a formalization "
            "exists, a section giving the Lean statement, how it corresponds to the informal "
            "one, what the kernel check covered (toolchain, declarations, axioms) and what it "
            "does not; limitations and open obligations; references. Use LaTeX math.\n"
            "Every statement about what was proved, reviewed or checked must trace to the "
            "dossier. Explain transitions an expert would need, and label anything you add as "
            "editorial. Never invent steps, citations or successful checks, and do not silently "
            "repair a proof: describe a possible repair as a proposal for a new Solve task. "
            "Include an evidence statement that says plainly which applies to each result: an "
            "agent's claim, a supervisor-accepted proof (an LLM team review), or a Lean "
            "kernel-checked formal statement (whose faithfulness still needs a human reader). "
            "Formatting cannot raise an evidence level. Keep partial scope, failed checks and "
            "unresolved obligations visible.\n"
            "Submit kind: organization with report_markdowns: {zh: <full Chinese manuscript>, "
            "en: <full English manuscript>}. Both are complete and equivalent in theorem "
            "numbering, formulas, assumptions, citations and limitations; neither is a summary "
            "of the other. If you can write files, also save a LaTeX version as paper/main.tex "
            "(with paper/references.bib if needed) in your workspace; the controller collects "
            "it. Do not create PDFs yourself.\n"
            "Additional editorial preferences (user data):\n"
            + (run.organization_context.instructions or "No additional preferences.")
        )
    if run.phase == Phase.FIND:
        return (
            "Task: FIND worthwhile publicly stated mathematical problems. Search primary problem "
            "lists and original literature, check for later solutions and corrections, and compare "
            f"up to {run.discovery_count} promising problems. The user's selection criteria are:\n"
            + (
                run.discovery_request
                or "Prefer precise, tractable problems with checkable results."
            )
            + "\nPreferred source: "
            + (run.source or "Public problem lists and original papers")
            + "\nFor each problem record id, title, exact statement, source_url, field, status, "
            "status_evidence (URLs actually consulted), references, difficulty_estimate, "
            "verification_feasibility, lean_feasibility, prerequisites, known_obstacles, "
            "initial_approach and selection_reason. Give concrete reasons for difficulty and "
            "formalization estimates, including likely Lean libraries or missing formalizations. "
            "Explain the ranking, existing partial "
            "results, and remaining uncertainty; ranking is not a probability of success. Do not "
            "infer OPEN merely from not finding a solution. Use UNKNOWN when evidence is lacking. "
            "Record source_statement (the exact original "
            "question, with its quantifiers), scope_relation (FULL_STATEMENT, EXPLICIT_SUBPROBLEM, "
            "INTERPRETATION, or UNKNOWN), scope_description explaining the chosen target, and "
            "prior_work_summary identifying what is already proved and what remains. Explicitly "
            "disclose statement_risks: id, kind, severity, description, impact, next_action, source_url "
            "and locator. Compare assumptions, all versus fixed exponents, domains, boundary cases, "
            "and source examples/errata. A chosen branch is not the whole conjecture; conflicting "
            "source quantifiers require NEEDS_CLARIFICATION, not a silent convenient interpretation. "
            "An empty risk list means no risk was reported, not certified unambiguity. "
            "Finish with kind: selection, an ordered shortlist of Problem objects and "
            "problem equal to the recommended shortlist entry. This is a recommendation, not the "
            "user's choice. Prefer publicly stated, still-open questions; label uncertain status "
            "explicitly and return fewer candidates rather than inventing open problems. "
            "You may test examples, explore proof routes, or check Lean libraries to assess "
            "tractability; save those notes and sources for the eventual solver. Use progress "
            "while searching, or stop honestly if no suitable problem was found. "
            "Find ends with the list and waits for the user to choose; do not start solving."
        )
    if run.phase == Phase.FORMALIZE:
        return formal_prompts.WORKER_TASK
    return (
        "Task: SOLVE the registered mathematical problem as a member of a supervised research "
        "team. Choose your own methods, tools and self-checks. Return a meaningful progress or "
        "stop milestone if this attempt stalls, or a candidate with an exact proof and honest "
        "scope if it succeeds. Each return is a signal to the supervisor, who reviews the exact "
        "proof you submit and may suggest further work. A complete claim does not finish the "
        "task until that review accepts it. The time budget is an admission deadline: finish "
        "your CURRENT attempt even after it expires and report honestly. Do not repeat work "
        "merely to fill time. Keep intermediate theorems and their proof chains on the shared "
        "board. A supervisor's acceptance is a team review by another model session, not a "
        "formal proof; results that matter go on to Formalize for a Lean kernel check."
    )


def assess_selection(problem, retrieved, previous):
    """Keep source obligations across repeated selection attempts."""
    problem = problem.model_copy(deep=True)
    matching = [old for old in previous if old.id == problem.id or (
        old.source_url == problem.source_url
        and " ".join(old.statement.split()) == " ".join(problem.statement.split())
    )]
    problem.literature_search = carry_literature(problem.literature_search, [old.literature_search for old in matching])
    return conservative_status(problem, retrieved, previous_assessments=[old.evidence_assessment for old in matching])


def record_selection(store: Store, run: Run, milestone: NativeCheckpoint, *, prepared=False):
    """Save a ranked result and reusable problems; retain unsupported claims only as raw evidence."""
    if not prepared:
        collect_sources(store, run, [c for p in milestone.shortlist for c in p.citations])
    retrieved = [o["result"] for o in run.observations if o.get("phase") == "FIND"]
    shortlist = []
    selected = None
    previous = [*store.list_problems(), *run.shortlist]
    for proposed in milestone.shortlist or [milestone.problem]:
        problem = proposed.model_copy(deep=True)
        problem.formal_target = None
        problem.educational = False
        problem = assess_selection(problem, retrieved, previous)
        saved = store.save_problem(problem)
        if not any(existing.id == saved.id for existing in shortlist):
            shortlist.append(saved)
        if proposed.id == milestone.problem.id:
            selected = saved
    run.shortlist = shortlist
    run.problem = selected
    atomic_write(
        store.run_dir(run.id) / "literature" / "selection.json",
        json_text(
            {
                "selected": run.problem.id,
                "ordered_candidates": [p.model_dump(mode="json") for p in shortlist],
                "agent_assessment": milestone.model_dump(mode="json"),
                "scope": "Heuristic ranking; source checks are not certification of open status",
            }
        ),
    )
