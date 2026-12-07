"""Mixed transports use fixed identities without model calls or real credentials."""

import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest
from agents import pooled
from test_solve_team import problem

from matharcs.config import AgentSlot, BackendConfig, ChatConfig, Config, SolveConfig
from matharcs.models import Level, State, Workflow
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.identity import CodexIdentity
from matharcs.runtime import budget
from matharcs.runtime.native import NativeRunner
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.attempts import bounded_backend
from matharcs.solve.routes import agent_name, attempt_config
from matharcs.storage.core import atomic_write, json_text


def slot_config(*modes, calls=8):
    slots = [
        AgentSlot(id=f"agent-{index}", backend=BackendConfig(
            mode=mode, model=f"{mode}-test-model",
            chat=ChatConfig(api_key_env=f"TEST_AGENT_{index}_KEY"),
        )) for index, mode in enumerate(modes or ("codex", "chat"), 1)
    ]
    config = Config(solve=SolveConfig(parallel_agents=len(slots), agent_slots=slots))
    config.budget.max_iterations = calls
    return config


class RoutedBackend:
    """One transport per pinned route. Each route and role keeps its own conversation."""

    def __init__(self, config, calls, *, complete=True):
        self.config, self.calls, self.complete = config, calls, complete

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        ids = dict(re.findall(r"(?m)^(run_id|task_id): (.+)$", prompt))
        supervising = prompt.startswith("Task: SOLVE global supervision")
        role = "supervisor" if supervising else "researcher"
        identity = self.config.codex_identity or self.config.chat.api_key_env
        session = f"{self.config.mode}:{identity}:{role}"
        assert kwargs.get("session_id") in {None, session}
        kwargs["on_session"](session)
        self.calls.append({"backend": self.config, "prompt": prompt, "role": role,
                           "previous_session": kwargs.get("session_id"), "session": session,
                           "directory": directory, "workspace": workspace})
        if supervising:
            context = json.loads((workspace / "supervision-context.json").read_text())
            candidates = {c["id"]: c for c in json.loads((workspace / "candidates.json").read_text())}
            count = sum(call["role"] == "supervisor" for call in self.calls)
            groups = ([{"id": "first", "agents": 2, "objective": "Derive"}] if count == 1 else [
                {"id": "changed", "agents": 1, "objective": "Refine"},
                {"id": "challenge", "agents": 1, "objective": "Challenge"},
            ])
            if "Seat cap: 1;" in prompt:
                groups = [{"id": "solo", "agents": 1, "objective": "Derive"}]
            reviews = [{
                "candidate_id": signal["candidate_id"],
                "candidate_sha256": candidates[signal["candidate_id"]]["sha256"],
                "verdict": "accepted", "original_problem_coverage": "full",
                "rationale": "Checked against the registered statement.",
                "checks": [{"claim": problem().statement, "reasoning": "Definitional.", "status": "supported"}],
            } for signal in context["signals"] if signal["status"] == "claimed_complete"]
            payload = {**ids, "rationale": "Two routes", "groups": groups,
                       "solution_reviews": reviews, "board_reviews": [],
                       "summary": "Routes reviewed; a team opinion only."}
            text = "```solve-supervision\n" + json.dumps(payload) + "\n```\n"
        else:
            payload = {**ids, "kind": "candidate", "conclude": True, "summary": "Identity derived.",
                       "candidate": {"claim": problem().statement, "proof": "By addition's definition.",
                                     "scope": "COMPLETE" if self.complete else "PARTIAL",
                                     "remaining_obligations": [] if self.complete else ["Remaining step"]}}
            if self.config.mode == "codex":
                atomic_write(workspace / "submissions" / f"{ids['task_id']}.json", json_text(payload))
                text = "Local submission saved."
            else:
                text = "```matharcs\n" + json.dumps(payload) + "\n```\n"
        return BackendResult(BackendStatus.COMPLETED, text=text, session_id=session, invoked=True,
                             usage={"input_tokens": 10, "output_tokens": 2})


def install_routes(monkeypatch, *, complete=True, factory=None):
    calls = []
    factory = factory or (lambda config, root: RoutedBackend(config, calls, complete=complete))
    # Every route of every workflow is resolved in one place.
    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend", factory)
    return calls


def conversations(calls, role, mode):
    return [call for call in calls if call["role"] == role and call["backend"].mode == mode]


@pytest.mark.parametrize("invalid", ["../personal", "/absolute", "Bad Id", "", "a" * 65])
def test_slot_ids_cannot_be_paths_or_unsafe_names(invalid):
    with pytest.raises(ValueError):
        AgentSlot(id=invalid, backend=BackendConfig())
    with pytest.raises(ValueError):
        CodexIdentity(profile=invalid)


def test_slots_require_matching_parallelism_unique_ids_and_isolated_native_routes():
    slot = AgentSlot(id="one", backend=BackendConfig())
    assert slot.backend.codex_identity == "one"
    with pytest.raises(ValueError, match="must match"):
        SolveConfig(parallel_agents=2, agent_slots=[slot])
    with pytest.raises(ValueError, match="unique"):
        SolveConfig(parallel_agents=2, agent_slots=[slot, slot])
    with pytest.raises(ValueError, match="own named account"):
        AgentSlot(id="one", backend=BackendConfig(codex_identity="other"))
    with pytest.raises(ValueError, match="cannot select"):
        AgentSlot(id="one", backend=BackendConfig(mode="chat", codex_identity="one"))
    # A seat resolved from the pool keeps that agent's login instead of opening its own.
    seat = AgentSlot(id="one-2", agent="one", backend=BackendConfig(codex_identity="one"))
    assert seat.backend.codex_identity == "one"
    assert SolveConfig(agent_slots=[slot, seat]).parallel_agents == 2


@pytest.mark.parametrize("value", ["sk-not-an-env-name", "MY KEY", "x=y", "", "A" * 129])
def test_api_credentials_fields_accept_names_not_keys(value):
    with pytest.raises(ValueError):
        ChatConfig(api_key_env=value)


def test_named_identities_are_separate_from_default_and_personal(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "personal"))
    previous = dict(os.environ)
    root = tmp_path / "research"
    first, second, default = CodexIdentity(root, "one"), CodexIdentity(root, "two"), CodexIdentity(root)
    for identity in (first, second, default):
        identity.prepare()
    atomic_write(first.home / "auth.json", '{"synthetic": "one"}')
    assert first.home == root / ".matharcs/codex-accounts/one"
    assert len({item.home for item in (first, second, default)}) == 3
    assert not (second.home / "auth.json").exists() and not (default.home / "auth.json").exists()
    assert first.environment()["CODEX_HOME"] == str(first.home)
    assert dict(os.environ) == previous
    backend = NativeWorkBackend(BackendConfig(codex_identity="one"), root)
    assert backend.identity.home == first.home


@pytest.mark.parametrize("component", [".matharcs", ".matharcs/codex-accounts",
                                        ".matharcs/codex-accounts/one"])
def test_named_identity_rejects_linked_ancestors(tmp_path, component):
    target = tmp_path / "target"
    target.mkdir()
    linked = tmp_path / "research" / component
    linked.parent.mkdir(parents=True)
    linked.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic links"):
        CodexIdentity(tmp_path / "research", "one").prepare()
    assert not list(target.iterdir())


def test_codex_tools_do_not_inherit_hosted_peers_api_keys(store, monkeypatch):
    config = slot_config()
    monkeypatch.setenv("TEST_AGENT_2_KEY", "synthetic-peer-key")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:8080")
    backend = bounded_backend(config, Orchestrator(store))
    environment = backend.identity.environment()
    assert "TEST_AGENT_2_KEY" not in environment
    assert os.environ["TEST_AGENT_2_KEY"] == "synthetic-peer-key"
    assert environment["HTTPS_PROXY"] == "http://proxy.example.invalid:8080"


@pytest.mark.parametrize("modes", [("codex", "chat"), ("chat", "codex")])
def test_mixed_solve_pins_primary_and_parses_each_transport(store, monkeypatch, modes):
    calls = install_routes(monkeypatch)
    config = slot_config(*modes)
    engine = Orchestrator(store)
    created = engine.create(config, problem(), workflow=Workflow.SOLVE)
    assert created.mode == modes[0]
    assert created.config["backend"] == created.config["solve"]["agent_slots"][0]["backend"]
    run = engine.drive(created.id)
    assert run.state == State.COMPLETED, run.last_error
    assert len(run.candidates) == 2 and run.usage.measured_calls == len(calls)
    assert {candidate.level for candidate in run.candidates} == {Level.TEAM_ACCEPTED}
    assert set(run.native.solve_team.workers) == {"primary", "slot-agent-2"}
    # The supervisor shares the first seat's route between that seat's own turns.
    supervision = [call for call in calls if call["role"] == "supervisor"]
    assert len(supervision) in {2, 3} and {call["backend"].mode for call in supervision} == {modes[0]}
    researchers = [call for call in calls if call["role"] == "researcher"]
    assert sorted(call["backend"].mode for call in researchers) == sorted(modes)
    for call in calls:
        assert call["backend"].native_multi_agent is False
        if call["role"] == "researcher" and call["backend"].mode == "chat":
            assert "Local workspace paths are not readable through hosted tools" in call["prompt"]
    for item in run.native.history:
        assert item["slot_id"] in {"agent-1", "agent-2"}
        assert item["events"].endswith("response.json" if item["mode"] == "chat" else "codex.events.jsonl")
        assert item["model"] == f"{item['mode']}-test-model"
    assert {item["slot_id"] for item in run.native.history if item["role"] == "supervision"} == {"agent-1"}


def test_regrouping_and_resume_keep_each_slot_conversation(store, monkeypatch):
    calls = install_routes(monkeypatch, complete=False)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(slot_config(calls=6), problem(), workflow=Workflow.SOLVE).id)
    # Partial work runs to the call budget and is wrapped up by a closing review.
    assert run.state == State.COMPLETED and run.iteration == 6, run.last_error
    assert set(run.native.solve_team.workers) == {"primary", "slot-agent-2"}
    second = run.native.solve_team.workers["slot-agent-2"]
    assert second.slot_id == "agent-2"
    assert second.session_id is None and second.response_id.startswith("chat:")
    primary = run.native.solve_team.workers["primary"]
    assert primary.response_id is None and primary.session_id.startswith("codex:")
    assert run.native.solve_team.supervisor_session_id != primary.session_id
    config = Config.model_validate(run.config)
    config.budget.max_iterations = 11
    resumed = engine.resume(run.id, config=config, message="Compare the two routes.")
    assert resumed.state == State.COMPLETED and resumed.iteration == 11, resumed.last_error
    # With both seats idle, the next review regroups them; identities and accounts stay put.
    team = resumed.native.solve_team
    assert {worker.id: (worker.slot_id, worker.group) for worker in team.workers.values()} == {
        "primary": ("agent-1", "changed"), "slot-agent-2": ("agent-2", "challenge")}
    for mode in ("codex", "chat"):
        selected = conversations(calls, "researcher", mode)
        assert len(selected) >= 2
        assert [item["previous_session"] for item in selected] == [None] + [selected[0]["session"]] * (len(selected) - 1)
    supervision = conversations(calls, "supervisor", "codex")
    assert len(supervision) == sum(call["role"] == "supervisor" for call in calls) >= 4
    assert [item["previous_session"] for item in supervision] == (
        [None] + [supervision[0]["session"]] * (len(supervision) - 1))
    assert {call["backend"].codex_identity for call in supervision} == {"agent-1"}


def test_saved_solve_rejects_identity_route_or_count_changes(store, monkeypatch):
    install_routes(monkeypatch, complete=False)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(slot_config(calls=3), problem(), workflow=Workflow.SOLVE).id)
    config = Config.model_validate(run.config)
    config.solve.agent_slots[1].backend.chat.api_key_env = "OTHER_ACCOUNT_KEY"
    with pytest.raises(ValueError, match="keeps its team seats"):
        engine.resume(run.id, config=config)
    assert store.load(run.id).config == run.config
    # The primary route is seat 1; it cannot be swapped for another transport or model either.
    config = Config.model_validate(run.config)
    config.backend = BackendConfig(mode="chat", model="another-model")
    with pytest.raises(ValueError, match="keeps its agent, account and model"):
        engine.resume(run.id, config=config)
    config = Config.model_validate(run.config)
    config.solve = SolveConfig(parallel_agents=1, agent_slots=config.solve.agent_slots[:1])
    with pytest.raises(ValueError, match="keeps its team seats"):
        engine.resume(run.id, config=config)
    assert store.load(run.id).config == run.config


def test_any_responses_slot_obeys_the_api_billing_restriction(store):
    config = slot_config()
    config.budget.allow_api_billing = False
    with pytest.raises(ValueError, match="allow_api_billing"):
        Orchestrator(store).create(config, problem(), workflow=Workflow.SOLVE)
    assert not store.list_runs()


@pytest.mark.parametrize("mode", ["codex", "chat"])
def test_single_configured_slot_supervises_and_researches_on_its_own_account(store, monkeypatch, mode):
    calls = install_routes(monkeypatch)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(slot_config(mode), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    # One seat is still a supervised team: it plans, works and reviews on the same account.
    assert [call["role"] for call in calls] == ["supervisor", "researcher", "supervisor"]
    assert {call["backend"].mode for call in calls} == {mode}
    assert {call["backend"].codex_identity for call in calls} == {"agent-1" if mode == "codex" else None}
    assert len({call["session"] for call in calls}) == 2  # Supervision is a conversation of its own.
    assert run.candidates[0].level == Level.TEAM_ACCEPTED


@pytest.mark.parametrize("modes", [("codex", "chat"), ("chat", "codex")])
def test_mixed_closing_review_uses_first_slot_and_the_supervisor_session(store, monkeypatch, modes):
    from test_solve_continuation import clock

    advance = clock(monkeypatch)
    started = threading.Barrier(2, action=lambda: advance(0.7))
    calls = []

    class ExpiringBackend(RoutedBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if not prompt.startswith("Task: SOLVE global supervision"):
                started.wait(timeout=5)
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    install_routes(monkeypatch, factory=lambda config, root: ExpiringBackend(config, calls, complete=False))
    config = slot_config(*modes, calls=10)
    config.budget.max_wall_time_minutes = 0.01
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    assert run.native.solve_team.campaign.closed and len(calls) == 4
    closing = calls[-1]
    assert closing["role"] == "supervisor" and "Purpose: closing" in closing["prompt"]
    assert closing["backend"].mode == modes[0]
    assert closing["previous_session"] == calls[0]["session"] and calls[0]["role"] == "supervisor"
    assert closing["session"] != next(
        call["session"] for call in calls
        if call["role"] == "researcher" and call["backend"].mode == modes[0]
    )
    assert run.native.history[-1]["slot_id"] == "agent-1"
    assert len(run.candidates) == 2 and all(candidate.level == Level.CLAIMED for candidate in run.candidates)


def test_pending_hosted_peer_is_recovered_through_its_original_route(store, monkeypatch):
    config = slot_config()
    engine = Orchestrator(store)
    run = engine.create(config, problem(), workflow=Workflow.SOLVE)
    coordinator = NativeRunner(engine).team
    workers = coordinator.selected_workers(run, Config.model_validate(run.config), 2)
    attempt = coordinator.prepare_attempt(run, workers[1])
    atomic_write(store.run_dir(run.id) / attempt["directory"] / "session.json", json_text({"id": "response-saved"}))
    recovered = []

    class RecoveryBackend:
        def recover_native(self, directory, timeout, **kwargs):
            recovered.append(directory)
            kwargs["on_session"]("response-saved")
            return BackendResult(BackendStatus.INTERRUPTED, invoked=True, pending=True,
                                 session_id="response-saved", error="Still running")

    def factory(settings, root):
        assert settings.mode == "chat" and settings.chat.api_key_env == "TEST_AGENT_2_KEY"
        return RecoveryBackend()

    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend", factory)
    receipt = coordinator.attempts.recover(run, attempt, Config.model_validate(run.config))
    assert len(recovered) == 1 and receipt["result"]["pending"]
    coordinator.attempts.remember(run, attempt)
    assert workers[1].response_id == "response-saved" and workers[1].session_id is None
    config = Config.model_validate(run.config)
    config.solve.agent_slots[1].backend.model = "different-model"
    with pytest.raises(ValueError, match="route changed"):
        attempt_config(config, attempt, config.solve)


def test_custom_registered_provider_is_resolved_for_slot_and_frozen(store):
    raw = slot_config().model_dump(mode="json")
    raw["model_providers"] = {"research_api": {
        "label": "Research API", "chat": {
            "base_url": "https://api.example.invalid/v1", "api_key_env": "RESEARCH_API_KEY", "tools": [],
        },
    }}
    raw["solve"]["agent_slots"][1]["backend"]["provider"] = "research_api"
    config = Config.model_validate(raw)
    api = config.solve.agent_slots[1].backend
    assert api.mode == "chat" and api.chat.tools == []
    assert api.chat.api_key_env == "RESEARCH_API_KEY"
    run = Orchestrator(store).create(config, problem(), workflow=Workflow.SOLVE)
    config.model_providers["research_api"].chat.base_url = "https://changed.example.invalid/v1"
    restored = Config.model_validate(store.load(run.id).config)
    assert restored.solve.agent_slots[1].backend.chat.base_url == "https://api.example.invalid/v1"
    # Parent-field assignment must not degrade sibling nested models into raw dicts.
    config.backend = BackendConfig(model="global")
    assert isinstance(config.solve, SolveConfig)
    config.solve = config.solve.model_copy(deep=True)
    assert isinstance(config.backend, BackendConfig)


def test_mixed_pending_research_does_not_discount_remote_time(store):
    run = Orchestrator(store).create(slot_config(), problem(), workflow=Workflow.SOLVE)
    start = datetime.now(timezone.utc) - timedelta(seconds=10)
    run.active_since = start.isoformat()
    resources = {"state": "interrupted", "started_at": start.isoformat(),
                 "updated_at": (start + timedelta(seconds=2)).isoformat()}
    assert budget.interrupted_elapsed(run, resources) == pytest.approx(2)
    run.native.solve_team.active_attempts = [{"mode": "chat"}]
    assert budget.interrupted_elapsed(run, resources) is None


def test_a_limited_seat_sits_out_and_its_work_never_moves_to_another_account(store, monkeypatch):
    calls, limited = [], []

    class LimitedBackend(RoutedBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if not prompt.startswith("Task: SOLVE global supervision") and self.config.mode == "chat":
                limited.append(self.config.chat.api_key_env)
                kwargs["on_session"](f"chat:{self.config.chat.api_key_env}:researcher")
                return BackendResult(BackendStatus.RATE_LIMITED, invoked=True, error="Rate limit fixture")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    install_routes(monkeypatch, factory=lambda config, root: LimitedBackend(config, calls))
    engine = Orchestrator(store)
    run = engine.drive(engine.create(slot_config(), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    # The limited seat was asked once; every other research turn stayed on its own route.
    assert limited == ["TEST_AGENT_2_KEY"]
    researchers = [call for call in calls if call["role"] == "researcher"]
    assert researchers and all(call["backend"].mode == "codex" for call in researchers)
    assert run.native.solve_team.workers["slot-agent-2"].state == "limited"


def test_a_failure_is_attributed_to_the_pool_agent_and_to_its_seat_when_they_differ(store):
    """The user fixes an account, so the pool agent is named; the seat only when it adds something."""
    run = Orchestrator(store).create(pooled(Config()), problem(), workflow=Workflow.SOLVE,
                                     agents=["agent", "agent"], supervisor="agent")
    team = Config.model_validate(run.config).team(Workflow.SOLVE)
    assert agent_name(team, {"slot_id": "agent", "worker_id": "primary"}) == "agent"
    assert agent_name(team, {"slot_id": "agent-2", "worker_id": "slot-agent-2"}) == "agent (seat agent-2)"
    assert agent_name(team, {"route_kind": "supervisor", "slot_id": None,
                             "worker_id": "supervisor"}) == "agent (supervisor)"
    # A seat-1 supervisor is that seat's agent; a run without pinned seats falls back to the worker.
    assert agent_name(team, {"slot_id": "agent", "worker_id": "supervisor"}) == "agent"
    assert agent_name(SolveConfig(), {"slot_id": None, "worker_id": "primary"}) == "primary"


def test_assistants_take_the_first_pool_agent_never_the_solve_seats(store):
    config = slot_config("chat", "codex")
    config.backend = BackendConfig(model="pool-model")
    run = Orchestrator(store).create(pooled(config), workflow=Workflow.FIND)
    # Find names no agent, so it takes the first pool agent, not the first Solve seat (chat).
    assert run.config["find"]["agent"] == "agent"
    assert run.mode == "codex" and run.config["backend"]["model"] == "pool-model"
    # The Solve seats stay as written for a later Solve task; Find does not use them.
    assert [slot["id"] for slot in run.config["solve"]["agent_slots"]] == ["agent-1", "agent-2"]
