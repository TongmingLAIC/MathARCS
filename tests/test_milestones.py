import json

import pytest
from agents import pooled

from matharcs.config import Config
from matharcs.models import Phase, Problem, Workflow
from matharcs.runtime.milestones import (
    OUTCOME,
    answer_milestone,
    read_milestone,
    validate_milestone,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.runtime.workspace import NativeWorkspace


@pytest.fixture
def prepared(store):
    engine = Orchestrator(store)
    run = engine.create(pooled(Config()), workflow=Workflow.FIND)
    workspace = NativeWorkspace(store)
    workspace.prepare(run, Config())
    data = {"run_id": run.id, "task_id": run.task_id, "kind": "progress", "summary": "A lemma"}
    return run, workspace.path(run), data


def fenced(data):
    return "Ordinary mathematical answer\n```matharcs\n" + json.dumps(data) + "\n```\n"


def test_invalid_submission_file_cannot_be_overridden_by_answer(prepared):
    run, workspace, data = prepared
    (workspace / "submissions" / f"{run.task_id}.json").write_text(
        json.dumps(data | {"task_id": "stale"})
    )
    with pytest.raises(ValueError, match="Stale"):
        read_milestone(run, workspace, fenced(data))


def test_answer_fallback_is_explicit_and_validates_identity(prepared):
    run, workspace, data = prepared
    assert read_milestone(run, workspace, fenced(data))["summary"] == "A lemma"
    with pytest.raises(ValueError, match="Stale"):
        read_milestone(run, workspace, fenced(data | {"run_id": "other"}))
    with pytest.raises(ValueError, match="Missing milestone"):
        read_milestone(run, workspace, json.dumps(data))
    with pytest.raises(ValueError, match="at most one"):
        answer_milestone(run, fenced(data) + fenced(data))


def test_chat_milestone_size_limit_does_not_truncate_proofs(prepared):
    run, _, data = prepared
    run.mode = "chat"
    with pytest.raises(ValueError, match="exceeds 2 MB"):
        answer_milestone(run, fenced(data | {"summary": "x" * 2_000_001}))


@pytest.mark.parametrize("phase", list(OUTCOME))
def test_each_workflow_registers_progress_stop_and_only_its_own_outcome(prepared, phase):
    run, _, data = prepared
    problem = Problem(id="identity", title="Identity", statement="For every natural n, n + 0 = n.")
    # A worker or assistant of this phase; only Find has no registered problem yet.
    turn = run.model_copy(update={"phase": phase, "problem": None if phase == Phase.FIND else problem})
    item = problem.model_dump(mode="json")
    outcomes = {
        "selection": {"problem": item, "shortlist": [item]},
        "candidate": {"candidate": {"claim": problem.statement, "proof": "By definition."}},
        "formalization": {"formalization": {
            "statement": "theorem t (n : Nat) : n + 0 = n", "files": ["formal/Main.lean"],
            "declarations": ["t"]}},
        "organization": {"report_markdowns": {"zh": "# 稿", "en": "# Draft"}},
    }
    assert set(outcomes) == set(OUTCOME.values())
    for kind in ("progress", "stop"):
        assert validate_milestone(turn, data | {"kind": kind}).kind == kind
    for kind, payload in outcomes.items():
        if kind == OUTCOME[phase]:
            assert validate_milestone(turn, data | {"kind": kind} | payload).kind == kind
        else:
            with pytest.raises(ValueError, match="registers one of"):
                validate_milestone(turn, data | {"kind": kind} | payload)
    # A payload always belongs to its own kind; it cannot ride along on another milestone.
    with pytest.raises(ValueError, match="Only an organization milestone"):
        validate_milestone(turn, data | outcomes["organization"])
    # Kinds of removed workflows are not milestones at all.
    with pytest.raises(ValueError):
        validate_milestone(turn, data | {"kind": "review"})


def test_registered_problem_cannot_be_replaced_by_a_milestone(prepared):
    run, _, data = prepared
    problem = Problem(id="identity", title="Identity", statement="For every natural n, n + 0 = n.")
    turn = run.model_copy(update={"phase": Phase.SOLVE, "problem": problem})
    result = {"kind": "candidate", "candidate": {"claim": "An easier claim", "proof": "Immediate."}}
    assert validate_milestone(turn, data | result | {"problem": problem.model_dump(mode="json")}).candidate
    easier = problem.model_copy(update={"statement": "For n = 0, n + 0 = n."})
    with pytest.raises(ValueError, match="must not be changed"):
        validate_milestone(turn, data | result | {"problem": easier.model_dump(mode="json")})
    with pytest.raises(ValueError, match="precise problem must be registered"):
        validate_milestone(turn.model_copy(update={"problem": None}), data | result)


@pytest.mark.parametrize("opening", ["```matharcs JSON", "```matharcs json", "```matharcs  "])
def test_a_block_opened_with_words_after_its_label_is_still_that_block(prepared, opening):
    # The prompt asks for "a fenced ```matharcs JSON block"; models then open it that way.
    run, _, data = prepared
    text = f"Answer\n{opening}\n" + json.dumps(data) + "\n```\n"
    assert answer_milestone(run, text)["summary"] == "A lemma"
    other = "Answer\n```matharcs-draft\n" + json.dumps(data) + "\n```\n"
    assert answer_milestone(run, other) is None  # another label is not this block
