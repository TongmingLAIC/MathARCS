"""One pool of agents; each task pins the seats it drew from it."""

import json

import pytest
import yaml

from matharcs.config import Agent, AgentSlot, BackendConfig, Config, load_config
from matharcs.models import Problem, Workflow
from matharcs.providers.pool import (
    AgentPool,
    AgentRoster,
    AgentRosterStore,
    assign,
    task_backends,
    team_summary,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.routes import validate_resume_routes


def pool(config, *agents):
    return AgentPool(config, AgentRoster(agents=list(agents)))


def api_agent(identifier="api"):
    return Agent(id=identifier, backend=BackendConfig(mode="chat"))


def test_pool_merges_builtin_config_and_workspace_agents_in_that_order(tmp_path):
    config = Config(agents=[{"id": "team-b", "backend": {"mode": "codex"}}])
    AgentRosterStore(tmp_path).save(AgentRoster(agents=[
        api_agent(), Agent(id="team-b", label="shadow", backend=BackendConfig(mode="chat"))]))
    loaded = AgentPool.load(tmp_path, config)
    assert loaded.ids() == ["default", "team-b", "api"]
    assert [loaded.source(i) for i in loaded.ids()] == ["builtin", "config", "workspace"]
    # config.yaml is declarative: a workspace entry with the same id cannot shadow it.
    assert loaded.get("team-b").backend.mode == "codex" and loaded.get("team-b").label is None
    with pytest.raises(ValueError, match="Unknown agent 'nobody'"):
        loaded.get("nobody")


def test_each_named_codex_agent_has_its_own_login_and_default_uses_the_workspace_login():
    assert Agent(id="default").backend.codex_identity is None
    assert Agent(id="b", backend=BackendConfig()).backend.codex_identity == "b"
    # Two entries may deliberately share one login namespace, for example with different models.
    shared = Agent(id="b-fast", backend=BackendConfig(codex_identity="b", model="other-model"))
    assert shared.backend.codex_identity == "b"
    # A workspace whose backend section already names a login namespace keeps it.
    assert AgentPool(Config(backend={"codex_identity": "legacy"})).get("default").backend.codex_identity == "legacy"
    with pytest.raises(ValueError, match="no Codex account"):
        Agent(id="api", backend=BackendConfig(mode="chat", codex_identity="x"))
    with pytest.raises(ValueError, match="top-level backend"):
        Config(agents=[{"id": "default"}])
    with pytest.raises(ValueError, match="unique"):
        Config(agents=[{"id": "a"}, {"id": "a"}])


def test_a_named_agent_can_share_the_workspace_login(tmp_path):
    """`default` as a login namespace means the built-in agent's login, wherever that is kept."""
    deep = Agent(id="deep", backend=BackendConfig(codex_identity="default", model="other-model"))
    assert deep.backend.codex_identity == "default"  # Stored symbolically; the pool resolves it.
    for config, namespace in ((Config(), None), (Config(backend={"codex_identity": "main"}), "main")):
        agents = pool(config, deep)
        assert agents.get("deep").backend.codex_identity == namespace
        assert agents.get("default").backend.codex_identity == namespace
        listed = {item["id"]: item["account"] for item in agents.public()}
        assert listed == {"default": namespace or "default", "deep": namespace or "default"}
        # Every route of a task carries the resolved login: seats, supervisor and assistant alike.
        team = assign(config, Workflow.SOLVE, agents, agents=["default", "deep", "deep"], supervisor="deep")
        assert [(seat.id, seat.backend.codex_identity) for seat in team.solve.agent_slots] == [
            ("default", namespace), ("deep", namespace), ("deep-2", namespace)]
        assert team.solve.supervisor_backend.codex_identity == namespace
        assert team.solve.supervisor_backend.model == "other-model"
        assert assign(config, Workflow.FIND, agents, agent="deep").backend.codex_identity == namespace
        # The pinned snapshot reloads to the same routes.
        again = Config.model_validate(team.model_dump(mode="json"))
        assert [seat.backend.codex_identity for seat in again.solve.agent_slots] == [namespace] * 3
    # The pool file keeps the symbolic name, so a later change of the built-in login is followed.
    AgentRosterStore(tmp_path).save(AgentRoster(agents=[deep]))
    assert AgentRosterStore(tmp_path).load().agents[0].backend.codex_identity == "default"
    with pytest.raises(ValueError, match="no Codex account"):
        Agent(id="api", backend=BackendConfig(mode="chat", codex_identity="default"))


def test_a_repeated_agent_takes_several_seats_on_one_account():
    config = Config()
    pinned = assign(config, Workflow.SOLVE, pool(config, Agent(id="b")), agents=["default", "b", "default", "b"])
    seats = pinned.solve.agent_slots
    assert [s.id for s in seats] == ["default", "b", "default-2", "b-2"]
    assert [s.agent for s in seats] == ["default", "b", "default", "b"]
    # Seats of one agent share its login namespace; they are separate conversations, not accounts.
    assert [s.backend.codex_identity for s in seats] == [None, "b", None, "b"]
    assert pinned.solve.parallel_agents == 4 and pinned.solve.agents == ["default", "b", "default", "b"]
    assert pinned.backend == seats[0].backend  # the primary route is seat 1
    assert pinned.formalize.agent_slots == []  # another workflow's team is untouched


def test_seat_ids_stay_unique_even_when_agent_ids_look_like_seat_ids():
    config = Config()
    seats = pool(config, Agent(id="a"), Agent(id="a-2")).seats(["a", "a", "a-2"])
    assert len({seat.id for seat in seats}) == 3 and [s.agent for s in seats] == ["a", "a", "a-2"]


def test_default_team_is_one_seat_of_the_default_agent_and_counts_are_a_shorthand():
    config = Config()
    one = assign(config, Workflow.SOLVE, pool(config))
    assert [s.id for s in one.solve.agent_slots] == ["default"] and one.solve.supervisor_backend is None
    config.solve.parallel_agents = 3
    three = assign(config, Workflow.SOLVE, pool(config))
    assert [s.id for s in three.solve.agent_slots] == ["default", "default-2", "default-3"]
    config.solve.agents = ["default"]
    with pytest.raises(ValueError, match="match the number of team seats"):
        # An explicit selection and a contradicting count cannot both be honoured.
        Config.model_validate({"solve": {"agents": ["default"], "parallel_agents": 2,
                                         "agent_slots": [{"id": "x", "backend": {}}]}})


def test_dedicated_supervisor_and_one_run_model_override():
    config = Config()
    agents = pool(config, Agent(id="b"), api_agent())
    pinned = assign(config, Workflow.SOLVE, agents, agents=["default", "b"], supervisor="api",
                    model="special-model", reasoning_effort="high")
    assert pinned.solve.supervisor == "api" and pinned.solve.supervisor_backend.mode == "chat"
    assert pinned.solve.invocation_limit == 3  # two seats and one concurrent supervisor call
    assert {b.model for b in task_backends(pinned, Workflow.SOLVE)} == {"special-model"}
    assert {b.reasoning_effort for b in task_backends(pinned, Workflow.SOLVE)} == {"high"}
    # The override belongs to this run; the pool itself is unchanged.
    assert agents.get("b").backend.model == BackendConfig().model
    summary = team_summary(pinned, Workflow.SOLVE)
    assert [seat["agent"] for seat in summary["seats"]] == ["default", "b"]
    assert summary["supervisor_route"]["mode"] == "chat"


def test_assistants_take_exactly_one_agent_and_teams_take_seats():
    config = Config()
    agents = pool(config, api_agent())
    found = assign(config, Workflow.FIND, agents, agent="api")
    assert found.find.agent == "api" and found.backend.mode == "chat"
    assert assign(config, Workflow.ORGANIZE, agents).organize.agent == "default"
    with pytest.raises(ValueError, match="uses one assistant"):
        assign(config, Workflow.FIND, agents, agents=["default"])
    with pytest.raises(ValueError, match="takes a team"):
        assign(config, Workflow.SOLVE, agents, agent="api")
    with pytest.raises(ValueError, match="between 1 and 32"):
        assign(config, Workflow.SOLVE, agents, agents=[])


def test_api_billing_can_be_forbidden_for_every_route_of_a_task():
    config = Config(budget={"allow_api_billing": False})
    agents = pool(config, api_agent(), Agent(id="k", backend=BackendConfig(codex_auth="api_key")))
    assign(config, Workflow.SOLVE, agents, agents=["default"])  # subscription login is fine
    for selection in ({"agents": ["default", "api"]}, {"agents": ["k"]},
                      {"agents": ["default"], "supervisor": "api"}):
        with pytest.raises(ValueError, match="allow_api_billing"):
            assign(config, Workflow.SOLVE, agents, **selection)
    with pytest.raises(ValueError, match="allow_api_billing"):
        assign(config, Workflow.ORGANIZE, agents, agent="api")


def test_inline_seats_written_in_the_configuration_are_used_as_they_are():
    config = Config(solve={"agent_slots": [{"id": "x", "backend": {}}, {"id": "y", "backend": {}}]})
    pinned = assign(config, Workflow.SOLVE, pool(config))
    assert [(s.id, s.agent, s.backend.codex_identity) for s in pinned.solve.agent_slots] == [
        ("x", None, "x"), ("y", None, "y")]
    with pytest.raises(ValueError, match="its own named account identity"):
        AgentSlot(id="x", backend=BackendConfig(codex_identity="other"))


def test_a_run_pins_its_seats_and_ignores_later_pool_edits(store, config):
    roster = AgentRosterStore(store.root)
    roster.save(AgentRoster(agents=[Agent(id="b", label="Second account")]))
    engine = Orchestrator(store)
    run = engine.create(config, Problem(id="p", title="P", statement="Prove P."),
                        workflow=Workflow.SOLVE, agents=["b", "b"])
    roster.save(AgentRoster())  # the agent is removed from the pool afterwards
    saved = Config.model_validate(store.load(run.id).config)
    assert [(s.id, s.agent, s.label) for s in saved.solve.agent_slots] == [
        ("b", "b", "Second account"), ("b-2", "b", "Second account #2")]
    assert run.mode == "codex" and saved.backend.codex_identity == "b"
    assert yaml.safe_load((store.run_dir(run.id) / "config.yaml").read_text())["solve"]["agents"] == ["b", "b"]
    # Limits may change on resume; who is seated may not.
    changed = saved.model_copy(deep=True)
    changed.budget.max_wall_time_minutes = 999
    validate_resume_routes(saved, changed, Workflow.SOLVE)
    changed.solve.agent_slots[1].backend.model = "another-model"
    with pytest.raises(ValueError, match="keeps its team seats"):
        validate_resume_routes(saved, changed, Workflow.SOLVE)
    with pytest.raises(ValueError, match="Unknown agent 'b'"):
        engine.create(config, Problem(id="q", title="Q", statement="Prove Q."),
                      workflow=Workflow.SOLVE, agents=["b"])


def test_formalize_seats_need_a_local_workspace_but_the_supervisor_does_not(store, config):
    AgentRosterStore(store.root).save(AgentRoster(agents=[api_agent()]))
    engine = Orchestrator(store)
    problem = Problem(id="p", title="P", statement="Prove P.")
    with pytest.raises(ValueError, match="must be Codex agents"):
        engine.formalize(config, problem=problem, agents=["default", "api"])
    run = engine.formalize(config, problem=problem, agents=["default"], supervisor="api")
    assert run.workflow == Workflow.FORMALIZE and run.formal_source is None
    assert Config.model_validate(run.config).formalize.supervisor_backend.mode == "chat"


def test_pool_file_never_holds_secrets_and_public_view_never_shows_them(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_KEY", "sk-secret-value")
    with pytest.raises(ValueError):
        Agent(id="bad", backend={"mode": "chat", "chat": {"api_key_env": "sk-not a name"}})
    with pytest.raises(ValueError, match="Do not store credentials"):
        AgentRoster(agents=[{"id": "bad", "backend": {"mode": "chat", "chat": {
            "tools": [{"type": "mcp", "authorization": "Bearer x"}]}}}])
    with pytest.raises(ValueError, match="default agent"):
        AgentRoster(agents=[{"id": "default"}])
    store = AgentRosterStore(tmp_path)
    store.save(AgentRoster(agents=[Agent(id="api", backend={"mode": "chat", "chat": {"api_key_env": "MY_KEY"}})]))
    assert "sk-secret-value" not in store.path.read_text()
    public = AgentPool.load(tmp_path, Config()).public()
    entry = next(item for item in public if item["id"] == "api")
    assert entry["api_key_env"] == "MY_KEY" and entry["api_key_configured"] is True and entry["editable"]
    assert "sk-secret-value" not in json.dumps(public)
    assert next(item for item in public if item["id"] == "default")["backend"] is None  # not editable here


def test_pool_file_from_the_previous_version_is_read_as_agents(tmp_path):
    (tmp_path / ".matharcs").mkdir()
    (tmp_path / ".matharcs" / "agents.json").write_text(json.dumps({"slots": [
        {"id": "old", "label": "Old slot", "backend": {"mode": "codex", "codex_identity": "old"}}]}))
    assert [a.id for a in AgentRosterStore(tmp_path).load().agents] == ["old"]
    assert AgentPool.load(tmp_path, Config()).get("old").backend.codex_identity == "old"


def test_a_symlinked_pool_file_is_refused(tmp_path):
    (tmp_path / ".matharcs").mkdir()
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    (tmp_path / ".matharcs" / "agents.json").symlink_to(target)
    with pytest.raises(ValueError, match="symbolic links"):
        AgentRosterStore(tmp_path).load()


def test_configuration_from_the_previous_version_still_loads(tmp_path):
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "backend": {"mode": "work", "execution": "native", "timeout_seconds": 300, "max_retries": 2},
        "budget": {"max_wall_time_minutes": 60, "finalize_minutes": 5, "max_external_cost_usd": 0},
        "solve": {"coordination": "supervised", "parallel_agents": None, "agent_slots": []},
        "tools": {"timeout_seconds": 15, "lean_command": "lean"},
        "verification": {"fetch_sources": False, "max_sources": 3, "lean_command": "lean4",
                         "lean_library_paths": ["lib"], "formal_timeout_seconds": 120},
        "discovery": {"context_max_files": 7},
        "memory_context_chars": 16000,
    }))
    config = load_config(tmp_path)
    assert config.backend.mode == "codex"
    assert config.budget.max_wall_time_minutes == 60 and config.budget.allow_api_billing is False
    assert config.find.fetch_sources is False and config.find.max_sources == 3
    assert config.find.context_max_files == 7
    assert config.formalize.lean.command == "lean4" and config.formalize.lean.library_paths == ["lib"]
    # A zero-cost restriction keeps refusing API-billed agents after the upgrade.
    with pytest.raises(ValueError, match="allow_api_billing"):
        assign(config, Workflow.FIND, pool(config, api_agent()), agent="api")


def test_inline_seats_of_a_previous_configuration_join_the_pool(tmp_path):
    """0.1 wrote a team's seats and supervisor inline; 0.2 lists and seats them like any agent."""
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "backend": {"mode": "work", "model": "base-model"},
        "solve": {
            "parallel_agents": 2, "coordination": "supervised",
            "agent_slots": [
                {"id": "agent-a", "label": "A", "backend": {"mode": "work", "execution": "native",
                                                             "timeout_seconds": 300, "model": "seat-model"}},
                {"id": "api-b", "backend": {"mode": "chat", "model": "api-model",
                                            "chat": {"api_key_env": "SEAT_B_KEY"}}},
            ],
            "supervisor_backend": {"mode": "work", "model": "review-model"},
        },
    }))
    config = load_config(tmp_path)
    assert [agent.id for agent in config.agents] == ["agent-a", "api-b", "solve-supervisor"]
    assert config.solve.agents == ["agent-a", "api-b"] and config.solve.supervisor == "solve-supervisor"
    assert config.solve.agent_slots == [] and config.solve.supervisor_backend is None
    agents = AgentPool.load(tmp_path, config)
    assert [(item["id"], item["source"], item["account"]) for item in agents.public()] == [
        ("default", "builtin", "default"), ("agent-a", "config", "agent-a"), ("api-b", "config", None),
        ("solve-supervisor", "config", "default")]
    # What the page shows as the default team is what a start without a selection runs.
    from matharcs.web.settings import workspace_defaults

    assert workspace_defaults(config)["solve"]["agents"] == ["agent-a", "api-b"]
    assert workspace_defaults(config)["solve"]["supervisor"] == "solve-supervisor"
    pinned = assign(config, Workflow.SOLVE, agents)
    # Logins do not move: a seat keeps its own namespace, the supervisor the workspace login.
    assert [(seat.id, seat.label, seat.agent, seat.backend.mode, seat.backend.model, seat.backend.codex_identity)
            for seat in pinned.solve.agent_slots] == [
        ("agent-a", "A", "agent-a", "codex", "seat-model", "agent-a"),
        ("api-b", "api-b", "api-b", "chat", "api-model", None)]
    review = pinned.solve.supervisor_backend
    assert (review.mode, review.model, review.codex_identity) == ("codex", "review-model", None)
    # The same seats can be chosen by id, in any number, like every other pool agent.
    chosen = assign(config, Workflow.FORMALIZE, agents, agents=["agent-a", "agent-a"])
    assert [seat.backend.codex_identity for seat in chosen.formalize.agent_slots] == ["agent-a", "agent-a"]


@pytest.mark.parametrize("document, message", [
    ({"solve": {"parallel_agents": 3, "agent_slots": [{"id": "a", "backend": {}}]}}, "must match the number"),
    ({"agents": [{"id": "a", "backend": {"model": "one"}}],
      "solve": {"agent_slots": [{"id": "a", "backend": {"model": "two"}}]}}, "defines agent a twice"),
    ({"solve": {"agent_slots": [{"id": "default", "backend": {}}]}}, "top-level backend"),
])
def test_inline_seats_that_cannot_become_pool_agents_are_refused(tmp_path, document, message):
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match=message):
        load_config(tmp_path)


@pytest.mark.parametrize("content, message", [
    ("backend:\n  model: [private-unclosed-value\n", r"config.yaml is not valid YAML \(line \d+, column \d+\)"),
    ("- a list\n- not settings\n", "config.yaml must be a mapping of settings"),
])
def test_a_configuration_file_that_is_not_yaml_settings_is_refused_without_quoting_it(tmp_path, content, message):
    (tmp_path / "config.yaml").write_text(content)
    with pytest.raises(ValueError, match=message) as refused:
        load_config(tmp_path)
    assert "private-unclosed-value" not in str(refused.value)
    (tmp_path / "config.yaml").write_text("# only a comment\n")
    assert load_config(tmp_path) == Config()


@pytest.mark.parametrize("legacy, message", [
    ({"backend": {"execution": "structured"}}, "structured protocol was removed"),
    ({"backend": {"mode": "manual"}}, "Manual handoff was removed"),
    ({"solve": {"coordination": "allocation"}}, "Allocation scheduling was removed"),
    ({"budget": {"max_external_cost_usd": 5}}, "allow_api_billing"),
])
def test_removed_modes_fail_loudly_instead_of_changing_meaning(legacy, message):
    with pytest.raises(ValueError, match=message):
        Config.model_validate(legacy)


def test_unknown_keys_are_still_rejected():
    with pytest.raises(ValueError):
        Config.model_validate({"solve": {"agentz": ["default"]}})


def test_example_configuration_is_valid_and_documents_the_real_defaults():
    from pathlib import Path

    example = yaml.safe_load((Path(__file__).parents[1] / "config.example.yaml").read_text())
    documented = Config.model_validate(example).model_dump(mode="json")
    defaults = Config().model_dump(mode="json")
    # The example spells the default team out; everything else must equal the code default.
    for team in ("solve", "formalize"):
        assert documented[team].pop("agents") == ["default"] and defaults[team].pop("agents") is None
    assert documented == defaults


def test_example_problems_load():
    from pathlib import Path

    for name in ("add_zero", "odd_sum"):
        path = Path(__file__).parents[1] / "examples" / f"{name}.problem.json"
        assert Problem.model_validate_json(path.read_text()).statement


def test_team_comparison_script_runs_one_solve_per_team(store, config):
    import importlib.util
    from pathlib import Path

    from agents import STATEMENT, TeamBackend

    spec = importlib.util.spec_from_file_location(
        "compare_teams", Path(__file__).parents[1] / "scripts" / "compare_teams.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = Orchestrator(store, TeamBackend(agents="all"))
    rows = module.compare(engine, config, Problem(id="identity", title="Identity", statement=STATEMENT),
                          [["default"], ["default", "default"]])
    assert [row["team"] for row in rows] == [["default"], ["default", "default"]]
    assert all(row["state"] == "COMPLETED" and row["accepted_candidate_id"] for row in rows)
    assert rows[1]["model_calls"] > rows[0]["model_calls"]  # the second seat really worked
    assert "| default, default |" in module.table(rows)


PROVIDER = {"lab": {"label": "Lab", "chat": {"base_url": "https://llm.example.org/v1", "api_key_env": "LAB_KEY", "tools": []},
                    "models": [{"id": "lab-large", "reasoning_efforts": ["low", "high"], "default_reasoning_effort": "high"}]}}


def test_a_pool_agent_can_name_a_configured_provider_without_spelling_out_its_transport(tmp_path):
    config = Config(model_providers=PROVIDER)
    # This is exactly what `matharcs agents add --provider` and the browser form send.
    backend = BackendConfig.model_validate({"provider": "lab", "model": "lab-large"})
    assert backend.mode == "chat"
    AgentRosterStore(tmp_path).save(AgentRoster(agents=[Agent(id="lab", backend=backend)]))
    resolved = AgentPool.load(tmp_path, config).get("lab").backend
    assert (resolved.mode, resolved.chat.base_url, resolved.chat.api_key_env) == (
        "chat", "https://llm.example.org/v1", "LAB_KEY")
    assert BackendConfig.model_validate({"provider": "codex"}).mode == "codex"
    with pytest.raises(ValueError, match="conflict"):
        AgentPool(config, AgentRoster(agents=[Agent(id="x", backend={"provider": "lab", "mode": "codex"})])).get("x")
    with pytest.raises(ValueError, match="Unknown model provider"):
        AgentPool(Config(), AgentRoster(agents=[Agent(id="x", backend={"provider": "lab"})])).get("x")


def test_one_run_overrides_are_held_to_the_provider_s_declared_capabilities():
    config = Config(model_providers=PROVIDER)
    agents = pool(config, Agent(id="lab", backend={"provider": "lab", "model": "lab-large", "reasoning_effort": "high"}))
    assert assign(config, Workflow.FIND, agents, agent="lab", reasoning_effort="low").backend.reasoning_effort == "low"
    with pytest.raises(ValueError, match="does not support this reasoning effort"):
        assign(config, Workflow.FIND, agents, agent="lab", reasoning_effort="max")
    with pytest.raises(ValueError, match="does not support this reasoning effort"):
        assign(config, Workflow.SOLVE, agents, agents=["default"], supervisor="lab", reasoning_effort="max")
