"""Solve continuation controls with scripted backends; no model calls or credentials."""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from agents import TeamBackend, fake_lean, pooled

from matharcs.config import Config
from matharcs.models import CandidateInput, Level, Phase, Problem, State, Workflow, now
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime import budget
from matharcs.runtime.orchestrator import Orchestrator

ACCEPTED = "Solve concluded: the supervisor accepted a complete proof (a team review, not a formal verification)"
PARTIAL = "Solve concluded with partial results; the problem is not accepted as solved"


def problem():
    return Problem(id="test-addition", title="Addition identity", statement="For every natural n, n + 0 = n.")


def candidate(scope="PARTIAL", *, conclude=True, obligations=()):
    return {
        "kind": "candidate", "conclude": conclude,
        "candidate": {
            "claim": "For every natural n, n + 0 = n.",
            "proof": f"Scripted {scope} derivation checkpoint.",
            "scope": scope, "remaining_obligations": list(obligations),
        },
    }


class ScriptedBackend:
    """One worker (or assistant) follows a fixed script of milestones.

    Every Solve is supervised, so the supervisor is scripted too: it keeps one seat busy and
    reviews each complete claim with ``verdict``. ``eager`` makes it try to accept whatever
    was submitted. ``calls`` are the scripted turns; ``supervision`` the supervisor's.
    """

    def __init__(self, *milestones, on_call=None, verdict="accepted", eager=False):
        self.milestones = milestones
        self.on_call = on_call
        self.verdict, self.eager = verdict, eager
        self.calls, self.supervision = [], []

    @staticmethod
    def supervising(prompt):
        return bool(re.match(r"Task: (SOLVE|FORMALIZE) global supervision", prompt))

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        identifiers = dict(line.split(": ", 1) for line in prompt.splitlines()
                           if line.startswith(("run_id: ", "task_id: ")))
        if self.supervising(prompt):
            return self.supervise(prompt, workspace, timeout, identifiers, kwargs)
        index = len(self.calls)
        self.calls.append({"session": kwargs["session_id"], "reviewer": kwargs.get("reviewer", False),
                           "timeout": timeout, "workspace": workspace, "prompt": prompt})
        # Exhausting this script is a test failure, never permission to call a provider.
        assert index < len(self.milestones), "Unexpected extra model invocation"
        kwargs["on_session"]("test-solve-session")
        if self.on_call:
            self.on_call(index)
        milestone = {**identifiers, **self.milestones[index]}
        return BackendResult(
            BackendStatus.COMPLETED,
            text="```matharcs\n" + json.dumps(milestone) + "\n```\n",
            invoked=True, session_id="test-solve-session", usage={"input_tokens": 12, "output_tokens": 3},
        )

    def supervise(self, prompt, workspace, timeout, identifiers, kwargs):
        context = json.loads((workspace / "supervision-context.json").read_text())
        candidates = {c["id"]: c for c in json.loads((workspace / "candidates.json").read_text())}
        self.supervision.append({"session": kwargs["session_id"], "timeout": timeout, "prompt": prompt,
                                 "signals": [signal["status"] for signal in context["signals"]]})
        kwargs["on_session"]("test-supervisor-session")
        accepted = self.verdict == "accepted"
        reviews = [{
            "candidate_id": signal["candidate_id"],
            "candidate_sha256": candidates[signal["candidate_id"]]["sha256"],
            "verdict": self.verdict, "original_problem_coverage": "full" if accepted else "partial",
            "rationale": "Compared the claim with the registered statement.",
            "checks": [{"claim": candidates[signal["candidate_id"]]["claim"], "reasoning": "Definitional.",
                        "status": "supported" if accepted else "gap"}],
            "remaining_obligations": [] if accepted else ["State the boundary case"],
        } for signal in context["signals"]
            if signal["candidate_id"] and (self.eager or signal["status"] == "claimed_complete")]
        decision = {**identifiers, "rationale": "Keep the single seat working.",
                    "groups": [{"id": "research", "agents": 1, "objective": "Continue the registered problem."}],
                    "solution_reviews": reviews, "board_reviews": [],
                    "summary": "Scripted synthesis; a team review is not a verification."}
        return BackendResult(
            BackendStatus.COMPLETED,
            text="```solve-supervision\n" + json.dumps(decision) + "\n```\n",
            invoked=True, session_id="test-supervisor-session", usage={"input_tokens": 12, "output_tokens": 3},
        )


def clock(monkeypatch):
    instant = [datetime.fromisoformat(now())]

    def current():
        return instant[0].isoformat()

    monkeypatch.setattr(budget, "now", current)
    monkeypatch.setattr("matharcs.runtime.native.now", current)

    def advance(seconds):
        instant[0] += timedelta(seconds=seconds)

    return advance


def research(run):
    return [entry for entry in run.native.history if entry["role"] == "research"]


def organizable(store):
    """A saved Solve task with one submitted result, without any model call."""
    engine = Orchestrator(store)
    source = engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE)
    engine._candidate(source, CandidateInput.model_validate(candidate()["candidate"]))
    store.save(source, "test_saved_result")
    return source


def assistant_task(store, engine, config, workflow):
    if workflow == Workflow.FIND:
        return engine.create(config, workflow=workflow)
    return engine.organize(config, organizable(store).id)


@pytest.mark.parametrize("scope", ["UNKNOWN", "PARTIAL", "COMPLETE", "COUNTEREXAMPLE"])
@pytest.mark.parametrize("obligations", [[], ["The unbounded case remains unproved."]])
@pytest.mark.parametrize("conclude", [False, True])
def test_only_an_explicit_complete_claim_without_gaps_can_finish_solve(
    store, scope, obligations, conclude,
):
    backend = ScriptedBackend(candidate(scope, conclude=conclude, obligations=obligations))
    config = pooled(Config())
    # The plan, the scripted attempt, its review, and the call reserved for a closing review.
    config.budget.max_iterations = 4
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)

    complete = scope in {"COMPLETE", "COUNTEREXAMPLE"} and not obligations
    campaign = run.native.solve_team.campaign
    assert run.state == State.COMPLETED and run.last_error is None
    assert [signal["status"] for signal in campaign.signals] == ["claimed_complete" if complete else "partial"]
    if complete:
        # The claim finished Solve only through the supervisor's review of it, with calls to spare.
        assert run.stop_reason == ACCEPTED and run.iteration == 3
        assert campaign.accepted_candidate_id == run.candidates[0].id
        assert [review["verdict"] for review in campaign.candidate_reviews] == ["accepted"]
        assert run.candidates[0].level == Level.TEAM_ACCEPTED
    else:
        # Nothing was accepted; only the call budget closed the research, honestly labelled.
        assert run.stop_reason == PARTIAL and run.iteration == 4
        assert campaign.accepted_candidate_id is None and not campaign.candidate_reviews
        assert run.candidates[0].level == Level.CLAIMED
        assert "Purpose: closing" in backend.supervision[-1]["prompt"]
    assert len(run.candidates) == 1
    assert run.candidates[0].scope == scope
    assert run.candidates[0].remaining_obligations == obligations
    # The worker's own conclude flag is kept verbatim and decides nothing.
    assert research(run)[0]["milestone"]["conclude"] == conclude
    assert len(backend.calls) == 1 and not backend.calls[0]["reviewer"]


@pytest.mark.parametrize("scope,obligations", [
    ("PARTIAL", []), ("UNKNOWN", []), ("COMPLETE", ["The unbounded case remains unproved."]),
])
def test_supervisor_cannot_accept_a_result_its_author_did_not_claim_complete(store, scope, obligations):
    backend = ScriptedBackend(candidate(scope, obligations=obligations), eager=True)
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.PAUSED
    assert "A partial or conditional result cannot be accepted as the full result" in run.last_error
    campaign = run.native.solve_team.campaign
    assert campaign.accepted_candidate_id is None and not campaign.candidate_reviews
    assert run.candidates[0].level == Level.CLAIMED
    assert len(backend.calls) == 1 and len(backend.supervision) == 2


def test_partial_then_complete_keeps_the_session_and_immutable_candidate(store):
    snapshots = []

    def inspect_first_candidate(index):
        if index == 1:
            current = store.load(created.id)
            path = engine.candidates.path(current, current.candidates[0])
            snapshots.append((path, path.read_bytes()))

    backend = ScriptedBackend(candidate(), candidate("COMPLETE"), on_call=inspect_first_candidate)
    engine = Orchestrator(store, backend)
    created = engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE)
    run = engine.drive(created.id)

    assert run.state == State.COMPLETED, run.last_error
    assert [call["session"] for call in backend.calls] == [None, "test-solve-session"]
    assert backend.calls[0]["workspace"] == backend.calls[1]["workspace"]
    assert all(not call["reviewer"] for call in backend.calls)
    assert [value.scope for value in run.candidates] == ["PARTIAL", "COMPLETE"]
    assert run.candidates[0].id != run.candidates[1].id
    assert [value.level for value in run.candidates] == [Level.CLAIMED, Level.TEAM_ACCEPTED]
    assert run.native.solve_team.campaign.accepted_candidate_id == run.candidates[1].id
    assert snapshots[0][0].read_bytes() == snapshots[0][1]
    # The plan and a review after each of the two research turns are charged like any call.
    assert [turn["session"] for turn in backend.supervision] == [None] + ["test-supervisor-session"] * 2
    assert [turn["signals"] for turn in backend.supervision] == [[], ["partial"], ["claimed_complete"]]
    assert run.iteration == run.usage.measured_calls == 5
    assert run.usage.input_tokens == 60 and run.usage.output_tokens == 15
    assert run.native.solve_team.supervisor_usage.input_tokens == 36
    assert research(run)[0]["milestone"]["conclude"] is True


def test_budget_expiry_preserves_partial_without_another_research_turn(store, monkeypatch):
    advance = clock(monkeypatch)
    backend = ScriptedBackend(candidate(), on_call=lambda _: advance(61))
    config = pooled(Config())
    config.budget.max_wall_time_minutes = 1
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)

    # Time closes admissions. The attempt in flight returns, and one closing review wraps up.
    assert run.state == State.COMPLETED and run.phase == Phase.REPORT
    assert run.stop_reason == PARTIAL
    assert run.elapsed_seconds == 61 and run.active_since is None
    assert len(run.candidates) == len(backend.calls) == 1
    assert backend.calls[0]["timeout"] == float("inf")
    assert len(backend.supervision) == 2 and "Purpose: closing" in backend.supervision[-1]["prompt"]
    assert run.candidates[0].scope == "PARTIAL" and run.candidates[0].level == Level.CLAIMED
    assert run.native.pending_result is None and run.last_error is None


def test_resume_uses_remaining_cumulative_time_and_same_session(store, monkeypatch):
    advance = clock(monkeypatch)
    backend = ScriptedBackend(candidate(), candidate(), on_call=lambda index: advance(20 if index == 0 else 45))
    config = pooled(Config())
    config.budget.max_wall_time_minutes = 1
    config.budget.max_input_tokens = 24  # The plan and one research turn.
    engine = Orchestrator(store, backend)
    paused = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    assert paused.state == State.PAUSED and paused.elapsed_seconds == 20
    assert paused.stop_reason == "Measured input_tokens budget reached (checked between calls)"

    advance(600)  # Human/queue idle time must not spend research time or reset it.
    extended = Config.model_validate(paused.config)  # A resume keeps the task's pinned seats.
    extended.budget.max_input_tokens = None
    resumed = engine.resume(paused.id, config=extended)
    assert resumed.id == paused.id
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert resumed.stop_reason == PARTIAL and "Purpose: closing" in backend.supervision[-1]["prompt"]
    assert resumed.elapsed_seconds == 65
    # The deadline never becomes a kill timer; each turn is told the cumulative remainder.
    assert [call["timeout"] for call in backend.calls] == [float("inf")] * 2
    assert "about 60 active seconds" in backend.calls[0]["prompt"]
    assert "about 40 active seconds" in backend.calls[1]["prompt"]
    assert [call["session"] for call in backend.calls] == [None, "test-solve-session"]
    assert len(resumed.candidates) == 2 and resumed.iteration == 5


def test_model_stop_during_solve_is_progress_in_the_same_session(store):
    backend = ScriptedBackend({"kind": "stop", "summary": "I have not solved it yet."}, candidate("COMPLETE"))
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    assert [call["session"] for call in backend.calls] == [None, "test-solve-session"]
    assert research(run)[0]["milestone"]["kind"] == "stop"
    signals = run.native.solve_team.campaign.signals
    assert [signal["status"] for signal in signals] == ["unsolved", "claimed_complete"]
    assert signals[0]["summary"] == "I have not solved it yet."
    assert len(run.candidates) == 1 and run.candidates[0].scope == "COMPLETE"
    assert run.stop_reason == ACCEPTED


@pytest.mark.parametrize("workflow", [Workflow.FIND, Workflow.ORGANIZE])
def test_model_stop_in_other_workflows_retains_its_existing_meaning(store, workflow):
    backend = ScriptedBackend({"kind": "stop", "summary": "Explicit stage conclusion."})
    engine = Orchestrator(store, backend)
    run = engine.drive(assistant_task(store, engine, pooled(Config()), workflow).id)
    assert run.state == State.COMPLETED
    assert run.stop_reason == "Explicit stage conclusion."
    assert len(backend.calls) == 1 and not backend.supervision
    assert backend.calls[0]["reviewer"] == (workflow == Workflow.ORGANIZE)


def test_real_user_stop_takes_precedence_over_budget_after_partial_save(store, monkeypatch):
    advance = clock(monkeypatch)

    def request_stop(_):
        engine._stop_file(created).write_text("Explicit user stop")
        advance(61)

    backend = ScriptedBackend(candidate(), on_call=request_stop)
    config = pooled(Config())
    config.budget.max_wall_time_minutes = 1
    engine = Orchestrator(store, backend)
    created = engine.create(config, problem(), workflow=Workflow.SOLVE)
    run = engine.drive(created.id)
    assert run.state == State.CANCELLED
    assert run.stop_reason == "Stopped by user"
    assert run.last_error is None and run.native.pending_result is None
    assert len(run.candidates) == len(backend.calls) == 1
    assert run.candidates[0].scope == "PARTIAL"
    # A stop is not a deadline: no closing review is bought after it.
    assert len(backend.supervision) == 1 and not run.native.solve_team.campaign.closed


@pytest.mark.parametrize("scope", ["COMPLETE", "COUNTEREXAMPLE"])
def test_full_solve_budget_keeps_researching_after_acceptance_until_time_expires(store, monkeypatch, scope):
    advance = clock(monkeypatch)
    snapshots = []

    def track_progress(index):
        if index == 1:
            saved = store.load(created.id)
            assert saved.phase == Phase.SOLVE
            # The claim was already reviewed and accepted, and research still went on.
            assert saved.candidates[0].level == Level.TEAM_ACCEPTED
            path = engine.candidates.path(saved, saved.candidates[0])
            snapshots.append((path, path.read_bytes()))
        advance(20 if index == 0 else 41)

    backend = ScriptedBackend(
        candidate(scope),
        {"kind": "progress", "summary": "Checked an additional endpoint without changing the claim."},
        on_call=track_progress,
    )
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    config.budget.max_wall_time_minutes = 1
    engine = Orchestrator(store, backend)
    created = engine.create(config, problem(), workflow=Workflow.SOLVE)
    result = engine.drive(created.id)

    assert result.state == State.COMPLETED, result.last_error
    assert result.stop_reason == ACCEPTED
    assert result.elapsed_seconds == 61 and result.active_since is None
    assert result.last_error is None and result.native.pending_result is None
    assert len(backend.calls) == 2 and len(result.candidates) == 1
    assert [call["session"] for call in backend.calls] == [None, "test-solve-session"]
    assert [call["timeout"] for call in backend.calls] == [float("inf")] * 2
    assert "about 60 active seconds" in backend.calls[0]["prompt"]
    assert "about 40 active seconds" in backend.calls[1]["prompt"]
    assert backend.calls[0]["workspace"] == backend.calls[1]["workspace"]
    assert all(not call["reviewer"] for call in backend.calls)
    assert result.candidates[0].scope == scope and result.candidates[0].level == Level.TEAM_ACCEPTED
    assert result.native.solve_team.campaign.accepted_candidate_id == result.candidates[0].id
    assert research(result)[0]["milestone"]["conclude"] is True
    assert research(result)[1]["dispatch_reason"] == "supervisor_capacity_plan"
    assert snapshots[0][0].read_bytes() == snapshots[0][1]
    assert result.usage.measured_calls == 5 and result.usage.input_tokens == 60
    # The supervisor, who directs the extra work, is told the policy at every checkpoint.
    assert len(backend.supervision) == 3
    assert all("Full-budget research is enabled" in turn["prompt"] for turn in backend.supervision)
    assert "Purpose: closing" in backend.supervision[-1]["prompt"]


def test_enabling_full_solve_budget_on_resume_keeps_elapsed_time_and_saved_session(store, monkeypatch):
    advance = clock(monkeypatch)
    backend = ScriptedBackend(
        candidate(), candidate("COMPLETE"),
        {"kind": "stop", "summary": "No additional gap found in this route."},
        on_call=lambda index: advance([20, 20, 25][index]),
    )
    config = pooled(Config())
    config.budget.max_wall_time_minutes = 1
    config.budget.max_input_tokens = 24  # The plan and one research turn.
    engine = Orchestrator(store, backend)
    paused = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    assert paused.elapsed_seconds == 20 and paused.state == State.PAUSED
    assert paused.stop_reason == "Measured input_tokens budget reached (checked between calls)"
    assert not any("Full-budget research is enabled" in turn["prompt"] for turn in backend.supervision)

    advance(600)  # Neither a pause nor enabling the policy resets or spends active time.
    extended = Config.model_validate(paused.config)
    extended.budget.solve_until_budget_exhausted = True
    extended.budget.max_input_tokens = None
    result = engine.resume(paused.id, config=extended)

    assert result.id == paused.id and len(store.list_runs()) == 1
    assert result.config["budget"]["solve_until_budget_exhausted"] is True
    assert result.state == State.COMPLETED, result.last_error
    assert result.stop_reason == ACCEPTED and result.elapsed_seconds == 65
    assert [call["timeout"] for call in backend.calls] == [float("inf")] * 3
    for call, remaining in zip(backend.calls, (60, 40, 20), strict=True):
        assert f"about {remaining} active seconds" in call["prompt"]
    assert [call["session"] for call in backend.calls] == [None, "test-solve-session", "test-solve-session"]
    assert [entry.scope for entry in result.candidates] == ["PARTIAL", "COMPLETE"]
    assert [entry.level for entry in result.candidates] == [Level.CLAIMED, Level.TEAM_ACCEPTED]
    assert research(result)[-1]["milestone"]["kind"] == "stop"
    # The plan, three research turns, a review after the first two, and the closing review.
    assert result.iteration == 7 and result.last_error is None
    assert all("Full-budget research is enabled" in turn["prompt"] for turn in backend.supervision[1:])


def test_user_stop_still_cancels_full_budget_after_complete_checkpoint(store, monkeypatch):
    advance = clock(monkeypatch)

    def stop(_):
        engine._stop_file(created).write_text("Explicit user stop")
        advance(10)

    backend = ScriptedBackend(candidate("COMPLETE"), on_call=stop)
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    config.budget.max_wall_time_minutes = 1
    engine = Orchestrator(store, backend)
    created = engine.create(config, problem(), workflow=Workflow.SOLVE)
    result = engine.drive(created.id)

    assert result.state == State.CANCELLED and result.stop_reason == "Stopped by user"
    assert result.elapsed_seconds == 10 and len(backend.calls) == 1
    # The saved claim stays an unreviewed claim.
    assert result.candidates[0].scope == "COMPLETE" and result.candidates[0].level == Level.CLAIMED
    assert not result.native.solve_team.campaign.candidate_reviews and len(backend.supervision) == 1
    assert result.last_error is None


@pytest.mark.parametrize("field,limit,reason", [
    ("max_input_tokens", 24, "Measured input_tokens budget reached (checked between calls)"),
    ("max_output_tokens", 6, "Measured output_tokens budget reached (checked between calls)"),
])
def test_full_solve_budget_does_not_override_other_resource_limits(store, field, limit, reason):
    backend = ScriptedBackend(candidate("COMPLETE"))
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    setattr(config.budget, field, limit)  # Reached by the plan and the first research turn.
    engine = Orchestrator(store, backend)
    result = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)

    assert result.state == State.PAUSED and result.stop_reason == reason
    assert result.phase == Phase.SOLVE and len(backend.calls) == 1 and len(backend.supervision) == 1
    assert result.candidates[0].scope == "COMPLETE" and result.last_error is None
    assert result.candidates[0].level == Level.CLAIMED


def test_unknown_usage_stops_a_token_limited_team_before_any_further_call(store):
    class Unmetered(ScriptedBackend):
        def supervise(self, *args):
            return replace(super().supervise(*args), usage={})

    backend = Unmetered(candidate("COMPLETE"))
    config = pooled(Config())
    config.budget.max_input_tokens = 1000
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.PAUSED and run.iteration == 1
    assert run.stop_reason == "Token usage is unknown; cannot enforce the configured token budget"
    assert run.usage.unknown_calls == 1 and not backend.calls and run.last_error is None


def test_full_solve_budget_does_not_exceed_the_call_budget(store):
    backend = ScriptedBackend(candidate("COMPLETE"))
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    config.budget.max_iterations = 4
    engine = Orchestrator(store, backend)
    result = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)

    # The accepted claim would allow more research, but the last call is kept for the closing review.
    assert result.state == State.COMPLETED and result.stop_reason == ACCEPTED
    assert result.iteration == 4 and len(backend.calls) == 1 and len(backend.supervision) == 3
    assert "Purpose: review" in backend.supervision[1]["prompt"]
    assert "Purpose: closing" in backend.supervision[2]["prompt"]
    assert result.candidates[0].level == Level.TEAM_ACCEPTED and result.last_error is None


@pytest.mark.parametrize("status,state", [
    (BackendStatus.RATE_LIMITED, State.RATE_LIMITED),
    # A team run keeps its peers' results and pauses; State.FAILED is a controller error.
    (BackendStatus.FAILED, State.PAUSED),
    (BackendStatus.INTERRUPTED, State.PAUSED),
])
def test_full_solve_budget_preserves_provider_interruptions_without_retrying(store, status, state):
    calls = []

    class Interrupted(ScriptedBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if self.supervising(prompt):
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            calls.append(kwargs["session_id"])
            assert len(calls) == 1, "Provider interruption must not silently retry"
            return BackendResult(status, invoked=True, error="Scripted provider interruption")

    backend = Interrupted()
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    engine = Orchestrator(store, backend)
    result = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)

    assert result.state == state and result.last_error == "Agent agent: Scripted provider interruption"
    assert result.stop_reason == result.last_error and len(calls) == 1
    assert not result.candidates and result.native.pending_result is None
    assert not result.native.solve_team.active_attempts and len(backend.supervision) == 1
    assert result.iteration == 2 and result.usage.unknown_calls == 1


@pytest.mark.parametrize("workflow", [Workflow.FIND, Workflow.ORGANIZE])
def test_full_solve_budget_is_not_applied_to_the_assistants(store, workflow):
    backend = ScriptedBackend({"kind": "stop", "summary": "Stage finished honestly."})
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    engine = Orchestrator(store, backend)
    result = engine.drive(assistant_task(store, engine, config, workflow).id)

    assert result.state == State.COMPLETED and result.stop_reason == "Stage finished honestly."
    assert len(backend.calls) == 1 and "Full-budget" not in backend.calls[0]["prompt"]


def test_full_solve_budget_does_not_keep_formalize_running_after_acceptance(store, monkeypatch):
    fake_lean(monkeypatch)
    backend = TeamBackend()
    config = pooled(Config())
    config.budget.solve_until_budget_exhausted = True
    engine = Orchestrator(store, backend)
    result = engine.drive(engine.formalize(config, problem=problem(), proof="By definition.").id)

    # A kernel-checked, accepted formalization leaves nothing useful to continue.
    assert result.state == State.COMPLETED, result.last_error
    assert result.candidates[-1].level == Level.KERNEL_CHECKED
    assert backend.research_turns == 1 and result.iteration == len(backend.calls) == 3
    assert all("Full-budget research is enabled" not in call["prompt"] for call in backend.calls)
