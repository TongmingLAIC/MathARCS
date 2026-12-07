"""The whole chain on scripted agents: Solve, Formalize, Organize, with honest evidence levels."""

import pytest
from agents import FAILING, STATEMENT, AssistantBackend, TeamBackend, fake_lean, pooled

from matharcs.models import Level, Problem, State, Workflow
from matharcs.runtime.orchestrator import Orchestrator


def problem():
    return Problem(id="identity", title="Identity", statement=STATEMENT)


def solved(store, config, **options):
    engine = Orchestrator(store, TeamBackend(**options))
    return engine, engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)


def test_solve_accepts_only_after_supervisor_review(store, config):
    engine, run = solved(store, config)
    assert run.state == State.COMPLETED, run.last_error
    campaign = run.native.solve_team.campaign
    accepted = next(c for c in run.candidates if c.id == campaign.accepted_candidate_id)
    assert accepted.level == Level.TEAM_ACCEPTED and accepted.formal is None
    assert "team review" in run.stop_reason and "formal" in run.stop_reason
    assert run.phase.value == "REPORT" and run.iteration == len(engine.backend_override.calls)
    record = (store.run_dir(run.id) / "report.md").read_text()
    assert "TEAM_ACCEPTED" in record and "machine fact" in record


def test_partial_solve_is_never_reported_as_solved(store, config):
    config.budget.max_iterations = 4
    _, run = solved(store, config, complete=False)
    assert run.native.solve_team.campaign.accepted_candidate_id is None
    assert all(c.level == Level.CLAIMED for c in run.candidates)
    assert run.candidates and "not accepted as solved" in (run.stop_reason or "") or run.state != State.COMPLETED


def test_formalize_needs_kernel_check_and_statement_review(store, config, monkeypatch):
    calls = fake_lean(monkeypatch)
    config.formalize.lean.required = True
    engine, source = solved(store, config)
    formal = engine.drive(engine.formalize(config, from_run=source.id).id)
    assert formal.state == State.COMPLETED, formal.last_error
    assert formal.workflow == Workflow.FORMALIZE and formal.formal_source.source_run_id == source.id
    assert formal.formal_source.source_level == "TEAM_ACCEPTED"
    candidate = formal.candidates[-1]
    assert candidate.level == Level.KERNEL_CHECKED and candidate.formal.receipt["status"] == "KERNEL_REPLAYED"
    assert formal.native.solve_team.campaign.accepted_candidate_id == candidate.id
    # The controller checked exactly the bytes that were frozen into the candidate.
    assert calls[0].files[0].content == candidate.formal.files[0].content
    assert "kernel-checked" in formal.stop_reason and "human" in formal.stop_reason
    # Workers saw the frozen informal proof and the controller's Lean environment.
    worker = next(c for c in engine.backend_override.calls if c["author"] == "primary" and "FORMALIZE" in c["prompt"])
    assert (worker["workspace"] / "source-proof" / "proof.md").is_file()
    assert "Controller Lean environment" in worker["prompt"]


def test_failed_kernel_check_cannot_be_accepted(store, config, monkeypatch):
    fake_lean(monkeypatch, [FAILING, FAILING, FAILING, FAILING, FAILING, FAILING])
    config.formalize.lean.required = True
    config.budget.max_iterations = 6
    engine, source = solved(store, config)
    formal = engine.drive(engine.formalize(config, from_run=source.id).id)
    campaign = formal.native.solve_team.campaign
    assert campaign.accepted_candidate_id is None
    assert formal.candidates and all(c.level == Level.CLAIMED for c in formal.candidates)
    assert {s["status"] for s in campaign.signals if s["candidate_id"]} == {"check_failed"}
    assert "No kernel-checked formalization" in (formal.stop_reason or "") or formal.state != State.COMPLETED
    # The formalizer is told what the controller found, on its next turn.
    later = [c for c in engine.backend_override.calls if c["author"] == "primary" and "FORMALIZE" in c["prompt"]][1:]
    assert later and "Controller check of your latest formalization" in later[0]["prompt"]


def test_formalize_refuses_to_start_without_a_checker(store, config, monkeypatch):
    fake_lean(monkeypatch, available=False)
    config.formalize.lean.required = True
    engine, source = solved(store, config)
    with pytest.raises(ValueError, match="Lean check"):
        engine.formalize(config, from_run=source.id)
    config.formalize.lean.required = False
    draft = engine.drive(engine.formalize(config, from_run=source.id).id)
    assert draft.state == State.COMPLETED, draft.last_error


def test_unchecked_draft_is_labelled_unverified(store, config, monkeypatch):
    fake_lean(monkeypatch, [{"status": "UNAVAILABLE", "reason": "no lean"}] * 3, available=False)
    engine, source = solved(store, config)
    draft = engine.drive(engine.formalize(config, from_run=source.id).id)
    assert draft.state == State.COMPLETED, draft.last_error
    assert draft.candidates[-1].level == Level.CLAIMED
    assert "WITHOUT a kernel check" in draft.stop_reason


def test_organize_writes_both_languages_with_a_controller_evidence_statement(store, config, monkeypatch):
    fake_lean(monkeypatch)
    engine, source = solved(store, config)
    formal = engine.drive(engine.formalize(config, from_run=source.id).id)

    def manuscript(backend, workspace):
        (workspace / "paper").mkdir()
        (workspace / "paper" / "main.tex").write_text("\\documentclass{article}\\begin{document}x\\end{document}")
        return {"kind": "organization", "summary": "Written.",
                "report_markdowns": {"zh": "# 恒等式\n\n正文。", "en": "# An identity\n\nBody."}}

    writer = Orchestrator(store, AssistantBackend(manuscript))
    paper = writer.drive(writer.organize(config, formal.id).id)
    assert paper.state == State.COMPLETED, paper.last_error
    english = paper.organization_report.translations["en"].markdown
    assert english.startswith("[matharcs-evidence-statement-v3]: #")
    assert "Lean kernel checked" in english and "An identity" in english
    assert formal.id in english and source.id in english  # both tasks of the lineage
    assert "证据声明" in paper.organization_report.markdown
    root = store.run_dir(paper.id) / "organized"
    assert (root / "report.zh.md").is_file() and (root / "report.en.md").is_file()
    assert (root / "paper" / "main.tex").is_file()
    assert (root / "handoff" / "START_HERE.en.md").is_file()
    assert writer.backend_override.calls[0]["reviewer"] is True


def test_organize_requires_a_submitted_result(store, config):
    engine = Orchestrator(store, TeamBackend())
    empty = engine.create(config, problem(), workflow=Workflow.SOLVE)
    with pytest.raises(ValueError, match="at least one result"):
        engine.organize(config, empty.id)


def test_find_returns_a_shortlist_and_waits_for_the_user(store, config):
    config.find.fetch_sources = False
    item = {"id": "p1", "title": "A problem", "statement": "Prove X.", "status": "UNKNOWN"}
    finder = Orchestrator(store, AssistantBackend(
        {"kind": "selection", "summary": "One candidate.", "problem": item, "shortlist": [item]}))
    found = finder.drive(finder.create(config, workflow=Workflow.FIND, discovery_request="number theory").id)
    assert found.state == State.COMPLETED, found.last_error
    assert [p.id for p in found.shortlist] == ["p1"] and not found.candidates
    engine = Orchestrator(store, TeamBackend())
    chosen = engine.solve_discovered(config, found.id, "p1")
    assert chosen.workflow == Workflow.SOLVE and chosen.discovery_context.source_run_id == found.id


def test_a_worker_is_shown_the_review_of_its_own_rejected_submission(store, config):
    config.budget.max_iterations = 7
    engine, run = solved(store, config, verdict="needs_work")
    assert run.native.solve_team.campaign.accepted_candidate_id is None
    assert all(c.level == Level.CLAIMED for c in run.candidates)
    turns = [c["prompt"] for c in engine.backend_override.calls if c["author"] == "primary"]
    assert "Supervisor review of your latest submission" not in turns[0]
    assert "Supervisor review of your latest submission" in turns[1]
    assert "State the boundary case" in turns[1]  # the reviewer's named gap, verbatim


def test_stopping_a_team_cancels_a_hosted_call_whose_local_worker_is_gone(store, config):
    """A Responses call can outlive the process that started it; stop must not leave it billing."""
    from matharcs.providers.base import BackendResult, BackendStatus
    from matharcs.runtime.native import NativeRunner

    class Hosted:
        def __init__(self):
            self.recovered = []

        def recover_native(self, directory, timeout, cancelled=lambda: False, on_session=lambda value: None):
            self.recovered.append({"directory": directory, "cancel_requested": cancelled()})
            return BackendResult(BackendStatus.INTERRUPTED, invoked=True, error="Cancelled remote response")

    config.backend.mode = "chat"
    pooled(config)  # the pool's agent is now a Responses API agent
    backend = Hosted()
    engine = Orchestrator(store, backend)
    run = engine.create(config, problem(), workflow=Workflow.SOLVE)
    # The worker registered a supervision call, then its process died before any receipt.
    attempt = NativeRunner(engine).team.prepare_attempt(run)
    assert attempt["mode"] == "chat" and store.load(run.id).native.solve_team.active_attempts

    stopped = engine.stop(run.id)
    assert stopped.state == State.CANCELLED and stopped.stop_reason == "Stopped by user"
    assert [call["cancel_requested"] for call in backend.recovered] == [True]
    assert backend.recovered[0]["directory"].name == attempt["directory"].rsplit("/", 1)[-1]
    assert not stopped.native.solve_team.active_attempts
    assert stopped.native.history[-1]["status"] == "INTERRUPTED" and stopped.iteration == 1
