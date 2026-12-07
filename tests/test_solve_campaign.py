"""Supervised research lifecycle against deterministic agents, without model billing."""

import json
import re
import threading
import time
from dataclasses import replace

import pytest
from agents import pooled

from matharcs.config import Config
from matharcs.models import Level, Problem, State, Workflow
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.board import Message, SolveBoard
from matharcs.solve.contracts import BoardReview
from matharcs.storage.core import atomic_write, json_text


def theorem(statement="For every natural n, n + 0 = n."):
    return {"statement": statement, "proof_steps": [{"id": "definition", "statement": statement,
             "justification": "The defining equation of addition on the second argument."}],
            "conclusion_step": "definition"}


class CampaignBackend:
    def __init__(self, *, reject_first=False, complete=True, research=None, supervision=None,
                 agents=1, dedicated=False):
        self.calls, self.research_turns = [], 0
        self.reject_first, self.complete = reject_first, complete
        self.research, self.supervision, self.agents = research, supervision, agents
        self.dedicated = dedicated
        self.lock = threading.Lock()
        self.active = set()

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        ids = dict(re.findall(r"(?m)^(run_id|task_id): (.+)$", prompt))
        supervising = "Task: SOLVE global supervision" in prompt
        author = "supervisor" if supervising else "primary" if workspace.name == "workspace" else workspace.name
        with self.lock:
            # Sharing a route never permits concurrent primary and supervision.
            if not self.dedicated:
                assert not ({author, *self.active} >= {"primary", "supervisor"})
            self.active.add(author)
            self.calls.append({"author": author, "session": kwargs.get("session_id"),
                               "prompt": prompt, "directory": directory, "workspace": workspace,
                               "timeout": timeout})
            if not supervising:
                self.research_turns += 1
            turn = self.research_turns
        try:
            kwargs["on_session"]("session-" + author)
            if supervising:
                context = json.loads((workspace / "supervision-context.json").read_text())
                candidates = {c["id"]: c for c in json.loads((workspace / "candidates.json").read_text())}
                reviews = []
                for signal in context["signals"]:
                    if signal["status"] != "claimed_complete":
                        continue
                    c = candidates[signal["candidate_id"]]
                    rejected = self.reject_first and len(candidates) == 1
                    reviews.append({"candidate_id": c["id"], "candidate_sha256": c["sha256"],
                                    "verdict": "needs_work" if rejected else "accepted",
                                    "original_problem_coverage": "partial" if rejected else "full",
                                    "rationale": "Inspect the defining equation and quantifier.",
                                    "checks": [{"claim": c["claim"], "reasoning": "Definitional reduction.",
                                                "status": "gap" if rejected else "supported"}],
                                    "remaining_obligations": ["Explain n=0"] if rejected else []})
                payload = {**ids, "rationale": "Use the definition; cover boundary cases.",
                           "groups": [{"id": "algebra", "agents": self.agents, "objective": "Prove the identity, including n=0."}],
                           "solution_reviews": reviews, "summary": "Original target and proof inspected; keep gaps explicit."}
                payload["board_reviews"] = []
                for node in context["board"]["nodes"]:
                    if node["key"] in context["required_board_reviews"]:
                        payload["board_reviews"].append({"key": node["key"],
                            "content_sha256": node["content_sha256"], "verdict": "accepted",
                            "rationale": "The sole defining equation is checked", "checked_steps": ["definition"]})
                if self.supervision:
                    self.supervision(self, payload, context, kwargs)
                text = "```solve-supervision\n" + json.dumps(payload) + "\n```\n"
            else:
                if self.research:
                    self.research(self, author, workspace, kwargs, turn)
                payload = {**ids, "kind": "candidate", "conclude": True, "summary": f"Attempt {turn} returned.",
                           "candidate": {"claim": "For every natural n, n + 0 = n.",
                                         "proof": f"By the defining equation. Version {turn}.",
                                         "scope": "COMPLETE" if self.complete else "PARTIAL",
                                         "remaining_obligations": [] if self.complete else ["Remaining case"]}}
                text = "```matharcs\n" + json.dumps(payload) + "\n```\n"
            return BackendResult(BackendStatus.COMPLETED, text=text, invoked=True,
                                 usage={"input_tokens": 10, "output_tokens": 2})
        finally:
            with self.lock:
                self.active.remove(author)


def setup(store, backend, *, calls=20, parallel=1, mode="codex"):
    config = Config()
    config.backend.mode = mode
    # Seats are pinned from the pool agent on this route when the run is created; it cannot be
    # switched later.
    pooled(config)
    config.solve.parallel_agents = parallel
    config.budget.max_iterations = calls
    config.budget.max_wall_time_minutes = 3
    engine = Orchestrator(store, backend)
    run = engine.create(config, Problem(id="identity", title="Identity", statement=theorem()["statement"]), workflow=Workflow.SOLVE)
    return engine, run


def test_complete_requires_supervisor_review_and_stays_a_team_opinion(store):
    backend = CampaignBackend()
    engine, created = setup(store, backend)
    # A task that names no agent takes the pool's first; one seat of it is still a supervised team.
    assert [slot["id"] for slot in created.config["solve"]["agent_slots"]] == ["agent"]
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    campaign = run.native.solve_team.campaign
    assert campaign.closed and campaign.accepted_candidate_id == run.candidates[-1].id
    assert campaign.candidate_reviews[-1]["verdict"] == "accepted"
    # The supervisor's acceptance is a review by another session, never a machine check.
    assert run.candidates[-1].level == Level.TEAM_ACCEPTED and run.candidates[-1].formal is None
    assert "team review" in run.stop_reason and "not a formal verification" in run.stop_reason
    assert set(run.native.solve_team.workers) == {"primary"}
    assert backend.research_turns == 1 and run.iteration == len(backend.calls) == 3
    assert run.usage.input_tokens == 30
    assert run.native.solve_team.supervisor_usage.input_tokens == 20
    assert (store.run_dir(run.id) / campaign.summary_path).is_file()


def test_accepted_solution_can_omit_routes_without_another_model_call(store):
    def supervision(backend, payload, context, kwargs):
        if payload["solution_reviews"]:
            payload["groups"] = []

    backend = CampaignBackend(supervision=supervision)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    campaign = run.native.solve_team.campaign
    assert campaign.closed and campaign.accepted_candidate_id == run.candidates[-1].id
    assert not campaign.dispatch
    assert backend.research_turns == 1 and len(backend.calls) == 3
    assert run.candidates[-1].level == Level.TEAM_ACCEPTED


def test_acceptance_without_routes_drains_and_reviews_an_active_peer(store):
    peer_started = threading.Event()

    def research(backend, author, workspace, kwargs, turn):
        if author == "primary":
            assert peer_started.wait(5)
            return
        peer_started.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            assert not kwargs["cancelled"](), "Acceptance must not kill the in-flight peer"
            control = workspace / "bulletin/control.json"
            if control.exists() and json.loads(control.read_text())["admissions_closed"]:
                return
            time.sleep(0.02)
        pytest.fail("An accepted solution with no routes should close admissions")

    def supervision(backend, payload, context, kwargs):
        if payload["solution_reviews"]:
            payload["groups"] = []

    backend = CampaignBackend(agents=2, research=research, supervision=supervision)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    campaign = run.native.solve_team.campaign
    assert len(run.candidates) == len(campaign.candidate_reviews) == 2
    assert campaign.closed and not campaign.dispatch and not run.native.solve_team.active_attempts
    assert backend.research_turns == 2 and len(backend.calls) == 5
    assert "Purpose: closing" in backend.calls[-1]["prompt"]
    assert {candidate.level for candidate in run.candidates} == {Level.TEAM_ACCEPTED}
    assert set(run.native.solve_team.workers) == {"primary", "slot-agent-2"}


@pytest.mark.parametrize(("case", "expected"), [
    ("unsolved", "Supply a bounded capacity plan"),
    ("full_budget", "Supply a bounded capacity plan"),
    ("stale", "different candidate version"),
    ("missing_dependency", "unknown board prerequisite"),
])
def test_empty_plan_cannot_bypass_budget_or_acceptance_checks(store, case, expected):
    def supervision(backend, payload, context, kwargs):
        if not payload["solution_reviews"]:
            return
        payload["groups"] = []
        review = payload["solution_reviews"][0]
        if case == "unsolved":
            review["verdict"] = "needs_work"
        elif case == "stale":
            review["candidate_sha256"] = "0" * 64
        elif case == "missing_dependency":
            review["depends_on"] = ["missing:lemma"]

    backend = CampaignBackend(supervision=supervision)
    engine, created = setup(store, backend)
    if case == "full_budget":
        created.config["budget"]["solve_until_budget_exhausted"] = True
        store.save(created, "test_full_budget")
    run = engine.drive(created.id)
    assert run.state == State.PAUSED
    assert expected in run.last_error
    assert not run.native.solve_team.campaign.candidate_reviews
    assert not run.native.solve_team.campaign.accepted_candidate_id
    assert backend.research_turns == 1


def test_rejected_claim_gets_new_route_and_same_research_session(store):
    backend = CampaignBackend(reject_first=True)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert backend.research_turns == 2
    assert [r["verdict"] for r in run.native.solve_team.campaign.candidate_reviews] == ["needs_work", "accepted"]
    assert [c.level for c in run.candidates] == [Level.CLAIMED, Level.TEAM_ACCEPTED]
    calls = [c for c in backend.calls if c["author"] == "primary"]
    assert [c["session"] for c in calls] == [None, "session-primary"]
    assert "including n=0" in calls[-1]["prompt"]
    # The reviewer's named gap reaches the worker whose result it was about, as an opinion.
    assert "Supervisor review of your latest submission" in calls[-1]["prompt"]
    assert "Explain n=0" in calls[-1]["prompt"] and "Explain n=0" not in calls[0]["prompt"]


def test_rejected_candidate_keeps_that_level_and_is_never_the_accepted_result(store):
    def supervision(backend, payload, context, kwargs):
        for review in payload["solution_reviews"]:
            if review["verdict"] == "needs_work":
                review.update(verdict="rejected", original_problem_coverage="different")

    backend = CampaignBackend(reject_first=True, supervision=supervision)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    campaign = run.native.solve_team.campaign
    assert [r["verdict"] for r in campaign.candidate_reviews] == ["rejected", "accepted"]
    assert [c.level for c in run.candidates] == [Level.REJECTED, Level.TEAM_ACCEPTED]
    assert campaign.accepted_candidate_id == run.candidates[-1].id
    assert backend.research_turns == 2


@pytest.mark.parametrize("complete", [False, True])
def test_deadline_drains_current_attempt_then_reviews_without_relaunch(store, monkeypatch, complete):
    from matharcs.runtime import budget

    expired = threading.Event()
    original = budget.remaining
    monkeypatch.setattr(budget, "remaining", lambda run, config: 0 if expired.is_set() else original(run, config))

    def research(backend, author, workspace, kwargs, turn):
        expired.set()
        time.sleep(0.25)
        assert not kwargs["cancelled"](), "Soft deadline must not cancel an in-flight researcher"

    backend = CampaignBackend(complete=complete, research=research)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert backend.research_turns == 1 and len(backend.calls) == 3
    assert "Purpose: closing" in backend.calls[-1]["prompt"]
    assert bool(run.native.solve_team.campaign.accepted_candidate_id) == complete
    assert run.usage.measured_calls == 3
    assert backend.calls[1]["timeout"] == float("inf")
    assert backend.calls[-1]["timeout"] == created.config["solve"]["supervisor_timeout_seconds"]


def test_worker_turn_limit_is_explicit_and_separate_from_the_supervisor_deadline(store):
    backend = CampaignBackend()
    config = Config()
    # Seats are pinned from the agent's settings, including its own per-turn limit.
    config.backend.native_turn_timeout_seconds = 7
    pooled(config)
    config.solve.supervisor_timeout_seconds = 11
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(
        config, Problem(id="identity", title="Identity", statement=theorem()["statement"]),
        workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    assert [(c["author"], c["timeout"]) for c in backend.calls] == [
        ("supervisor", 11), ("primary", 7), ("supervisor", 11)]


def test_supervisor_reviews_while_peer_keeps_exploring(store):
    peer_started, reviewed = threading.Event(), threading.Event()

    def research(backend, author, workspace, kwargs, turn):
        if author == "primary":
            assert peer_started.wait(5)
        else:
            peer_started.set()
            assert reviewed.wait(5), "Supervisor must not wait for every peer's turn"

    def supervision(backend, payload, context, kwargs):
        if context["signals"]:
            reviewed.set()

    backend = CampaignBackend(agents=2, research=research, supervision=supervision)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert reviewed.is_set() and len(run.candidates) == 2


def test_missing_solution_review_pauses_without_certifying_claim(store):
    def omit(backend, payload, context, kwargs):
        payload["solution_reviews"] = []
    backend = CampaignBackend(supervision=omit)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.PAUSED
    assert "Review every complete" in run.last_error
    assert run.native.solve_team.campaign.accepted_candidate_id is None
    assert not run.native.solve_team.campaign.candidate_reviews
    assert run.candidates[-1].level == Level.CLAIMED


def test_receipt_recovery_does_not_repeat_model_or_usage(store, monkeypatch):
    backend = CampaignBackend()
    engine, created = setup(store, backend)
    original = store.save
    crashed = False

    def crash(run, event, **details):
        nonlocal crashed
        original(run, event, **details)
        if event == "solve_signal_recorded" and details.get("role") == "research" and not crashed:
            crashed = True
            raise RuntimeError("Simulated crash after checkpoint commit")

    monkeypatch.setattr(store, "save", crash)
    paused = engine.drive(created.id)
    assert paused.state == State.FAILED
    monkeypatch.setattr(store, "save", original)
    run = engine.resume(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert backend.research_turns == 1 and len(run.candidates) == 1
    assert run.usage.measured_calls == len(backend.calls) == 3


def test_proof_graph_reviews_retraction_and_dependency_invalidation(store):
    engine, run = setup(store, CampaignBackend())
    workspace = store.run_dir(run.id) / "workspace"
    workspace.mkdir(exist_ok=True)
    board = SolveBoard(store, run.id)
    board.publish("one", "algebra", Message(id="base", kind="result", title="Base", body="Base lemma", theorem=theorem()), workspace)
    board.publish("two", "algebra", Message(id="derived", kind="result", title="Derived", body="Use base", theorem=theorem(), depends_on=["one:base"]), workspace)
    for key in ["one:base", "two:derived"]:
        snapshot = {m["key"]: m["content_sha256"] for m in board.messages()}
        board.review(BoardReview(key=key, content_sha256=snapshot[key], verdict="accepted", rationale="Definition and hypotheses checked", checked_steps=["definition"]), "review-1", snapshot_hashes=snapshot)
    assert all(m["standing"] == "supervisor_accepted" for m in board.messages())
    board.publish("one", "algebra", Message(id="retract", kind="retraction", title="Retract", body="Gap found", target="one:base"), workspace)
    assert board.messages()[1]["standing"] == "needs_recheck"
    graph = board.graph()
    assert [{k: e[k] for k in ("from", "to", "kind")} for e in graph["edges"]] == [
        {"from": "one:base", "to": "two:derived", "kind": "premise"}]
    assert graph["edges"][0]["proof_path"] == graph["nodes"][1]["path"]


def test_partial_theorem_cannot_be_accepted(store):
    _, run = setup(store, CampaignBackend())
    board, workspace = SolveBoard(store, run.id), store.run_dir(run.id) / "workspace"
    board.publish("one", "algebra", Message(id="gap", kind="result", title="Gap", body="Open case",
                  theorem={**theorem(), "remaining_obligations": ["Unknown case"]}), workspace)
    message = board.messages()[0]
    with pytest.raises(ValueError, match="remaining obligations"):
        board.review(BoardReview(key=message["key"], content_sha256=message["content_sha256"],
                                 verdict="accepted", rationale="Bad approval", checked_steps=["definition"]),
                     "review-1", snapshot_hashes={message["key"]: message["content_sha256"]})


def test_periodic_board_review_is_requested_without_killing_primary(store):
    requested = threading.Event()

    def research(backend, author, workspace, kwargs, turn):
        atomic_write(workspace / "outbox" / "lemma.json", json_text({
            "id": "lemma", "kind": "result", "title": "Identity", "body": "Proof attached inline",
            "theorem": theorem(),
        }))
        end = time.monotonic() + 5
        while time.monotonic() < end:
            control = workspace / "bulletin/control.json"
            if control.exists() and json.loads(control.read_text())["supervisor_review_requested"]:
                assert not kwargs["cancelled"]()
                requested.set()
                break
            time.sleep(0.02)
        assert requested.is_set()

    backend = CampaignBackend(research=research)
    engine, created = setup(store, backend)
    created.config["solve"]["board_review_interval_seconds"] = 0.05
    store.save(created, "test_configured")
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert requested.is_set()
    assert "primary:lemma" in backend.calls[-1]["prompt"]


def test_iteration_slots_reserve_final_review(store):
    backend = CampaignBackend(agents=3, complete=False)
    engine, created = setup(store, backend, calls=4, parallel=3)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert len(backend.calls) == run.iteration == 4
    assert backend.research_turns == 2
    assert "Purpose: closing" in backend.calls[-1]["prompt"]


def test_explicit_stop_still_cancels_without_launching_review(store):
    def research(backend, author, workspace, kwargs, turn):
        atomic_write(workspace.parent / "stop.requested", "stop")
        end = time.monotonic() + 5
        while not kwargs["cancelled"]() and time.monotonic() < end:
            time.sleep(0.01)
        assert kwargs["cancelled"]()
    backend = CampaignBackend(research=research)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.CANCELLED and run.stop_reason == "Stopped by user"
    assert len(backend.calls) == 2


def test_stop_keeps_the_worker_conversation_for_a_later_resume(store):
    class Stoppable(CampaignBackend):
        stopped = False

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "Task: SOLVE global supervision" in prompt or self.stopped:
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            self.stopped = True
            self.calls.append({"author": "primary", "session": kwargs.get("session_id"), "prompt": prompt})
            kwargs["on_session"]("session-primary")
            atomic_write(workspace.parent / "stop.requested", "stop")
            end = time.monotonic() + 5
            while not kwargs["cancelled"]() and time.monotonic() < end:
                time.sleep(0.01)
            return BackendResult(BackendStatus.INTERRUPTED, invoked=True, session_id="session-primary",
                                 error="Stop requested or total wall-time budget reached")

    backend = Stoppable()
    engine, created = setup(store, backend)
    stopped = engine.drive(created.id)
    assert stopped.state == State.CANCELLED and stopped.stop_reason == "Stopped by user"
    assert stopped.last_error is None and not stopped.candidates
    worker = stopped.native.solve_team.workers["primary"]
    assert (worker.session_id, worker.state, worker.turns) == ("session-primary", "interrupted", 1)
    assert not stopped.native.solve_team.active_attempts
    resumed = engine.resume(created.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    # The cancelled turn is reviewed as an unsolved signal, then the same conversation goes on.
    assert [c["session"] for c in backend.calls if c["author"] == "primary"] == [None, "session-primary"]
    assert [s["status"] for s in resumed.native.solve_team.campaign.signals] == ["unsolved", "claimed_complete"]
    assert resumed.usage.unknown_calls == 1 and resumed.iteration == len(backend.calls) == 5
    assert resumed.native.solve_team.campaign.accepted_candidate_id == resumed.candidates[-1].id


def test_objection_requires_explicit_resolution_then_invalidates_dependents(store):
    _, run = setup(store, CampaignBackend())
    board, workspace = SolveBoard(store, run.id), store.run_dir(run.id) / "workspace"
    board.publish("one", "algebra", Message(id="base", kind="result", title="Base", body="Identity", theorem=theorem()), workspace)
    board.publish("two", "algebra", Message(id="gap", kind="objection", title="Boundary", body="Check zero", target="one:base"), workspace)
    snapshot = {m["key"]: m["content_sha256"] for m in board.messages()}
    review = BoardReview(key="one:base", content_sha256=snapshot["one:base"], verdict="accepted",
                         rationale="Zero satisfies the same defining equation", checked_steps=["definition"])
    with pytest.raises(ValueError, match="outstanding objection"):
        board.review(review, "review-1", snapshot_hashes=snapshot)
    review.addressed_objections = ["two:gap"]
    board.review(review, "review-1", snapshot_hashes=snapshot)
    assert board.messages()[0]["standing"] == "supervisor_accepted"
    # Same receipt can be replayed without duplicating its review or charge.
    board.review(review, "review-1", snapshot_hashes=snapshot)
    board.publish("two", "algebra", Message(id="gap-2", kind="objection", title="Domain", body="Check domain", target="one:base"), workspace)
    assert board.messages()[0]["standing"] == "needs_recheck"


def test_mixed_slot_sessions_and_supervisor_use_pinned_routes(store, monkeypatch):
    from matharcs.config import AgentSlot, BackendConfig, ChatConfig, SolveConfig

    scripted = CampaignBackend(agents=2)
    routes = []

    class Routed:
        def __init__(self, settings):
            self.settings = settings

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            routes.append((workspace.name, self.settings.mode, self.settings.model,
                           self.settings.codex_identity, kwargs.get("session_id")))
            return scripted.invoke_native(prompt, directory, workspace, timeout, **kwargs)

    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend", lambda settings, root: Routed(settings))
    config = Config(solve=SolveConfig(parallel_agents=2, agent_slots=[
        AgentSlot(id="primary-route", backend=BackendConfig(model="codex-model")),
        AgentSlot(id="api-route", backend=BackendConfig(mode="chat", model="api-model",
                  chat=ChatConfig(api_key_env="TEST_UNSET_API_ROUTE_KEY"))),
    ]))
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, Problem(id="mixed", title="Mixed", statement=theorem()["statement"]), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    assert all(mode == "codex" and identity == "primary-route" for name, mode, _, identity, _ in routes
               if name in {"supervisor", "workspace"})
    assert any(name == "slot-api-route" and mode == "chat" and model == "api-model"
               for name, mode, model, _, _ in routes)
    assert run.native.solve_team.workers["slot-api-route"].response_id == "session-slot-api-route"
    assert run.native.solve_team.supervisor_session_id == "session-supervisor"


def test_completed_search_evidence_uses_its_actual_receipt(store):
    class Searching(CampaignBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            result = super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            if workspace.name == "workspace":
                result.runtime = {"source_urls": ["https://example.org/theorem"], "search_queries": ["addition definition"]}
            return result
    engine, created = setup(store, Searching())
    run = engine.drive(created.id)
    research = next(h for h in run.native.history if h["role"] == "research")
    assert run.observations and all(o["artifact"] == research["events"] for o in run.observations)


def test_full_budget_option_continues_after_supervisor_acceptance(store, monkeypatch):
    from matharcs.runtime import budget

    expired = threading.Event()
    original = budget.remaining
    monkeypatch.setattr(budget, "remaining", lambda run, config: 0 if expired.is_set() else original(run, config))

    def research(backend, author, workspace, kwargs, turn):
        if turn == 2:
            expired.set()

    backend = CampaignBackend(research=research)
    engine, created = setup(store, backend)
    created.config["budget"]["solve_until_budget_exhausted"] = True
    store.save(created, "test_full_budget")
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert backend.research_turns == 2 and len(backend.calls) == 5
    assert run.native.solve_team.campaign.accepted_candidate_id == run.candidates[-1].id


def test_concluded_solve_without_an_accepted_proof_can_be_extended_in_the_same_session(store):
    backend = CampaignBackend(complete=False)
    engine, created = setup(store, backend, calls=4)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED and run.native.solve_team.campaign.closed
    assert [c["author"] for c in backend.calls] == ["supervisor", "primary", "supervisor", "supervisor"]
    first = run.candidates[0]
    # Without a new direction a completed task is left as it is.
    assert engine.resume(run.id).iteration == 4 and len(backend.calls) == 4
    config = Config.model_validate(run.config)
    config.budget.max_iterations = 7
    resumed = engine.resume(run.id, config=config, message="Investigate the boundary case first.")
    assert resumed.state == State.COMPLETED and resumed.iteration == 7, resumed.last_error
    review, research, closing = backend.calls[4:]
    assert (review["author"], research["author"], closing["author"]) == ("supervisor", "primary", "supervisor")
    assert "User direction: Investigate the boundary case first." in review["prompt"]
    assert research["session"] == "session-primary"
    assert "Additional user direction:\nInvestigate the boundary case first." in research["prompt"]
    assert review["session"] == closing["session"] == "session-supervisor"
    assert "Purpose: closing" in closing["prompt"]
    # Everything saved before the extension is still there.
    assert resumed.candidates[0] == first and len(resumed.candidates) == 2
    assert len(resumed.native.solve_team.campaign.signals) == 2


def test_accepted_solve_can_be_extended_with_a_new_direction_in_the_same_session(store):
    backend = CampaignBackend()
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED and backend.research_turns == 1
    first = run.candidates[0]
    assert run.native.solve_team.campaign.accepted_candidate_id == first.id
    before = len(backend.calls)
    resumed = engine.resume(run.id, message="Investigate a generalization")
    assert resumed.state == State.COMPLETED, resumed.last_error
    research = [c for c in backend.calls if c["author"] == "primary"]
    assert [c["session"] for c in research] == [None, "session-primary"]
    assert "Additional user direction:\nInvestigate a generalization" in research[-1]["prompt"]
    # The supervisor is told the earlier acceptance stands on record but does not end the work...
    reviews = [c["prompt"] for c in backend.calls[before:] if c["author"] == "supervisor"]
    assert "accepted before this direction was given" in reviews[0]
    assert "User direction: Investigate a generalization" in reviews[0]
    # ...until it accepts a result under the new direction: one plan, then the review that ends it.
    assert len(reviews) == 2 and "Purpose: closing" not in reviews[-1]
    # Nothing is rewritten: the first result keeps its level, the newer accepted one is selected.
    campaign = resumed.native.solve_team.campaign
    assert [(c.id == first.id, c.level) for c in resumed.candidates] == [
        (True, Level.TEAM_ACCEPTED), (False, Level.TEAM_ACCEPTED)]
    assert campaign.accepted_candidate_id == resumed.candidates[-1].id != first.id
    assert campaign.reopened_reviews == 1 and len(campaign.candidate_reviews) == 2
    assert resumed.stop_reason.startswith("Solve concluded: the supervisor accepted a complete proof")


def test_work_cut_short_by_a_limit_continues_once_the_limit_is_raised(store):
    backend = CampaignBackend(complete=False)
    engine, created = setup(store, backend, calls=4)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED and "partial results" in run.stop_reason
    assert run.iteration == 4 and not run.native.solve_team.campaign.accepted_candidate_id
    turns, calls = backend.research_turns, len(backend.calls)
    # With the same limits there is no room: nothing is called and nothing changes.
    assert engine.resume(run.id).updated_at == run.updated_at and len(backend.calls) == calls
    raised = Config.model_validate(run.config)
    raised.budget.max_iterations = 8
    resumed = engine.resume(run.id, raised)
    assert resumed.state == State.COMPLETED and resumed.iteration == 8
    assert backend.research_turns > turns
    # The same conversations continue; no direction was invented and no review is discounted.
    sessions = {call["author"]: call["session"] for call in backend.calls[calls:]}
    assert sessions == {"supervisor": "session-supervisor", "primary": "session-primary"}
    assert resumed.native.steering is None and resumed.native.solve_team.campaign.reopened_reviews == 0
    assert "partial results" in resumed.stop_reason


def test_raising_a_limit_does_not_reopen_work_that_ended_with_an_accepted_result(store):
    backend = CampaignBackend()
    engine, created = setup(store, backend, calls=6)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED and run.native.solve_team.campaign.accepted_candidate_id
    calls = len(backend.calls)
    raised = Config.model_validate(run.config)
    raised.budget.max_iterations = 30
    assert engine.resume(run.id, raised).updated_at == run.updated_at and len(backend.calls) == calls


def test_extension_ends_when_the_supervisor_reviews_the_accepted_result_again(store):
    """The supervisor may decide the direction is already met: a fresh review of the same exact version."""
    def reconsider(backend, payload, context, kwargs):
        if "accepted before this direction was given" in backend.calls[-1]["prompt"]:
            earlier = context["candidate_reviews"][-1]
            payload["groups"] = []
            payload["solution_reviews"] = [{
                key: earlier[key] for key in ("candidate_id", "candidate_sha256", "verdict",
                                              "original_problem_coverage", "rationale", "checks",
                                              "remaining_obligations")}]

    backend = CampaignBackend(supervision=reconsider)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED
    resumed = engine.resume(run.id, message="Is the boundary case covered?")
    assert resumed.state == State.COMPLETED, resumed.last_error
    campaign = resumed.native.solve_team.campaign
    # No new research was bought; the same version was reviewed twice, the second time on request.
    assert backend.research_turns == 1 and len(resumed.candidates) == 1
    assert [r["candidate_id"] for r in campaign.candidate_reviews] == [resumed.candidates[0].id] * 2
    assert campaign.accepted_candidate_id == resumed.candidates[0].id


def test_a_plan_without_a_fresh_review_cannot_close_reopened_work(store):
    """An empty plan after a new direction is refused: the old acceptance alone ends nothing."""
    def idle(backend, payload, context, kwargs):
        if "accepted before this direction was given" in backend.calls[-1]["prompt"]:
            payload["groups"] = []

    backend = CampaignBackend(supervision=idle)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    resumed = engine.resume(run.id, message="Investigate a generalization")
    assert resumed.state == State.PAUSED and "bounded capacity plan" in resumed.last_error
    assert backend.research_turns == 1
    # The record still says what was established before.
    assert resumed.native.solve_team.campaign.accepted_candidate_id == resumed.candidates[0].id


def test_supervisor_cannot_silently_skip_queued_theorems(store):
    def research(backend, author, workspace, kwargs, turn):
        atomic_write(workspace / "outbox" / "lemma.json", json_text({
            "id": "lemma", "kind": "result", "title": "Identity", "body": "Proof attached inline", "theorem": theorem(),
        }))

    def omit(backend, payload, context, kwargs):
        payload["board_reviews"] = []

    backend = CampaignBackend(research=research, supervision=omit)
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.PAUSED and "queued board theorem" in run.last_error
    assert not run.native.solve_team.campaign.candidate_reviews


def test_a_quota_failure_lets_the_peer_finish_without_account_fallback(store):
    class Limited(CampaignBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "global supervision" not in prompt and workspace.name == "workspace":
                kwargs["on_session"]("session-primary")
                return BackendResult(BackendStatus.RATE_LIMITED, invoked=True,
                                     error="Scripted quota exhausted", usage={"input_tokens": 1, "output_tokens": 1})
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    backend = Limited(agents=2)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    # Every candidate is the peer's own: nothing of the limited seat's moved to it.
    assert run.candidates and all(c.level in (Level.CLAIMED, Level.TEAM_ACCEPTED) for c in run.candidates)
    assert [call["author"] for call in backend.calls].count("primary") == 0  # its turn never reached a model
    assert run.native.solve_team.workers["primary"].state == "limited"
    assert not run.native.solve_team.active_attempts


def test_when_every_seat_is_limited_the_team_pauses_and_a_resume_tries_them_again(store):
    class Limited(CampaignBackend):
        limited = True

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "global supervision" not in prompt and self.limited:
                kwargs["on_session"]("session-" + ("primary" if workspace.name == "workspace" else workspace.name))
                return BackendResult(BackendStatus.RATE_LIMITED, invoked=True, error="Scripted quota exhausted")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    backend = Limited(agents=2)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    # Stopped before another supervision call: nothing could progress.
    assert run.state == State.RATE_LIMITED and "Scripted quota exhausted" in run.last_error
    assert [call["author"] for call in backend.calls] == ["supervisor"]
    assert {w.state for w in run.native.solve_team.workers.values()} == {"limited"}
    backend.limited = False  # the accounts have recovered
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert {"primary"} <= {call["author"] for call in backend.calls}


def test_each_worker_finds_its_earlier_answers_in_its_own_workspace(store):
    def hesitate(backend, payload, context, kwargs):
        if backend.research_turns <= 2:  # Send both workers back once.
            for review in payload["solution_reviews"]:
                review.update(verdict="needs_work", original_problem_coverage="partial",
                              remaining_obligations=["Explain n=0"])
                review["checks"][0]["status"] = "gap"

    backend = CampaignBackend(agents=2, supervision=hesitate)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    research = [call for call in backend.calls if call["author"] != "supervisor"]
    assert len({call["author"] for call in research}) == 2
    saved = {}
    for call in research:
        task = re.search(r"(?m)^task_id: (.+)$", call["prompt"])[1]
        saved.setdefault(call["workspace"], set()).add(task + ".md")
    # The prompt points a returning worker at research-history/ in ITS workspace: exactly its
    # own answers are there, and nobody else's.
    for workspace, own in saved.items():
        assert {path.name for path in (workspace / "research-history").iterdir()} == own
    later = [call for call in research if call["session"]]
    assert later and all("research-history/" in call["prompt"] for call in later)


def test_peers_answers_reach_a_worker_through_the_board_not_through_another_workspace(store):
    backend = CampaignBackend(agents=2)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    answers = {item["worker_id"]: (store.run_dir(run.id) / item["answer"]).read_text()
               for item in run.native.history if item["role"] == "research"}
    workspaces = {call["workspace"] for call in backend.calls}
    assert len(answers) == 2 and len(workspaces) == 3  # two workers and the supervisor, one directory each
    board = SolveBoard(store, run.id)
    for workspace in workspaces:
        board.project(workspace)  # As the controller does before every turn.
        materials = {path.read_text() for path in (workspace / "bulletin/materials").glob("*.txt")}
        assert set(answers.values()) <= materials
    # No prompt sends an agent out of its own workspace.
    assert not [call["author"] for call in backend.calls if "../" in call["prompt"]]


def test_a_paused_team_is_named_after_its_real_cause_not_the_first_peer_to_return(store):
    """One worker is cut short, then its peer reaches its quota: state and reason must agree."""
    barrier = threading.Barrier(2)

    class Mixed(CampaignBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "global supervision" in prompt:
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            barrier.wait(timeout=5)
            usage = {"input_tokens": 1, "output_tokens": 1}
            if workspace.name == "workspace":
                return BackendResult(BackendStatus.INTERRUPTED, invoked=True, usage=usage,
                                     error="Scripted turn cut short")
            deadline = time.monotonic() + 5
            while not kwargs["cancelled"]() and time.monotonic() < deadline:
                time.sleep(0.01)
            return BackendResult(BackendStatus.RATE_LIMITED, invoked=True, usage=usage,
                                 error="Scripted quota exhausted")

    engine, created = setup(store, Mixed(agents=2), parallel=2)
    run = engine.drive(created.id)
    # The interruption is what stopped the team; the peer that reached its quota only sat out.
    assert (run.state, run.last_error, run.stop_reason) == (
        State.PAUSED, "Agent agent: Scripted turn cut short", "Agent agent: Scripted turn cut short")
    assert [entry["status"] for entry in run.native.history] == ["COMPLETED", "INTERRUPTED", "RATE_LIMITED"]


class Overrunning(CampaignBackend):
    """A supervisor whose first ``overruns`` turns end at their deadline without a checkpoint."""

    overruns = 1

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        if "Task: SOLVE global supervision" in prompt and self.overruns:
            self.overruns -= 1
            self.calls.append({"author": "supervisor", "session": kwargs.get("session_id"), "prompt": prompt,
                               "directory": directory, "workspace": workspace, "timeout": timeout})
            kwargs["on_session"]("session-supervisor")
            time.sleep(timeout + 0.02)
            return BackendResult(BackendStatus.INTERRUPTED, invoked=True, session_id="session-supervisor",
                                 error="Native turn time budget reached; resume the same session")
        return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)


def overrun_setup(store, backend):
    config = pooled(Config())
    config.solve.supervisor_timeout_seconds = 0.05
    config.budget.max_iterations, config.budget.max_wall_time_minutes = 20, 3
    engine = Orchestrator(store, backend)
    return engine, engine.create(config, Problem(id="identity", title="Identity", statement=theorem()["statement"]),
                                 workflow=Workflow.SOLVE)


def test_a_supervisor_that_reaches_its_deadline_is_asked_once_more_in_the_same_conversation(store):
    """Its conversation holds the work it did; one missed deadline must not stall the team."""
    backend = Overrunning()
    engine, created = overrun_setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    supervision = [entry for entry in run.native.history if entry["role"] == "supervision"]
    assert [entry["status"] for entry in supervision][:2] == ["INTERRUPTED", "COMPLETED"]
    assert supervision[0]["overran_deadline"] is True and "overran_deadline" not in supervision[1]
    first, second = [call for call in backend.calls if call["author"] == "supervisor"][:2]
    assert "reached its deadline" not in first["prompt"]
    assert "reached its deadline before it returned a checkpoint" in second["prompt"]
    assert second["session"] == "session-supervisor"  # the same conversation, not a fresh one
    assert run.native.solve_team.campaign.supervision_overruns == 0
    assert run.iteration == len(backend.calls)  # the missed turn is still a charged call


def test_a_second_missed_deadline_in_a_row_pauses_the_run_until_the_user_resumes(store):
    backend = Overrunning()
    backend.overruns = 2
    engine, created = overrun_setup(store, backend)
    run = engine.drive(created.id)
    reason = "Agent agent: Native turn time budget reached; resume the same session"
    assert (run.state, run.stop_reason, run.last_error) == (State.PAUSED, reason, reason)
    assert [call["author"] for call in backend.calls] == ["supervisor", "supervisor"]
    assert run.native.solve_team.campaign.supervision_overruns == 2
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert "reached its deadline" in backend.calls[2]["prompt"]
    assert resumed.native.solve_team.campaign.supervision_overruns == 0


def test_a_stop_during_supervision_is_not_mistaken_for_a_missed_deadline(store):
    class Stopped(CampaignBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "Task: SOLVE global supervision" in prompt:
                (directory.parents[2] / "stop.requested").touch()
                time.sleep(timeout + 0.02)
                return BackendResult(BackendStatus.INTERRUPTED, invoked=True,
                                     error="Stop requested or total wall-time budget reached")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    backend = Stopped()
    engine, created = overrun_setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.CANCELLED and run.stop_reason == "Stopped by user"
    assert run.native.solve_team.campaign.supervision_overruns == 0
    assert "overran_deadline" not in run.native.history[0]


def test_a_refusal_names_every_agent_that_reported_it_in_one_sentence(store):
    """Two seats refused in the same breath: the reason is said once and names both."""
    barrier = threading.Barrier(2)

    class Refused(CampaignBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "global supervision" in prompt:
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            barrier.wait(timeout=5)
            return BackendResult(BackendStatus.FAILED, invoked=True,
                                 error="This account cannot be used here. (restricted, HTTP 400)")

    engine, created = setup(store, Refused(agents=2), parallel=2)
    run = engine.drive(created.id)
    reason = "Agents agent, agent (seat agent-2): This account cannot be used here. (restricted, HTTP 400)"
    assert (run.state, run.stop_reason, run.last_error) == (State.PAUSED, reason, reason)
    # Said once in the record, under the heading for a stop rather than as an outcome.
    record = (store.run_dir(run.id) / "report.md").read_text()
    assert record.count("This account cannot be used here.") == 1
    assert f"**Why it stopped.** {reason}" in record and "**Outcome.**" not in record


def test_a_stop_is_not_an_error_but_a_provider_failure_beside_it_stays_visible(store):
    barrier = threading.Barrier(2)

    class Failing(CampaignBackend):
        fail = True

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "global supervision" in prompt:
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            barrier.wait(timeout=5)
            usage = {"input_tokens": 1, "output_tokens": 1}
            if workspace.name == "workspace":
                engine._stop_file(created).write_text("Explicit user stop")
                if self.fail:
                    return BackendResult(BackendStatus.FAILED, invoked=True, usage=usage,
                                         error="Scripted authentication failure")
            deadline = time.monotonic() + 5
            while not kwargs["cancelled"]() and time.monotonic() < deadline:
                time.sleep(0.01)
            return BackendResult(BackendStatus.INTERRUPTED, invoked=True, usage=usage, error="Interrupted")

    backend = Failing(agents=2)
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert (run.state, run.stop_reason) == (State.CANCELLED, "Stopped by user")
    assert run.last_error == "Agent agent: Scripted authentication failure"
    # Without a provider failure, turns cut short by the stop itself leave no error behind.
    barrier, backend = threading.Barrier(2), Failing(agents=2)
    backend.fail = False
    engine, created = setup(store, backend, parallel=2)
    run = engine.drive(created.id)
    assert (run.state, run.stop_reason, run.last_error) == (State.CANCELLED, "Stopped by user", None)


def test_pending_responses_retrieved_once_and_research_not_resubmitted(store):
    class Pending(CampaignBackend):
        recoveries = 0

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            result = super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            if workspace.name == "workspace":
                self.final_result = result
                return replace(result, status=BackendStatus.INTERRUPTED, pending=True, text="",
                               error="Existing remote response pending", usage={})
            return result

        def recover_native(self, directory, timeout, **kwargs):
            self.recoveries += 1
            return self.final_result

    backend = Pending()
    engine, created = setup(store, backend, mode="chat")
    assert created.mode == "chat" and created.config["solve"]["agent_slots"][0]["backend"]["mode"] == "chat"
    run = engine.drive(created.id)
    assert run.state == State.PAUSED and run.iteration == 1
    assert len(run.native.solve_team.active_attempts) == 1 and not run.candidates
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert backend.recoveries == backend.research_turns == 1
    assert resumed.usage.measured_calls == len(backend.calls) == 3
    assert not resumed.native.solve_team.active_attempts and len(resumed.candidates) == 1


def test_resume_resolves_legacy_unsubmitted_call_without_charging_or_repausing(store):
    class Unsubmitted(CampaignBackend):
        failed = False
        recoveries = 0

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if workspace.name == "workspace" and not self.failed:
                self.failed = True
                return BackendResult(BackendStatus.FAILED, invoked=True, pending=True,
                                     error="Chat API ConnectError; artifacts preserved; no automatic retry")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

        def recover_native(self, directory, timeout, **kwargs):
            self.recoveries += 1
            return BackendResult(BackendStatus.FAILED,
                                 runtime={"creation_status": "not_submitted"},
                                 error="Recovered a connection failure before request submission")

    backend = Unsubmitted()
    engine, created = setup(store, backend, mode="chat")
    run = engine.drive(created.id)
    assert run.state == State.PAUSED and len(run.native.solve_team.active_attempts) == 1
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert backend.recoveries == backend.research_turns == 1
    assert resumed.iteration == resumed.usage.measured_calls == len(backend.calls)
    assert resumed.usage.unknown_calls == 0
    assert not resumed.native.solve_team.active_attempts


def test_a_supervision_block_opened_in_the_prompts_own_words_does_not_pause_the_run(store):
    # The prompt asks for "one fenced ```solve-supervision JSON block"; a real model opened it
    # with exactly that line, and the run paused on a block it had in fact returned.
    class Worded(CampaignBackend):
        def invoke_native(self, prompt, *args, **kwargs):
            result = super().invoke_native(prompt, *args, **kwargs)
            return replace(result, text=result.text.replace("```solve-supervision\n", "```solve-supervision JSON\n"))

    engine, run = setup(store, Worded())
    finished = engine.drive(run.id)
    assert finished.state == State.COMPLETED, finished.last_error


@pytest.mark.parametrize("full_budget", [True, False])
def test_seats_keep_working_while_a_complete_claim_awaits_review_only_on_the_full_budget(store, full_budget):
    """Accepting a claim ends an ordinary run, so research waits for that review. With the full
    budget the run goes on after an acceptance anyway, and an idle seat must not wait for it."""
    peer_resumed, observed = threading.Event(), []

    def research(backend, author, workspace, kwargs, turn):
        if author != "primary" and sum(c["author"] == author for c in backend.calls) == 2:
            peer_resumed.set()

    def supervision(backend, payload, context, kwargs):
        if payload["solution_reviews"] and not observed:
            # The first review of the claims: does the idle peer go on meanwhile?
            observed.append(peer_resumed.wait(3 if full_budget else 0.5))

    backend = CampaignBackend(agents=2, research=research, supervision=supervision)
    engine, created = setup(store, backend, parallel=2, calls=8)
    created.config["budget"]["solve_until_budget_exhausted"] = full_budget
    store.save(created, "test_full_budget")
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert observed == [full_budget]
    continued = [h for h in run.native.history
                 if h.get("dispatch_reason") == "autonomous_continuation_while_review_pending"]
    assert bool(continued) == full_budget
