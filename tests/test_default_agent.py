"""MathARCS has no built-in agent: every pool agent is a peer, and `default` names a login.

Earlier versions had a built-in agent, `default`, whose Codex login is kept in
.matharcs/codex-home. That login and every saved run stay where they are; an ordinary agent
adopts the login by naming it (codex_identity: default).
"""

import json
import re

import pytest
from agents import STATEMENT, AssistantBackend, fake_lean
from test_legacy_routes import ROUTE, ROUTE_SHA256
from test_web import serving
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.config import Agent, BackendConfig, Config, load_config
from matharcs.models import Problem, Workflow
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.credentials import known_credential_env_names
from matharcs.providers.pool import AgentPool, AgentRoster, AgentRosterStore, assign, original_login
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.routes import route_fingerprint
from matharcs.storage.core import Store
from matharcs.web.jobs import BusyError
from matharcs.web.service import WebService

CONFIG = "backend:\n  model: gpt-6-astra\n  codex_command: /opt/scripted/codex\n"
RESERVED = "`default` names the workspace's original Codex login"
NO_BUILTIN = "MathARCS no longer has a built-in `default` agent"
runner = CliRunner()


def cli(root, *args):
    return runner.invoke(app, ["--root", str(root), *args])


def save_pool(root, *agents):
    AgentRosterStore(root).save(AgentRoster(agents=list(agents)))


def test_backend_is_not_an_agent_and_an_empty_pool_names_the_way_out(tmp_path, monkeypatch):
    fake_lean(monkeypatch)
    (tmp_path / "config.yaml").write_text(CONFIG)
    config = load_config(tmp_path)
    pool = AgentPool.load(tmp_path, config)
    assert pool.ids() == []
    steps = r"agent pool is empty: add an agent \(`matharcs agents add <id>`.*then sign it in"
    for workflow in Workflow:
        with pytest.raises(ValueError, match=steps) as refused:
            assign(config, workflow, pool)
        assert "--account default" not in str(refused.value)
    listed = cli(tmp_path, "agents")
    assert listed.exit_code == 0 and "agent pool is empty" in listed.output
    for args in (["agents", "test"], ["solve", "--prompt", STATEMENT], ["find", "--query", "primes"]):
        refused = cli(tmp_path, *args)
        assert refused.exit_code == 2 and "agent pool is empty" in refused.output, args
    assert Store(tmp_path).list_runs() == []
    assert "agent pool is empty" in json.loads(cli(tmp_path, "doctor").output)["notes"][0]
    # Where the original login holds a credential, the message says how to keep using it (a stat,
    # no read). Earlier versions also made the directory to list models, with no login in it.
    (tmp_path / ".matharcs" / "codex-home").mkdir()
    assert not original_login(tmp_path) and "--account default" not in AgentPool.load(tmp_path, config).empty_message()
    (tmp_path / ".matharcs" / "codex-home" / "auth.json").write_text("{}")
    with pytest.raises(ValueError, match="original login .*--account default"):
        AgentPool.load(tmp_path, config).first()
    with serving(WebService(tmp_path)) as (client, server):
        token = {"X-MathARCS-Token": server.csrf_token}
        listing = client.get("/api/agents").json()
        assert listing["agents"] == [] and listing["original_login"] is True
        assert listing["template"]["model"] == "gpt-6-astra" and "codex_command" not in json.dumps(listing)
        assert client.get("/api/bootstrap").json()["pool"] == []
        started = client.post("/api/runs", headers=token, json={"workflow": "find"})
        assert started.status_code == 400 and "agent pool is empty" in started.json()["error"]
        # The built-in agent's own route is gone with it.
        assert client.post("/api/agents/default", headers=token, json={"edits": None}).status_code == 404


def test_default_is_reserved_as_an_agent_id(tmp_path):
    with pytest.raises(ValueError, match=RESERVED):
        Config(agents=[{"id": "default"}])
    with pytest.raises(ValueError, match=RESERVED):
        AgentRoster(agents=[{"id": "default"}])
    added = cli(tmp_path, "agents", "add", "default")
    assert added.exit_code == 2 and RESERVED in added.output and "--account default" in added.output
    assert not AgentRosterStore(tmp_path).path.exists()
    with serving(WebService(tmp_path)) as (client, server):
        refused = client.post("/api/agents", headers={"X-MathARCS-Token": server.csrf_token},
                              json={"agents": [{"id": "default", "backend": {"mode": "codex"}}]})
        assert refused.status_code == 400 and RESERVED in refused.json()["error"]


@pytest.mark.parametrize("auth, home", [("chatgpt", "codex-home"), ("api_key", "codex-api-home")])
def test_an_agent_adopts_the_original_login_and_pins_it_as_the_built_in_agent_did(tmp_path, auth, home):
    deep = Agent(id="deep", backend=BackendConfig(codex_identity="default", codex_auth=auth, model="deep-model"))
    save_pool(tmp_path, deep)
    config = Config()
    pool = AgentPool.load(tmp_path, config)
    # Stored and listed by its namespace; pinned with none, as the former built-in agent's routes were.
    assert AgentRosterStore(tmp_path).load().agents[0].backend.codex_identity == "default"
    assert [item["account"] for item in pool.public()] == (["default"] if auth == "chatgpt" else [None])
    team = assign(config, Workflow.SOLVE, pool, agents=["deep", "deep"], supervisor="deep")
    again = Config.model_validate(team.model_dump(mode="json"))
    routes = [seat.backend for seat in again.solve.agent_slots] + [again.solve.supervisor_backend, again.backend]
    assert [route.codex_identity for route in routes] == [None] * 4
    for route in routes:
        assert NativeWorkBackend(route, tmp_path).identity.home == tmp_path.resolve() / ".matharcs" / home
    assert assign(config, Workflow.FIND, pool).backend.codex_identity is None


def test_an_adopted_route_is_byte_for_byte_the_former_built_in_agents_route(tmp_path):
    adopted = Agent(id="main", backend=BackendConfig.model_validate({**ROUTE, "codex_identity": "default"}))
    pool = AgentPool(Config(), AgentRoster(agents=[adopted]), tmp_path)
    seat = assign(Config(), Workflow.SOLVE, pool).solve.agent_slots[0].backend
    assert seat.model_dump(mode="json") == ROUTE and route_fingerprint(seat) == ROUTE_SHA256


def test_default_is_refused_when_it_could_name_two_logins(tmp_path):
    deep = Agent(id="deep", backend=BackendConfig(codex_identity="default"))
    # Earlier, `default` followed config.yaml's backend.codex_identity to that namespace.
    followed = AgentPool(Config(backend={"codex_identity": "main"}), AgentRoster(agents=[deep]), tmp_path)
    with pytest.raises(ValueError, match=r"used to follow backend.codex_identity \(main\); set this "
                                         r"agent's codex_identity to main to keep that login"):
        followed.get("deep")
    # Following `default`, it reached codex-accounts/default, which no pool agent can name.
    former = AgentPool(Config(backend={"codex_identity": "default"}), AgentRoster(agents=[deep]), tmp_path)
    with pytest.raises(ValueError, match=r"\(default\) to the login in \.matharcs/codex-accounts/default, "
                                         r"which no pool agent can adopt") as refused:
        former.get("deep")
    assert "codex-home" not in str(refused.value) and "a login of its own" in str(refused.value)
    # A login kept under the literal name `default`: both directories are named, neither is chosen.
    (tmp_path / ".matharcs" / "codex-accounts" / "default").mkdir(parents=True)
    pool = AgentPool(Config(), AgentRoster(agents=[deep]), tmp_path)
    both = r"\(\.matharcs/codex-home\), but \.matharcs/codex-accounts/default also exists"
    with pytest.raises(ValueError, match=both):
        pool.get("deep")
    with pytest.raises(ValueError, match="No agent was named, so this task took deep, the first agent"):
        assign(Config(), Workflow.FIND, pool)
    # An API-key route checks its own directories; a link counts as a directory.
    keyed = AgentPool(Config(), AgentRoster(agents=[
        Agent(id="keyed", backend=BackendConfig(codex_identity="default", codex_auth="api_key"))]), tmp_path)
    assert keyed.get("keyed").backend.codex_identity is None
    (tmp_path / ".matharcs" / "codex-api-accounts").mkdir()
    (tmp_path / ".matharcs" / "codex-api-accounts" / "default").symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="codex-api-accounts/default also exists"):
        keyed.get("keyed")


def test_settings_an_earlier_version_kept_for_its_built_in_agent(tmp_path, monkeypatch):
    fake_lean(monkeypatch)
    monkeypatch.setattr("matharcs.cli.agents._login_status", lambda store, agent: "signed in")
    store = AgentRosterStore(tmp_path)
    store.directory.mkdir()
    lab = {"id": "lab", "label": None, "backend": {"mode": "codex", "codex_identity": "lab"}}
    # `"default": null`, which every earlier save wrote, is dropped without a word.
    store.path.write_text(json.dumps({"agents": [lab], "default": None}))
    assert [agent.id for agent in store.load().agents] == ["lab"] and store.legacy_default() is None
    assert "former built-in" not in cli(tmp_path, "agents").output
    assert cli(tmp_path, "agents", "add", "spare", "--kind", "responses").exit_code == 0
    assert "default" not in json.loads(store.path.read_text())
    # Anything else is kept as it was: it defines no agent, and it is reported once per command.
    edits = {"label": "Main", "removed": True, "backend": {
        "model": "gpt-6.2-sol", "codex_auth": "api_key", "codex_api_key_env": "LEGACY_KEY"}}
    store.path.write_text(json.dumps({"agents": [lab], "default": edits}))
    assert AgentPool.load(tmp_path, Config()).ids() == ["lab"]
    note = "agents.json keeps settings of the former built-in agent (label Main, model gpt-6.2-sol"
    listed = cli(tmp_path, "agents").output
    assert listed.count(note) == 1 and "add an agent with --account default" in listed
    assert any(note in line for line in json.loads(cli(tmp_path, "doctor").output)["notes"])
    for args in (["agents", "add", "spare", "--kind", "responses"], ["agents", "remove", "spare"]):
        assert cli(tmp_path, *args).exit_code == 0
        assert json.loads(store.path.read_text())["default"] == edits
    with serving(WebService(tmp_path)) as (client, server):
        token = {"X-MathARCS-Token": server.csrf_token}
        assert client.get("/api/agents").json()["legacy_default"]["model"] == "gpt-6.2-sol"
        saved = client.post("/api/agents", headers=token, json={"agents": [{"id": "lab"}]})
        assert saved.status_code == 200 and saved.json()["legacy_default"]["removed"] is True
        # The page's own requests stay strict.
        refused = client.post("/api/agents", headers=token, json={"agents": [], "default": None})
        assert refused.status_code == 400
    assert json.loads(store.path.read_text())["default"] == edits
    # A key variable named only there is still blanked in agent shells.
    assert "LEGACY_KEY" in known_credential_env_names(tmp_path)


def test_a_task_naming_no_agent_takes_the_first_and_formalize_the_first_codex_agent(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("agents:\n  - id: api\n    backend: {mode: chat}\n")
    save_pool(tmp_path, Agent(id="codex-a"), Agent(id="codex-b"))
    config = load_config(tmp_path)
    pool = AgentPool.load(tmp_path, config)
    assert pool.ids() == ["api", "codex-a", "codex-b"]  # config.yaml first, then agents.json
    assert assign(config, Workflow.FIND, pool).find.agent == "api"
    assert [seat.agent for seat in assign(config, Workflow.SOLVE, pool).solve.agent_slots] == ["api"]
    config.formalize.parallel_agents = 2
    formal = assign(config, Workflow.FORMALIZE, pool)
    assert [(seat.id, seat.backend.mode) for seat in formal.formalize.agent_slots] == [
        ("codex-a", "codex"), ("codex-a-2", "codex")]
    # Without a Codex agent, `run` refuses before Solve spends anything.
    save_pool(tmp_path)
    refused = cli(tmp_path, "run", "--prompt", STATEMENT)
    assert refused.exit_code == 2 and "the pool has no Codex agent" in refused.output
    assert Store(tmp_path).list_runs() == []
    # The command line says which agent it took.
    save_pool(tmp_path, Agent(id="codex-a"))
    (tmp_path / "config.yaml").write_text("budget: {max_wall_time_minutes: 1, max_iterations: 4}\n"
                                          "find: {fetch_sources: false}\n")
    item = {"id": "p1", "title": "A problem", "statement": "Prove X.", "status": "UNKNOWN"}
    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend", lambda settings, root=None, **kwargs:
                        AssistantBackend({"kind": "selection", "summary": "one", "problem": item, "shortlist": [item]}))
    found = cli(tmp_path, "find", "--query", "primes", "--count", "1")
    assert found.exit_code == 0, found.output
    assert "No agent named; using codex-a (Codex · ChatGPT), the first in the pool." in found.output
    assert "No agent named" not in cli(tmp_path, "find", "--query", "primes", "--agent", "codex-a").output


def test_selections_that_still_name_default_get_a_targeted_hint(tmp_path):
    (tmp_path / "config.yaml").write_text("solve:\n  agents: [default]\nfind:\n  agent: default\n")
    save_pool(tmp_path, Agent(id="codex-a"))
    config = load_config(tmp_path)  # Saved selections that name it stay valid configuration.
    pool = AgentPool.load(tmp_path, config)
    for workflow, selection in ((Workflow.SOLVE, {}), (Workflow.FIND, {}),
                                (Workflow.FORMALIZE, {"agents": ["codex-a"], "supervisor": "default"})):
        with pytest.raises(ValueError, match=NO_BUILTIN):
            assign(config, workflow, pool, **selection)
    for args in (["agents", "login", "default"], ["agents", "remove", "default"], ["agents", "test", "default"]):
        result = cli(tmp_path, *args)
        assert result.exit_code == 2 and NO_BUILTIN in result.output and "--account default" in result.output, args
    assert cli(tmp_path, "agents", "login").exit_code == 2  # The agent is always named.


def test_a_login_in_use_by_a_running_task_is_not_replaced(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("agents:\n  - id: main\n    backend: {codex_identity: default}\n"
                                          "  - id: other\n")
    service = WebService(tmp_path)
    run = Orchestrator(service.store).create(load_config(tmp_path), Problem(id="p", title="P", statement=STATEMENT),
                                             workflow=Workflow.SOLVE, agents=["main"])
    monkeypatch.setattr("matharcs.web.jobs.Jobs.running", lambda self, run_id, **options: run_id == run.id)
    # The run pinned no namespace; the agent's backend is resolved the same way.
    with pytest.raises(BusyError):
        service.ensure_account_change_allowed(None)
    service.ensure_account_change_allowed("other")
    refused = cli(tmp_path, "agents", "login", "main")
    assert refused.exit_code == 2 and f"Running task {run.id} signs in from .matharcs/codex-home" in refused.output
    # Signing in again over a stored login takes an explicit --replace.
    monkeypatch.setattr("matharcs.web.jobs.Jobs.running", lambda self, run_id, **options: False)
    stored = tmp_path / ".matharcs" / "codex-accounts" / "other"
    stored.mkdir(parents=True)
    (stored / "auth.json").write_text("{}")
    again = cli(tmp_path, "agents", "login", "other")
    assert again.exit_code == 2 and "already holds a login" in again.output and "--replace" in again.output


def test_signing_in_again_replaces_a_stored_login_only_when_asked(tmp_path, monkeypatch):
    log, stub = tmp_path / "codex-calls.log", tmp_path / "scripted-codex"
    stub.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "codex-cli 0.0.0-test"; exit 0; fi\n'
                    'printf "%s|%s\\n" "$CODEX_HOME" "$*" >> "$CODEX_CALLS_LOG"\n')
    stub.chmod(0o755)
    monkeypatch.setenv("CODEX_CALLS_LOG", str(log))
    save_pool(tmp_path, Agent(id="lab", backend=BackendConfig(codex_command=str(stub))))
    home = tmp_path.resolve() / ".matharcs" / "codex-accounts" / "lab"
    assert cli(tmp_path, "agents", "login", "lab").exit_code == 0
    # A stored credential needs --replace, whatever `codex login status` would make of it.
    (home / "auth.json").write_text("{}")
    refused = cli(tmp_path, "agents", "login", "lab")
    assert refused.exit_code == 2 and "--replace" in refused.output
    replaced = cli(tmp_path, "agents", "login", "lab", "--replace", "--device-auth")
    assert replaced.exit_code == 0, replaced.output
    # Both times `codex login` ran in the agent's own login home, nowhere else.
    calls = [line.split("|") for line in log.read_text().splitlines()]
    assert [where for where, _ in calls] == [str(home)] * 2
    assert calls[0][1].endswith(" login") and calls[1][1].endswith(" login --device-auth")


def test_an_agent_the_pool_cannot_resolve_is_listed_and_tested_as_unusable_beside_the_others(tmp_path, monkeypatch):
    save_pool(tmp_path, Agent(id="cx"), Agent(id="main", backend=BackendConfig(codex_identity="default")))
    (tmp_path / ".matharcs" / "codex-accounts" / "default").mkdir(parents=True)
    monkeypatch.setattr("matharcs.cli.agents._login_status", lambda store, agent: "signed in")
    listed = cli(tmp_path, "agents")
    assert listed.exit_code == 0, listed.output
    assert re.search(r"^cx\tcodex\t.*\tsigned in$", listed.output, re.M)
    assert re.search(r"^main\tcodex\t.*\tunusable: Agent main: codex_identity: default names", listed.output, re.M)
    asked = []
    monkeypatch.setattr("matharcs.providers.probe.probe", lambda backend, root, config, *, timeout: (
        asked.append(backend.codex_identity) or {"ok": True, "seconds": 0.1, "model": None, "error": None}))
    tested = cli(tmp_path, "agents", "test")
    assert tested.exit_code == 1 and asked == ["cx"]  # the others are still tested
    assert re.search(r"^cx\tok\t", tested.output, re.M)
    assert re.search(r"^main\tunusable: Agent main: .*codex-accounts/default also exists", tested.output, re.M)
    named = cli(tmp_path, "agents", "test", "cx", "main")
    assert named.exit_code == 2 and asked == ["cx"]  # a named one is refused before any request
