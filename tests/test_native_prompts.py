"""What each agent is told: the task, its one milestone outcome and the evidence limits."""

import pytest
from agents import pooled

from matharcs.config import Config
from matharcs.models import CandidateInput, NativeCheckpoint, Phase, Problem, Workflow, digest
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.runtime.prompts import build_native_prompt, milestone_schema

TASK = "task-0123456789ab"


def problem(**fields):
    return Problem(id="odd-sum", title="Sum of the first n odd integers",
                   statement="For every integer n ≥ 0, ∑_{k=1}^n (2k−1) = n².", **fields)


def flat(text):
    """Prompt prose without its line wrapping."""
    return " ".join(text.split())


def turn(store, workflow, mode="codex", **options):
    """The run a single assistant, or one team worker, sees at the start of a turn."""
    config = Config()
    config.formalize.lean.required = False  # Prompts are built here; nothing is checked.
    run = Orchestrator(store).create(
        pooled(config), None if workflow == Workflow.FIND else options.pop("problem", problem()),
        workflow=workflow, **options)
    return run.model_copy(update={"task_id": TASK, "mode": mode})


def saved_result(store):
    """A Solve task with one submitted result, ready to be written up."""
    engine = Orchestrator(store)
    source = engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE)
    engine._candidate(source, CandidateInput(claim=source.problem.statement, proof="By induction on n."))
    store.save(source, "fixture_result")
    return engine, source


def test_find_prompt_carries_the_criteria_and_ends_with_a_shortlist_not_a_solution(store):
    run = turn(store, Workflow.FIND, discovery_request="Additive combinatorics, tractable",
               discovery_count=3, source="https://example.org/problem-list")
    prompt = build_native_prompt(run, 120)
    assert f"run_id: {run.id}\ntask_id: {TASK}" in prompt
    assert "Task: FIND worthwhile publicly stated mathematical problems" in prompt
    assert "up to 3 promising problems" in prompt and "Additive combinatorics, tractable" in prompt
    assert "Preferred source: https://example.org/problem-list" in prompt
    assert "choose progress, selection or stop" in prompt
    assert "waits for the user to choose; do not start solving" in prompt
    assert "Do not infer OPEN merely from not finding a solution" in prompt
    assert "about 120 active seconds" in prompt
    # No problem is registered yet, and nothing here asks for a proof.
    assert "Research objective (user-provided)" not in prompt and '"candidate"' not in prompt
    assert f"submissions/{TASK}.json" in prompt and '"kind": "progress"' in prompt


@pytest.mark.parametrize("workflow", [Workflow.SOLVE, Workflow.FORMALIZE])
@pytest.mark.parametrize("mode", ["codex", "chat"])
def test_team_worker_prompt_states_the_supervised_task_and_its_own_feedback(store, workflow, mode):
    run = turn(store, workflow, mode)
    first = build_native_prompt(run, 90)
    assert f"run_id: {run.id}\ntask_id: {TASK}" in first
    assert "Research objective (user-provided):" in first and run.problem.statement in first
    assert "The problem is already registered. Omit problem (or set it to null) in milestones." in first
    assert "Each return is a signal to the supervisor" in first
    assert "finish your CURRENT attempt even after it expires" in first
    assert "Continue the existing work" not in first and "Additional user direction" not in first
    if workflow == Workflow.SOLVE:
        assert "Task: SOLVE the registered mathematical problem as a member of a supervised research team" in first
        assert "A complete claim does not finish the task until that review accepts it" in first
        assert "choose progress, candidate, or stop" in first
        assert "only a Lean kernel check can make a result machine-verified" in first
    else:
        assert "Task: FORMALIZE the registered mathematical result in Lean 4" in first
        assert "choose progress, formalization or stop" in first
        assert "The controller does not trust your build" in first
        assert "Never strengthen a hypothesis or weaken the conclusion to make a proof go through" in flat(first)
    if mode == "codex":
        assert f"submissions/{TASK}.json" in first and "milestone.schema.json" in first
    else:
        assert "append one ```matharcs JSON block" in first and "Milestone schema:" in first

    # A later turn of the same conversation: direction, saved history and a rejected milestone.
    native = run.native.model_copy(update={
        "steering": "Check the n = 0 boundary first.",
        "history": [{"task_id": "task-earlier", "worker_id": "primary", "answer": "tasks/task-earlier/a/answer.md"}],
        "checkpoint_error": "Stale milestone: run_id and task_id must match the current turn",
    })
    later = build_native_prompt(run.model_copy(update={"native": native}), 30)
    assert "Additional user direction:\nCheck the n = 0 boundary first." in later
    assert "Continue the existing work, using the same conversation and saved notes." in later
    assert "research-history/" in later and "about 30 active seconds" in later
    assert "its milestone needs correction: Stale milestone" in later
    assert "submit a corrected milestone when ready" in later


def test_formalize_prompt_pins_a_user_supplied_lean_target(store):
    target = "theorem odd_sum (n : Nat) : (Finset.range n).sum (fun k => 2 * k + 1) = n ^ 2"
    pinned = build_native_prompt(turn(store, Workflow.FORMALIZE, problem=problem(formal_target=target)), 60)
    assert "The user pinned this Lean target. Your main theorem must state exactly this" in pinned
    assert target in pinned
    assert "The user pinned this Lean target" not in build_native_prompt(turn(store, Workflow.FORMALIZE), 60)
    # A pinned target is a formalization matter; a Solve worker is not held to it.
    solving = build_native_prompt(turn(store, Workflow.SOLVE, problem=problem(formal_target=target)), 60)
    assert "The user pinned this Lean target" not in solving


def test_organize_requires_two_complete_manuscripts_with_identical_evidence_limits(store):
    engine, source = saved_result(store)
    run = engine.organize(pooled(Config()), source.id, language="en", instructions="Emphasize the boundary case.")
    prompt = build_native_prompt(run.model_copy(update={"task_id": TASK}), 120)
    assert "Task: ORGANIZE the saved research into a paper-style manuscript, in Chinese and in English" in prompt
    assert "Both are complete and equivalent in theorem numbering, formulas, assumptions, citations and limitations" in prompt
    assert "neither is a summary of the other" in prompt
    assert '"report_markdowns"' in prompt and '"zh"' in prompt and '"en"' in prompt
    assert '"kind": "organization"' in prompt
    assert "Formatting cannot raise an evidence level" in prompt
    assert "Never invent steps, citations or successful checks" in prompt
    assert "do not silently repair a proof" in prompt
    assert "Do not create PDFs yourself" in prompt
    assert "isolated from the research sessions" in prompt
    assert "Additional editorial preferences (user data):\nEmphasize the boundary case." in prompt
    # Both languages are always produced; the chosen one is only the primary document.
    assert run.organization_context.language == "en"
    assert run.organization_context.report_languages == ["zh", "en"]
    assert '"report_markdown":' not in prompt
    # This is an editorial session, not more solving.
    assert "Research objective (user-provided)" not in prompt and "choose progress, candidate" not in prompt


@pytest.mark.parametrize("mode", ["codex", "chat"])
def test_organize_distinguishes_statement_receipt_hash_from_full_problem_fingerprint(store, mode):
    engine, source = saved_result(store)
    run = engine.organize(pooled(Config()), source.id)
    run.mode = mode
    statement_hash = digest(run.problem.statement)
    record_hash = run.organization_context.problem_sha256
    assert statement_hash != record_hash
    prompt = build_native_prompt(run, 120)
    assert f"hashes the UTF-8 Problem.statement text ({statement_hash} for this problem)" in prompt
    assert f"hashes the full canonical Problem record ({record_hash})" in prompt
    assert "Compare each hash only within its own domain" in prompt
    assert "it does not certify mathematical correspondence" in prompt


@pytest.mark.parametrize("workflow", [Workflow.FIND, Workflow.SOLVE, Workflow.FORMALIZE])
@pytest.mark.parametrize("mode", ["codex", "chat"])
def test_research_prompts_keep_editorial_reports_out_of_milestones(store, workflow, mode):
    run = turn(store, workflow, mode)
    prompt = build_native_prompt(run, 120)
    outcome = {Workflow.FIND: "selection", Workflow.SOLVE: "candidate", Workflow.FORMALIZE: "formalization"}[workflow]
    assert f"choose progress, {outcome}" in prompt and "organization" not in prompt.split("Example:")[0]
    example = prompt.split("Example:")[1].split("Milestone schema:")[0]
    assert '"kind": "progress"' in example and "report_markdowns" not in example
    if mode == "chat":
        # A hosted agent has no schema file; the rule travels with the inline schema.
        assert "Valid only for kind=organization; omit for every other kind" in prompt
    else:
        assert "report_markdowns" not in prompt and "milestone.schema.json" in prompt
    # The controller enforces it either way: a manuscript cannot ride on a research milestone.
    with pytest.raises(ValueError, match="Only an organization milestone"):
        NativeCheckpoint(run_id=run.id, task_id=TASK, kind="progress",
                         report_markdowns={"zh": "# 稿", "en": "# Draft"})
    assert run.phase in {Phase.FIND, Phase.SOLVE, Phase.FORMALIZE}


def test_shared_milestone_schema_documents_organization_only_report_fields():
    properties = milestone_schema()["properties"]
    description = properties["report_markdowns"]["description"]
    assert "Valid only for kind=organization" in description
    assert "omit for every other kind" in description
    assert "Complete Chinese and English manuscripts" in description
    assert "Valid only for kind=formalization" in properties["formalization"]["description"]
    # Outcome kinds of removed workflows are gone from the contract.
    assert "report_markdown" not in properties and "review" not in properties
    assert set(properties["kind"]["enum"]) == {
        "progress", "selection", "candidate", "formalization", "organization", "stop"}
