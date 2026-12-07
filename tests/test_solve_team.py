"""Real orchestration with deterministic native agents; no credentials/model billing."""

import json
import re
import threading
import time
from dataclasses import replace

import agents
import pytest

from matharcs.config import Config, TeamConfig
from matharcs.models import Level, Problem, State, Workflow
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.attempts import bounded_backend
from matharcs.solve.board import Message, SolveBoard
from matharcs.storage.core import atomic_write, json_text
from matharcs.web.service import ResumeRequest, StartRequest, WebService


def problem():
    return Problem(id="addition", title="Addition", statement="For every natural n, n + 0 = n.")


def supervising(prompt):
    return bool(re.search(r"(?m)^Task: (SOLVE|FORMALIZE) global supervision", prompt))


class TeamBackend(agents.TeamBackend):
    """The shared scripted team (tests/agents.py), observed more closely.

    ``plans`` scripts the supervisor's groups turn by turn (the last one repeats),
    ``synchronize`` holds the first two researchers inside their calls together, and
    ``peak`` is the largest number of researchers that were ever working at once.
    Every researcher also posts a small checked lemma with a source file to the board.
    """

    def __init__(self, *, complete=True, plans=None, synchronize=False, seats=2, **options):
        super().__init__(complete=complete, agents=seats, research=self.work, supervision=self.plan,
                         **options)
        self.plans, self.planning = plans, 0
        self.active, self.peak = 0, 0
        self.barrier = threading.Barrier(2) if synchronize else None

    def plan(self, backend, payload, context, kwargs):
        if self.plans:
            payload["groups"] = self.plans[min(self.planning, len(self.plans) - 1)]
        self.planning += 1

    def work(self, backend, author, workspace, kwargs, turn):
        if self.barrier and turn <= 2:
            self.barrier.wait(timeout=5)
        atomic_write(workspace / "lemma.md", "By the defining equation of addition, n + 0 = n.")
        atomic_write(workspace / "outbox" / f"lemma-{turn}.json", json_text({
            "id": f"lemma-{turn}", "kind": "result", "title": "Addition lemma",
            "body": "Check the defining equation.", "artifacts": ["lemma.md"],
            "check_status": "author_checked",
        }))

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        if supervising(prompt):
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
        finally:
            with self.lock:
                self.active -= 1


def setup(store, backend, *, calls=8, parallel=2, mode="codex"):
    config = Config()
    config.backend.mode = mode
    # The task names no agents, so its seats are sessions of the pool's agent on this route.
    agents.pooled(config)
    config.solve.parallel_agents = parallel
    config.budget.max_iterations = calls
    engine = Orchestrator(store, backend)
    return engine, engine.create(config, problem(), workflow=Workflow.SOLVE)


def by(backend, author):
    return [call for call in backend.calls if call["author"] == author]


def research(run):
    return [entry for entry in run.native.history if entry["role"] == "research"]


def test_parallel_cap_candidates_and_separate_supervisor_accounting(store):
    backend = TeamBackend(synchronize=True)
    engine, created = setup(store, backend)
    assert [slot["id"] for slot in created.config["solve"]["agent_slots"]] == ["agent", "agent-2"]
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    supervision = by(backend, "supervisor")
    # Both seats worked at once, exactly once each; the plan and the review(s) are supervision.
    assert backend.peak == 2 and backend.research_turns == 2 and len(supervision) in {2, 3}
    assert len(run.candidates) == 2 and {c.level for c in run.candidates} == {Level.TEAM_ACCEPTED}
    assert run.iteration == run.usage.measured_calls == len(backend.calls)
    assert run.usage.input_tokens == 10 * len(backend.calls)
    team = run.native.solve_team
    assert team.supervisor_usage.input_tokens == 10 * len(supervision)
    assert team.supervisor_usage.measured_calls == len(supervision)
    assert not team.active_attempts
    assert {worker.id: (worker.slot_id, worker.session_id, worker.turns) for worker in team.workers.values()} == {
        "primary": ("agent", "session-primary", 1),
        "slot-agent-2": ("agent-2", "session-slot-agent-2", 1),
    }
    assert team.supervisor_session_id == "session-supervisor" and run.native.solver_session_id is None
    assert {call["workspace"].relative_to(store.run_dir(run.id)).as_posix() for call in backend.calls} == {
        "workspace", "solve-workspaces/slot-agent-2", "solve-workspaces/supervisor"}
    messages = [m for m in SolveBoard(store, run.id).messages() if m["author"] != "supervisor"]
    assert len(messages) == 4
    assert all(m["standing"] == "unverified" for m in messages)
    assert any(m["check_status"] == "author_checked" for m in messages)
    detail = WebService(store.root).detail(run.id)["team"]
    assert all("session_id" not in worker for worker in detail["workers"])
    assert detail["seats"] == 2


def test_regrouping_keeps_every_seat_and_its_conversation(store):
    backend = TeamBackend(complete=False, plans=[
        [{"id": "algebra", "agents": 2, "objective": "First route"}],
        [{"id": "algebra", "agents": 1, "objective": "Continue first route"},
         {"id": "alternative", "agents": 1, "mode": "critique", "objective": "Challenge the assumption"}],
    ])
    engine, created = setup(store, backend, calls=10)
    run = engine.drive(created.id)
    # Partial results never end the work early; the call budget does, with a closing review.
    assert run.state == State.COMPLETED, run.last_error
    assert "not accepted as solved" in run.stop_reason and "Purpose: closing" in backend.calls[-1]["prompt"]
    team = run.native.solve_team
    assert {worker.id: worker.slot_id for worker in team.workers.values()} == {
        "primary": "agent", "slot-agent-2": "agent-2"}
    assert [group.id for group in team.groups] == ["algebra", "alternative"] and team.rounds >= 2
    for author in team.workers:
        sessions = [call["session"] for call in by(backend, author)]
        assert len(sessions) >= 2 and sessions == [None] + [f"session-{author}"] * (len(sessions) - 1)
    turns = research(run)
    assert {entry["group"] for entry in turns if entry["worker_id"] == "primary"} == {"algebra"}
    assert [entry["group"] for entry in turns if entry["worker_id"] == "slot-agent-2"][0] == "algebra"
    # The second seat moved to the new group with its own conversation, not a fresh one.
    moved = next(call for call in by(backend, "slot-agent-2")
                 if "group: alternative; mode: critique" in call["prompt"])
    assert moved["session"] == "session-slot-agent-2" and "Challenge the assumption" in moved["prompt"]
    assert "Attempt 1 returned" in by(backend, "supervisor")[1]["prompt"]
    assert len(run.candidates) == backend.research_turns == len(turns)
    assert run.usage.measured_calls == len(backend.calls) <= 10


def test_supervisor_plan_cannot_exceed_the_seat_cap(store):
    backend = TeamBackend(plans=[
        [{"id": "oversized", "agents": 10, "objective": "Too many"}],
        [{"id": "bounded", "agents": 2, "objective": "Within the cap"}],
    ])
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.PAUSED
    assert "exceeds the configured seat/group limits" in run.last_error
    # The refused plan started nobody.
    assert len(backend.calls) == 1 and backend.peak == 0 and not run.native.solve_team.workers
    resumed = engine.resume(created.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert "exceeds the configured seat/group limits" in backend.calls[1]["prompt"]
    assert backend.peak <= 2 and set(resumed.native.solve_team.workers) == {"primary", "slot-agent-2"}


def test_durable_peer_receipt_replays_without_repeating_or_double_charging(store, monkeypatch):
    backend = TeamBackend(synchronize=True)
    engine, created = setup(store, backend)
    original_save = store.save
    crashed = []

    def crash_after_commit(run, event, **details):
        original_save(run, event, **details)
        if event == "solve_signal_recorded" and details.get("role") == "research" and not crashed:
            crashed.append(True)
            raise RuntimeError("simulated crash after the first durable signal")

    monkeypatch.setattr(store, "save", crash_after_commit)
    paused = engine.drive(created.id)
    assert paused.state == State.FAILED
    # One researcher's result was committed; its peer's receipt is on disk, not yet consumed.
    assert len(paused.candidates) == 1 and len(paused.native.solve_team.active_attempts) == 1
    assert paused.usage.measured_calls == 2 and backend.research_turns == 2
    monkeypatch.setattr(store, "save", original_save)
    resumed = engine.resume(created.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert backend.research_turns == 2 and resumed.usage.measured_calls == len(backend.calls)
    assert len(resumed.candidates) == 2 and not resumed.native.solve_team.active_attempts
    assert {worker.turns for worker in resumed.native.solve_team.workers.values()} == {1}


def test_hosted_pending_response_recovers_without_resubmitting_or_losing_peer_receipts(store):
    class PendingBackend(TeamBackend):
        ready = False

        def pending(self):
            return replace(self.final_result, status=BackendStatus.INTERRUPTED, pending=True,
                           text="Partial streamed derivation", usage={}, error="Pending remote response")

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            result = super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            if workspace.name != "workspace":
                return result
            self.final_result = result
            return self.pending()

        def recover_native(self, directory, timeout, **kwargs):
            kwargs["on_session"]("session-primary")
            return self.final_result if self.ready else self.pending()

    backend = PendingBackend(synchronize=True)
    engine, created = setup(store, backend, mode="chat")
    run = engine.drive(created.id)
    assert run.state == State.PAUSED and run.iteration == 2
    assert len(run.candidates) == 1 and len(run.native.solve_team.active_attempts) == 1
    assert run.native.active_attempt is None
    messages = SolveBoard(store, run.id).messages()
    waiting = engine.resume(run.id)
    assert waiting.state == State.PAUSED and waiting.iteration == 2
    assert len(backend.calls) == 3
    assert SolveBoard(store, run.id).messages() == messages
    backend.ready = True
    done = engine.resume(run.id)
    assert done.state == State.COMPLETED, done.last_error
    # Nothing was submitted again: the plan, two research turns, and one review of both claims.
    assert backend.research_turns == 2 and len(backend.calls) == 4
    assert done.iteration == done.usage.measured_calls == 4
    assert done.usage.input_tokens == 40 and len(done.candidates) == 2
    assert done.native.solve_team.workers["primary"].turns == 1
    assert done.native.solve_team.workers["primary"].response_id == "session-primary"
    assert not done.native.solve_team.active_attempts
    # The later final answer is a new immutable publication; earlier posts are untouched.
    after = SolveBoard(store, run.id).messages()
    assert len(after) > len(messages)
    assert [m["content_sha256"] for m in after[:len(messages)]] == [m["content_sha256"] for m in messages]


def test_new_hosted_conversation_imports_only_that_workers_saved_answers(store):
    from matharcs.runtime.native import NativeRunner

    engine, run = setup(store, TeamBackend(), mode="chat")
    team = NativeRunner(engine).team
    config = Config.model_validate(run.config)
    worker, peer = team.selected_workers(run, config, 2)
    for author, text in ((worker, "AN_EARLIER_ESTABLISHED_LEMMA"), (peer, "A_PEER_ONLY_DERIVATION")):
        answer = f"tasks/earlier-{author.id}/answer.md"
        run.native.history.append({"task_id": f"earlier-{author.id}", "role": "research",
                                   "worker_id": author.id, "answer": answer})
        atomic_write(store.run_dir(run.id) / answer, text)
    worker.response_id = None  # A newly started conversation cannot read the old chain.
    attempt = team.prepare_attempt(run, worker)
    board = SolveBoard(store, run.id)
    prompt = team.researcher_prompt(run, worker, attempt, config, board)
    assert "AN_EARLIER_ESTABLISHED_LEMMA" in prompt and "A_PEER_ONLY_DERIVATION" not in prompt
    # An existing response chain already holds that work; it is not pasted again.
    worker.response_id = "resp_existing_chain"
    assert "AN_EARLIER_ESTABLISHED_LEMMA" not in team.researcher_prompt(run, worker, attempt, config, board)


def test_parallel_activity_and_progress_are_visible_before_any_receipt_returns(store):
    from matharcs.models import SolveGroup
    from matharcs.runtime.native import NativeRunner
    from matharcs.telemetry.activity import ActivityReporter

    engine, run = setup(store, TeamBackend())
    run.native.solve_team.groups = [SolveGroup(id="algebra", agents=2, objective="Research")]
    coordinator = NativeRunner(engine).team
    workers = coordinator.selected_workers(run, Config.model_validate(run.config), 2)
    for worker, kind in zip(workers, ["search", "command"], strict=True):
        attempt = coordinator.prepare_attempt(run, worker)
        path = store.run_dir(run.id) / attempt["directory"]
        ActivityReporter(path).record(kind, "running", "PRIVATE_TOOL_INPUT")
        atomic_write(path / "progress.md", f"Visible work by {worker.id}")
    web = WebService(store.root)
    detail = web.detail(run.id)
    assert detail["progress"]["text"] == "Visible work by primary"
    assert detail["activity"]["current"]["kind"] in {"search", "command"}
    assert {w["activity"]["current"]["kind"] for w in detail["team"]["workers"]} == {"search", "command"}
    assert {w["id"]: w["progress"]["text"] for w in detail["team"]["workers"]} == {
        "primary": "Visible work by primary", "slot-agent-2": "Visible work by slot-agent-2"}
    archive = web.activity_archive(run.id).decode()
    assert '"search"' in archive and '"command"' in archive
    assert "PRIVATE_TOOL_INPUT" not in archive


@pytest.mark.parametrize("mode", ["codex", "chat"])
def test_every_new_researcher_receives_the_selected_problem_dossier(store, mode):
    from matharcs.models import Phase

    config = Config()
    config.backend.mode = mode
    agents.pooled(config)
    config.budget.max_iterations = 8
    config.solve.parallel_agents = 2
    backend = TeamBackend()
    engine = Orchestrator(store, backend)
    found = engine.create(config, workflow=Workflow.FIND)
    found.problem, found.shortlist = problem(), [problem()]
    found.phase, found.state = Phase.REPORT, State.COMPLETED
    atomic_write(store.run_dir(found.id) / "workspace/notes.md", "PRIOR_DISCOVERY_OBLIGATION")
    store.save(found, "selected_problem_fixture")
    created = engine.solve_discovered(config, found.id, problem().id)
    done = engine.drive(created.id)
    assert done.state == State.COMPLETED, done.last_error
    researchers = [call for call in backend.calls if call["author"] != "supervisor"]
    assert {call["author"] for call in researchers} == {"primary", "slot-agent-2"}
    for call in researchers:
        assert "user explicitly chose" in call["prompt"]
        if mode == "chat":
            assert "PRIOR_DISCOVERY_OBLIGATION" in call["prompt"]
        else:
            assert (call["workspace"] / "discovery-context/workspace/notes.md").read_text() == "PRIOR_DISCOVERY_OBLIGATION"


def test_single_seat_is_still_a_supervised_team(store):
    backend = TeamBackend(seats=1)
    engine, created = setup(store, backend, parallel=1)
    # A workspace that already has an outbox is reused as it is.
    (store.run_dir(created.id) / "workspace/outbox").mkdir(parents=True)
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    # One research turn, planned before and reviewed after by the supervisor on the same seat.
    assert [call["author"] for call in backend.calls] == ["supervisor", "primary", "supervisor"]
    assert backend.peak == 1 and set(run.native.solve_team.workers) == {"primary"}
    assert run.native.solve_team.supervisor_usage.measured_calls == 2
    assert run.candidates[0].level == Level.TEAM_ACCEPTED
    assert {entry["slot_id"] for entry in run.native.history} == {"agent"}


def test_native_nested_delegation_is_disabled_only_for_team_seats(store, monkeypatch):
    captured = []
    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend",
                        lambda config, root: captured.append(config))
    config = Config()
    config.backend.native_multi_agent = True
    config.backend.native_memories = True
    engine = Orchestrator(store)
    bounded_backend(config, engine)
    assert captured[0].native_multi_agent is False
    assert captured[0].native_memories is True
    assert captured[0].native_web_search == config.backend.native_web_search
    assert config.backend.native_multi_agent is True
    # A single assistant keeps whatever its agent is configured to do.
    engine.backend(config)
    assert captured[1].native_multi_agent is True


def test_board_freezes_sources_and_propagates_retraction(store):
    engine, run = setup(store, TeamBackend())
    board = SolveBoard(store, run.id)
    work = store.run_dir(run.id) / "workspace"
    work.mkdir()
    (work / "proof.md").write_text("original proof")
    board.publish("a", "group-a", Message(id="lemma", kind="result", title="Lemma", body="Under H",
                  artifacts=["proof.md"]), work)
    board.publish("b", "group-b", Message(id="derived", kind="result", title="Corollary", body="Using lemma",
                  depends_on=["a:lemma"]), work)
    (work / "proof.md").write_text("changed proof")
    with pytest.raises(ValueError, match="immutable"):
        board.publish("a", "group-a", Message(id="lemma", kind="result", title="Lemma", body="Under H",
                      artifacts=["proof.md"]), work)
    with pytest.raises(ValueError, match="own message"):
        board.publish("b", "group-b", Message(id="bad", kind="retraction", title="No", body="No",
                      target="a:lemma"), work)
    board.publish("a", "group-a", Message(id="withdraw", kind="retraction", title="Gap found", body="H missing",
                  target="a:lemma"), work)
    messages = board.messages()
    assert [m["standing"] for m in messages] == ["retracted", "needs_recheck", "unverified"]
    source = store.run_dir(run.id) / messages[0]["artifacts"][0]["path"]
    assert source.read_text() == "original proof"
    assert "original proof" in board.context(hosted=True)
    board.project(work)
    index = json.loads((work / "bulletin/index.json").read_text())
    published = json.loads((work / index[0]["path"]).read_text())
    assert (work / published["artifacts"][0]["local_path"]).read_text() == "original proof"
    with pytest.raises(ValueError):
        board.publish("a", "group-a", Message(id="escape", kind="result", title="Bad", body="Bad",
                      artifacts=["../outside.md"]), work)


def test_material_download_is_run_scoped_and_checks_the_frozen_hash(store):
    from test_web import serving

    engine, run = setup(store, TeamBackend())
    other = engine.create(agents.pooled(Config()), problem(), workflow=Workflow.SOLVE)
    board = SolveBoard(store, run.id)
    workspace = store.run_dir(run.id) / "workspace"
    atomic_write(workspace / "proof.md", "original proof")
    board.publish("a", "group", Message(id="proof", kind="result", title="Proof", body="Read the proof",
                                        artifacts=["proof.md"]), workspace)
    artifact = board.messages()[0]["artifacts"][0]
    query = {"sha256": artifact["sha256"]}
    with serving(WebService(store.root)) as (client, _):
        url = f"/api/runs/{run.id}/solve-material"
        response = client.get(url, params=query)
        assert response.status_code == 200 and response.text == "original proof"
        assert "attachment" in response.headers["Content-Disposition"]
        assert client.get(f"/api/runs/{other.id}/solve-material", params=query).status_code == 400
        assert client.get(url, params={"sha256": "../auth.json"}).status_code == 400
        assert client.get(url, params={**query, "path": "anything"}).status_code == 400
        atomic_write(store.run_dir(run.id) / artifact["path"], "mutated")
        assert client.get(url, params=query).status_code == 400


@pytest.mark.parametrize("value", [0, -1, 33, True, 2.5, "2"])
def test_parallelism_is_a_bounded_integer(value):
    with pytest.raises(ValueError):
        TeamConfig(parallel_agents=value)


@pytest.mark.parametrize("seats", [0, 33])
def test_a_browser_team_has_a_bounded_number_of_seats(seats):
    with pytest.raises(ValueError):
        StartRequest(workflow="solve", statement=problem().statement, team={"agents": ["agent"] * seats})


def test_web_team_is_chosen_per_task_and_resume_never_changes_it(store, monkeypatch):
    web = WebService(store.root)
    monkeypatch.setattr(web, "config", lambda: agents.pooled(Config()))
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launches.append((args, kwargs)))
    summary = web.start(StartRequest(workflow="solve", statement=problem().statement,
                                     team={"agents": ["agent"] * 4}))
    run = store.load(summary["id"])
    assert [seat["id"] for seat in summary["settings"]["team"]["seats"]] == [
        "agent", "agent-2", "agent-3", "agent-4"]
    assert run.config["solve"]["parallel_agents"] == 4
    web.resume(run.id, ResumeRequest())
    assert launches[-1][1]["config"]["solve"]["parallel_agents"] == 4
    assert launches[-1][1]["config"]["solve"]["agent_slots"] == run.config["solve"]["agent_slots"]
    # A resume changes limits and direction only; there is no way to ask for other seats.
    with pytest.raises(ValueError):
        ResumeRequest(team={"agents": ["agent"] * 2})
    assert store.load(run.id).config["solve"]["parallel_agents"] == 4
    assert Config().solve.parallel_agents is None  # The workspace default is untouched.
    with pytest.raises(ValueError, match="single assistant"):
        StartRequest(workflow="find", team={"agents": ["agent"] * 2})


def test_user_stop_joins_all_researchers_and_records_their_usage(store):
    class StoppingBackend(TeamBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if supervising(prompt):
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            with self.lock:
                self.active += 1
            try:
                atomic_write(store.run_dir(created.id) / "stop.requested", "user stop")
                limit = time.monotonic() + 3
                while not kwargs["cancelled"]() and time.monotonic() < limit:
                    time.sleep(0.01)
                return BackendResult(BackendStatus.INTERRUPTED, invoked=True,
                                     usage={"input_tokens": 3, "output_tokens": 1})
            finally:
                with self.lock:
                    self.active -= 1
    backend = StoppingBackend()
    engine, created = setup(store, backend)
    run = engine.drive(created.id)
    assert run.state == State.CANCELLED, run.last_error
    assert run.stop_reason == "Stopped by user" and run.last_error is None
    assert backend.active == 0
    assert run.usage.measured_calls == 3
    assert not run.native.solve_team.active_attempts
    # No review is launched after a stop.
    assert len(by(backend, "supervisor")) == 1


def test_a_seat_at_its_usage_limit_sits_out_while_its_peer_finishes(store):
    class LimitedBackend(TeamBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if not supervising(prompt) and workspace.name == "workspace":
                kwargs["on_session"]("session-primary")
                return BackendResult(BackendStatus.RATE_LIMITED, invoked=True, error="429 fixture")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    engine, created = setup(store, LimitedBackend())
    run = engine.drive(created.id)
    # Only the supervisor's limit, or every seat's, stops a team: the peer's result is reviewed.
    assert run.state == State.COMPLETED and run.last_error is None, run.last_error
    primary = run.native.solve_team.workers["primary"]
    assert primary.state == "limited" and primary.turns == 1  # it sits out; it is not retried
    statuses = [(entry["worker_id"], entry["status"]) for entry in research(run)]
    assert statuses.count(("primary", "RATE_LIMITED")) == 1
    assert any(worker != "primary" and status == "COMPLETED" for worker, status in statuses)
    limited = next(s for s in run.native.solve_team.campaign.signals if s["worker_id"] == "primary")
    assert limited["status"] == "unsolved" and "429 fixture" in limited["summary"]  # what the supervisor sees


@pytest.mark.parametrize("mode", ["codex", "chat"])
def test_parallel_time_limit_drains_both_researchers_into_one_closing_review(store, mode, monkeypatch):
    from test_solve_continuation import clock

    advance = clock(monkeypatch)
    # Preparation/host load must not spend this test's research budget. Expire it
    # exactly once, only after both researchers have entered their native calls.
    research_started = threading.Barrier(2, action=lambda: advance(0.7))

    class BudgetExpiringBackend(TeamBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if not supervising(prompt):
                research_started.wait(timeout=5)
                assert not kwargs["cancelled"](), "The deadline must not cancel a turn in flight"
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    backend = BudgetExpiringBackend(complete=False)
    config = Config()
    config.backend.mode = mode
    agents.pooled(config)
    config.solve.parallel_agents = 2
    config.budget.max_iterations = 10
    config.budget.max_wall_time_minutes = 0.01
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    assert run.elapsed_seconds == pytest.approx(0.7)
    assert run.candidates[-1].scope == "PARTIAL" and len(run.candidates) == 2
    # No researcher was started again after the deadline, and one review closed the task.
    assert [call["author"] for call in backend.calls].count("supervisor") == 2 and len(backend.calls) == 4
    closing = backend.calls[-1]
    assert closing["author"] == "supervisor" and "Purpose: closing" in closing["prompt"]
    assert closing["session"] == "session-supervisor"
    assert run.native.solve_team.campaign.closed and not run.native.solve_team.campaign.accepted_candidate_id
    assert ("Attempt 1 returned" if mode == "chat" else "bulletin/index.json") in closing["prompt"]
    assert "Attempt 2 returned" in closing["prompt"]


def test_parallel_configuration_does_not_change_other_stages(store):
    from test_solve_continuation import ScriptedBackend

    backend = ScriptedBackend({"kind": "stop", "summary": "Stage concluded."})
    config = agents.pooled(Config())
    config.solve.parallel_agents = 4
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.COMPLETED and len(backend.calls) == 1 and not backend.supervision
    assert run.native.solve_team.rounds == 0 and not run.native.solve_team.workers
    assert run.config["solve"]["agent_slots"] == []  # An assistant pins no team.
