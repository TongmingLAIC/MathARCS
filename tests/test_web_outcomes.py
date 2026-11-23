"""Display what a run established one evidence rung at a time, never an inferred verdict."""

import pytest
from agents import FAILING, LEAN, PASSING

from matharcs.config import Config
from matharcs.formalize.lean import submission_hash
from matharcs.models import (
    Candidate,
    FormalFile,
    FormalSubmission,
    Level,
    OrganizationContext,
    Problem,
    Run,
    State,
    Workflow,
    digest,
)
from matharcs.organize import workflow as organization
from matharcs.web.outcomes import CLAIM_LIMIT, research_outcome
from matharcs.web.service import WebService


def candidate(scope="UNKNOWN", claim="A mathematical candidate.", number=1, **kwargs):
    return Candidate(id=f"candidate-{number:012x}", sha256=digest(claim + "\nProof"),
                     source_iteration=1, claim=claim, proof="Proof", scope=scope, **kwargs)


def formalization(receipt, number=1, scope="COMPLETE", bound=True, **kwargs):
    """A frozen Lean submission; a receipt is issued for exactly these bytes unless ``bound`` is False."""
    source = FormalFile(path="formal/Main.lean", size=len(LEAN), sha256=digest(LEAN), content=LEAN)
    submission = FormalSubmission(
        statement="theorem add_zero' (n : Nat) : n + 0 = n", files=[source], module_root="formal",
        declarations=["add_zero'"])
    if receipt is not None:
        submission.receipt = {**receipt, "submission_sha256": submission_hash(submission) if bound else "0" * 64}
    return candidate(scope, submission.statement, number, formal=submission, **kwargs)


def run_with(*items, workflow=Workflow.SOLVE, accepted=None, reviews=(), **kwargs):
    run = Run(id="run-123456789abc", mode="codex", workflow=workflow, candidates=list(items),
              config=Config().model_dump(mode="json"), **kwargs)
    campaign = run.native.solve_team.campaign
    campaign.accepted_candidate_id = accepted.id if accepted else None
    campaign.candidate_reviews = list(reviews)
    return run


def review(item, verdict="accepted", coverage="full", **kwargs):
    return {"candidate_id": item.id, "candidate_sha256": item.sha256, "verdict": verdict,
            "original_problem_coverage": coverage, "rationale": "Assessment",
            "checks": [], "remaining_obligations": [], **kwargs}


def ladder(shown):
    return {step["step"]: step["reached"] for step in shown["ladder"]}


@pytest.mark.parametrize("scope", ["COMPLETE", "COUNTEREXAMPLE"])
def test_explicit_complete_claim_is_not_downgraded_by_review(scope):
    item = candidate(scope)
    run = run_with(item, state=State.COMPLETED, reviews=[review(
        item, "needs_work", "different", remaining_obligations=["Missing lemma"])])
    shown = research_outcome(run)
    # The author's own scope and the supervisor's opinion are reported side by side.
    assert shown["candidate"]["scope"] == scope
    assert shown["candidate"]["level"] == "CLAIMED"
    assert shown["candidate"]["review"] == {"verdict": "needs_work", "coverage": "different"}
    assert shown["accepted"] is False
    assert ladder(shown) == {"claimed": True, "team_accepted": False, "kernel_checked": False}


def test_partial_claim_stays_partial_even_when_review_and_level_support_it():
    item = candidate("PARTIAL", level=Level.TEAM_ACCEPTED)
    shown = research_outcome(run_with(item, state=State.COMPLETED, reviews=[review(item)]))
    assert shown["candidate"]["scope"] == "PARTIAL"
    assert shown["candidate"]["review"] == {"verdict": "accepted", "coverage": "full"}
    # Only the campaign's recorded acceptance of this exact version counts, never a label.
    assert shown["accepted"] is False
    assert ladder(shown)["team_accepted"] is False


@pytest.mark.parametrize("claim", [
    "不是部分结论，已经完全解决原问题。",
    "原问题并非未解决。",
    "Not a partial result. We prove the full theorem.",
    "This is not a partial solution.",
    "No partial result is claimed.",
    "We solve the complete original problem.",
    "An open problem asks whether the property holds.",
    "The original problem remains unsolved. We discuss prior work.",
    "该问题存在未解决情形，但本文声称证明完整结论。",
    "A long claim about an existing theorem. Partial result appears later.",
    "We have not proved the original conjecture.",
    "本轮尚未给出证明。",
    "We did not solve the original problem in the first draft.",
    "We provide partial results in the previous draft.",
    "We have not proved the conjecture because it is false; here is a counterexample.",
    "本轮没有给出证明，因为原猜想是错误的；下面给出完整反例。",
    "We provide partial results as lemmas and combine them into a complete proof of the original conjecture.",
    "Partial results: the following lemmas are preparatory.\n\nMain result: we prove the entire original conjecture.",
    "Partial results: finite computations.\n\n" + "Local observations. " * 1000 + "We prove the entire original conjecture.",
    # Wording that an earlier version turned into a label is reported as undeclared too.
    "Partial result, not a proof of the original conjecture.",
    "部分结论：这不是完整证明，也不提供原猜想的反例。",
    "We did not solve the original problem.",
    "本轮未能解决原问题。没有提交证明。",
])
def test_scope_is_never_inferred_from_the_wording_of_a_claim(claim):
    item = candidate(claim=claim, level=Level.CLAIMED)
    run = run_with(item, state=State.COMPLETED, reviews=[review(item, "needs_work", "uncertain")])
    before = run.model_dump()
    shown = research_outcome(run)
    assert shown["candidate"]["scope"] == "UNKNOWN"
    assert shown["accepted"] is False and ladder(shown)["team_accepted"] is False
    assert run.model_dump() == before
    assert item.sha256 == digest(claim + "\nProof")


@pytest.mark.parametrize("scope", ["COMPLETE", "PARTIAL", "COUNTEREXAMPLE"])
@pytest.mark.parametrize("claim", [
    "Partial results: auxiliary lemmas.\n\nWe prove the entire original conjecture.",
    "Partial solution in the initial draft.",
    "We did not solve the original problem.",
])
def test_declared_scope_is_shown_whatever_the_claim_text_says(scope, claim):
    shown = research_outcome(run_with(candidate(scope, claim)))
    assert shown["candidate"]["scope"] == scope
    assert shown["candidate"]["claim"] == claim and shown["candidate"]["claim_truncated"] is False


def test_no_candidate_is_distinct_from_unassessed_scope_and_review():
    empty = research_outcome(run_with(state=State.COMPLETED, stop_reason="Solve concluded without a candidate proof"))
    assert empty["candidate"] is None and empty["accepted"] is False
    assert empty["headline"] == "Solve concluded without a candidate proof"
    assert ladder(empty) == {"claimed": False, "team_accepted": False, "kernel_checked": False}
    shown = research_outcome(run_with(candidate(), state=State.COMPLETED))
    assert shown["candidate"]["scope"] == "UNKNOWN"
    assert shown["candidate"]["kind"] == "informal"
    assert shown["candidate"]["review"] is None and shown["candidate"]["check"] is None
    assert shown["accepted"] is False
    assert ladder(shown) == {"claimed": True, "team_accepted": False, "kernel_checked": False}


def test_accepted_version_is_shown_instead_of_a_later_unreviewed_one():
    accepted = candidate("COMPLETE", "The accepted proof.", 1, level=Level.TEAM_ACCEPTED)
    later = candidate("PARTIAL", "A later partial variant.", 2, remaining_obligations=["Unproved general case"])
    reviews = [review(accepted, "needs_work", "partial"), review(accepted)]
    shown = research_outcome(run_with(accepted, later, accepted=accepted, reviews=reviews, state=State.COMPLETED))
    assert shown["accepted"] is True and shown["candidate"]["id"] == accepted.id
    assert shown["candidate"]["level"] == "TEAM_ACCEPTED"
    # The newest review of that version, not the first one.
    assert shown["candidate"]["review"] == {"verdict": "accepted", "coverage": "full"}
    # A team review is the top of what Solve itself can establish.
    assert ladder(shown) == {"claimed": True, "team_accepted": True, "kernel_checked": False}
    unreviewed = research_outcome(run_with(accepted, later, reviews=reviews))
    assert unreviewed["accepted"] is False and unreviewed["candidate"]["id"] == later.id
    assert unreviewed["candidate"]["scope"] == "PARTIAL" and unreviewed["candidate"]["review"] is None
    assert unreviewed["candidate"]["remaining_obligations"] == ["Unproved general case"]


@pytest.mark.parametrize("receipt,level,accept,expected", [
    (None, Level.CLAIMED, False, {"kernel_checked": False, "statement_reviewed": False}),
    (FAILING, Level.CLAIMED, False, {"kernel_checked": False, "statement_reviewed": False}),
    (PASSING, Level.KERNEL_CHECKED, False, {"kernel_checked": True, "statement_reviewed": False}),
    (PASSING, Level.KERNEL_CHECKED, True, {"kernel_checked": True, "statement_reviewed": True}),
    # An unchecked draft a workspace chose to collect: reviewed, but never machine-checked.
    ({"status": "UNAVAILABLE", "reason": "no lean"}, Level.CLAIMED, True,
     {"kernel_checked": False, "statement_reviewed": True}),
])
def test_formalization_ladder_separates_the_kernel_check_from_the_statement_review(receipt, level, accept, expected):
    item = formalization(receipt, level=level)
    run = run_with(item, workflow=Workflow.FORMALIZE, accepted=item if accept else None,
                   reviews=[review(item)] if accept else [], state=State.COMPLETED)
    before = run.model_dump()
    shown = research_outcome(run)
    assert shown["workflow"] == "formalize" and shown["accepted"] is accept
    # Only a person can confirm what the Lean statement means: that rung is never reached here.
    assert ladder(shown) == {"submitted": True, **expected, "human_confirmed": False}
    check = shown["candidate"]["check"]
    assert shown["candidate"]["kind"] == "formal" and shown["candidate"]["level"] == level.value
    assert check["status"] == (receipt or {}).get("status", "NOT_RUN")
    assert check["passed"] is (level == Level.KERNEL_CHECKED)
    assert check["reason"] == (receipt or {}).get("reason")
    if receipt is PASSING:
        assert check["lean_version"] == PASSING["lean_version"]
        assert check["declarations"] == [{
            "name": "add_zero'", "type": "forall (n : Nat), Eq (HAdd.hAdd n 0) n", "axioms": []}]
    else:
        assert check["declarations"] == []
    assert LEAN not in str(shown)  # Sources are listed and downloaded, never part of a summary.
    assert run.model_dump() == before


def test_passing_receipt_counts_only_for_the_exact_bytes_it_was_issued_for():
    # A receipt copied from another submission, or sources edited after the check, prove nothing.
    foreign = formalization(PASSING, bound=False)
    assert research_outcome(run_with(foreign, workflow=Workflow.FORMALIZE))["candidate"]["check"]["passed"] is False
    edited = formalization(PASSING)
    edited.formal.files[0].content = LEAN + "theorem extra : False := sorry\n"
    shown = research_outcome(run_with(edited, workflow=Workflow.FORMALIZE))
    assert shown["candidate"]["check"]["status"] == "KERNEL_REPLAYED"
    assert shown["candidate"]["check"]["passed"] is False
    assert research_outcome(run_with(formalization(PASSING), workflow=Workflow.FORMALIZE))[
        "candidate"]["check"]["passed"] is True


def test_formalization_without_a_submission_reaches_no_rung():
    shown = research_outcome(run_with(workflow=Workflow.FORMALIZE, state=State.COMPLETED))
    assert shown["candidate"] is None and shown["accepted"] is False
    assert ladder(shown) == {"submitted": False, "kernel_checked": False,
                             "statement_reviewed": False, "human_confirmed": False}


def test_placeholders_and_long_kernel_types_are_reported_within_bounds():
    receipt = {**PASSING, "status": "REJECTED", "reason": "Selected theorems depend on unapproved axioms or placeholders",
               "declarations": [{"name": "main", "type": "T" * 9000, "axioms": ["sorryAx"]}],
               "source_scan": {"placeholders": [{"path": "formal/Main.lean", "token": "sorry", "line": line}
                                                for line in (3, 9)], "truncated": False}}
    shown = research_outcome(run_with(formalization(receipt), workflow=Workflow.FORMALIZE))
    check = shown["candidate"]["check"]
    assert check["status"] == "REJECTED" and check["passed"] is False and check["placeholders"] == 2
    assert check["declarations"] == [{"name": "main", "type": "T" * 4000, "axioms": ["sorryAx"]}]
    assert ladder(shown)["kernel_checked"] is False


def organizing(*items):
    problem = Problem(id="identity", title="Identity", statement="n + 0 = n")
    context = OrganizationContext(
        source_run_id="run-0123456789ab", source_revision=3, source_sha256="0" * 64,
        problem_sha256="1" * 64, captured_at="2026-01-01T00:00:00+00:00")
    return run_with(*items, workflow=Workflow.ORGANIZE, problem=problem, organization_context=context)


def test_organize_reports_a_manuscript_and_never_an_evidence_ladder_of_its_own():
    accepted = candidate("COMPLETE", number=1, level=Level.TEAM_ACCEPTED)
    newest = candidate("PARTIAL", number=2, remaining_obligations=["Unproved general case"])
    run = organizing(accepted, newest)
    run.native.solve_team.campaign.accepted_candidate_id = accepted.id
    shown = research_outcome(run)
    # The copied source results are inputs of the write-up, not results of this task.
    assert shown == {"workflow": "organize", "headline": None, "candidate": None, "accepted": False,
                     "ladder": [], "manuscript": False}
    organization.accept(run, {"zh": "# 恒等式\n\n正文。", "en": "# An identity\n\nBody."})
    run.state, run.stop_reason = State.COMPLETED, "Manuscript organized; the evidence level of each result is unchanged"
    written = research_outcome(run)
    assert written["manuscript"] is True and written["headline"] == run.stop_reason
    assert written["candidate"] is None and written["accepted"] is False and written["ladder"] == []
    assert [item.level for item in run.candidates] == [Level.TEAM_ACCEPTED, Level.CLAIMED]


def test_find_reports_its_shortlist_and_no_candidate():
    problems = [Problem(id=f"choice-{i}", title=f"Choice {i}", statement=f"Statement {i}") for i in (1, 2)]
    run = run_with(workflow=Workflow.FIND, shortlist=problems, state=State.COMPLETED,
                   stop_reason="Discovery complete; choose a problem from the shortlist to solve")
    assert research_outcome(run) == {
        "workflow": "find", "headline": run.stop_reason, "candidate": None, "accepted": False,
        "ladder": [], "shortlist": 2}


def test_summary_projection_is_bounded_without_losing_truncation_information():
    item = candidate("PARTIAL", "x" * 30000, remaining_obligations=["x" * 1000] * 12)
    shown = research_outcome(run_with(item))["candidate"]
    assert CLAIM_LIMIT == 800
    assert len(shown["claim"]) == CLAIM_LIMIT and shown["claim_truncated"]
    assert shown["remaining_obligations_count"] == 12
    assert len(shown["remaining_obligations"]) == 10
    assert all(len(item) == 300 for item in shown["remaining_obligations"])
    short = research_outcome(run_with(candidate("PARTIAL", "x" * CLAIM_LIMIT, remaining_obligations=["y"])))["candidate"]
    assert short["claim_truncated"] is False and short["remaining_obligations"] == ["y"]
    assert short["remaining_obligations_count"] == 1


def test_summary_and_detail_share_read_only_outcomes(tmp_path):
    service = WebService(tmp_path)
    item = candidate("PARTIAL")
    run = run_with(item, state=State.COMPLETED, reviews=[review(item, "needs_work", "partial")])
    service.store.save(run, "test_outcome")
    before = service.store.load(run.id).model_dump()
    summary = service.summary(service.store.load(run.id))
    detail = service.detail(run.id)
    assert summary["outcome"] == detail["outcome"]
    assert summary["outcome"]["candidate"]["scope"] == "PARTIAL"
    assert summary["outcome"]["candidate"]["review"] == {"verdict": "needs_work", "coverage": "partial"}
    assert "research_outcome" not in summary and "organized_report" not in summary
    assert service.store.load(run.id).model_dump() == before
