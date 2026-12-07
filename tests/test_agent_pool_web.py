"""The workspace agent pool over HTTP: connection profiles, logins, admission and pinned seats.

No real account is read and no model is called: logins are scripted, agents are scripted.
"""

import json
import os
import stat
import sys
import threading

import pytest
import yaml
from agents import STATEMENT, TeamBackend, pooled
from test_web import SIGNED_IN, serving
from test_web_account import SCRIPT

from matharcs.config import AgentSlot, BackendConfig, Config
from matharcs.models import Problem, Workflow
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.pool import AgentPool, AgentRoster, AgentRosterStore
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.account import AccountRPC, CodexAccount
from matharcs.web.service import WebService


def agent(identifier="agent-a", mode="codex", **backend):
    return {
        "id": identifier, "label": identifier,
        "backend": {"mode": mode, "model": "test-model", "chat": {
            "api_key_env": "TEST_AGENT_API_KEY", "base_url": "https://api.example.test/v1",
            "tools": [],
        }, **backend},
    }


class FakeAccount:
    def __init__(self, command, root=None, profile=None, excluded_env=()):
        self.profile = profile
        self.excluded_env = excluded_env
        self.calls = []
        self.closed = False
        self.signed_in = True

    def status(self):
        self.calls.append("status")
        return {**SIGNED_IN, "authenticated": self.signed_in}

    def start(self):
        self.calls.append("login")
        return self.status()

    def switch(self):
        self.calls.append("switch")
        return self.status()

    def logout(self):
        self.calls.append("logout")
        self.signed_in = False
        return self.status()

    def cancel(self):
        self.calls.append("cancel")
        return self.status()

    def close(self):
        self.closed = True


def save_roster(root, agents):
    store = AgentRosterStore(root)
    store.save(AgentRoster.model_validate({"agents": agents}))
    return store


def write_config(root, **settings):
    (root / "config.yaml").write_text(yaml.safe_dump(
        Config.model_validate(settings).model_dump(mode="json")))


def problem(identifier="pool-problem"):
    return Problem(id=identifier, title="Identity", statement=STATEMENT)


def test_private_roster_roundtrip_contains_env_names_never_values(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    store = save_roster(tmp_path, [agent(), agent("agent-b", "chat")])
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert len(store.load().agents) == 2
    public = AgentPool.load(tmp_path, Config()).public()
    # config.yaml's backend is no agent: the pool is exactly the agents saved.
    assert [(item["id"], item["source"], item["kind"]) for item in public] == [
        ("agent-a", "workspace", "codex"), ("agent-b", "workspace", "responses")]
    listed = {item["id"]: item for item in public}
    assert (listed["agent-b"]["api_key_env"], listed["agent-b"]["api_key_configured"]) == (
        "TEST_AGENT_API_KEY", True)
    # A subscription agent names no key at all.
    assert (listed["agent-a"]["api_key_env"], listed["agent-a"]["api_key_configured"]) == (None, None)
    assert "synthetic-private-key" not in store.path.read_text()
    assert "synthetic-private-key" not in json.dumps(public)
    assert store.load().agents[0].backend.codex_identity == "agent-a"
    assert (listed["agent-a"]["account"], listed["agent-b"]["account"]) == ("agent-a", None)
    monkeypatch.delenv("TEST_AGENT_API_KEY")
    assert AgentPool.load(tmp_path, Config()).public()[1]["api_key_configured"] is False


@pytest.mark.parametrize("link", ["directory", "symlink", "hardlink"])
def test_roster_rejects_linked_settings(tmp_path, link):
    store = AgentRosterStore(tmp_path)
    if link == "directory":
        target = tmp_path / "elsewhere"
        target.mkdir()
        store.directory.symlink_to(target, target_is_directory=True)
    else:
        store.directory.mkdir()
        target = tmp_path / "elsewhere.json"
        target.write_text('{"agents":[]}')
        if link == "symlink":
            store.path.symlink_to(target)
        else:
            os.link(target, store.path)
    with pytest.raises(ValueError):
        store.load()
    with pytest.raises(ValueError):
        store.save(AgentRoster())


INVALID_CONNECTIONS = [
    {"id": "../elsewhere"},
    {"backend": {"mode": "chat", "chat": {"api_key_env": "sk-not-an-env-name"}}},
    {"backend": {"mode": "codex", "codex_auth": "api_key", "codex_api_key_env": "sk-not-an-env-name"}},
    {"backend": {"mode": "chat", "chat": {"api_key": "private"}}},
    {"backend": {"mode": "chat", "chat": {"tools": [{"authorization": "private"}]}}},
    {"backend": {"mode": "chat", "chat": {"tools": [{"type": "mcp", "headers": {"X-Api-Key": "private"}}]}}},
    {"backend": {"mode": "chat", "chat": {"base_url": "https://user:password@example.test"}}},
    # A Responses API agent has no Codex login to name or share.
    {"backend": {"mode": "chat", "codex_identity": "agent-a"}},
    {"backend": {"mode": "codex", "codex_identity": "../another-workspace"}},
    # Transports removed with the structured protocol.
    {"backend": {"mode": "manual"}},
    {"backend": {"mode": "codex", "execution": "structured"}},
]


@pytest.mark.parametrize("change", INVALID_CONNECTIONS)
def test_invalid_connections_do_not_persist(tmp_path, change):
    with pytest.raises(ValueError):
        save_roster(tmp_path, [{**agent(), **change}])
    assert not AgentRosterStore(tmp_path).path.exists()


@pytest.mark.parametrize("change", INVALID_CONNECTIONS)
def test_http_refuses_unsafe_connections_without_echoing_or_saving_them(tmp_path, change):
    service = WebService(tmp_path)
    with serving(service) as (client, server):
        response = client.post("/api/agents", json={"agents": [agent("kept"), {**agent(), **change}]},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400, response.text
        for value in ("private", "password", "sk-not-an-env-name"):
            assert value not in response.text
        assert client.get("/api/agents").json()["agents"] == []
    # All or nothing: the valid entry of a refused request is not saved either.
    assert not AgentRosterStore(tmp_path).path.exists()


def previous_version_slot(identifier, **changes):
    """What MathARCS 0.1 wrote for one slot: every backend field, including since removed ones."""
    backend = {**BackendConfig(model="test-model", codex_identity=identifier).model_dump(mode="json"),
               "execution": "native", "timeout_seconds": 300, "max_retries": 2, **changes}
    return {"id": identifier, "label": identifier.upper(), "backend": backend}


def test_agents_saved_by_the_previous_version_are_read_as_pool_agents(tmp_path):
    store = AgentRosterStore(tmp_path)
    store.directory.mkdir()
    saved = json.dumps({"slots": [previous_version_slot("agent-a"), previous_version_slot("agent-b", mode="work")]})
    store.path.write_text(saved)
    assert [(item.id, item.backend.mode, item.backend.codex_identity) for item in store.load().agents] == [
        ("agent-a", "codex", "agent-a"), ("agent-b", "codex", "agent-b")]
    with serving(WebService(tmp_path)) as (client, _):
        listed = client.get("/api/agents").json()["agents"]
        assert [(item["id"], item["source"], item["kind"], item["account"]) for item in listed] == [
            ("agent-a", "workspace", "codex", "agent-a"), ("agent-b", "workspace", "codex", "agent-b")]
        assert client.get("/api/bootstrap").json()["config_error"] is None
    # Reading translates in memory only; the file is rewritten when the user next saves the pool.
    assert store.path.read_text() == saved


@pytest.mark.parametrize("removed", [{"execution": "structured"}, {"mode": "manual"}])
def test_removed_transports_in_an_old_pool_file_are_refused_not_reinterpreted(tmp_path, removed):
    store = AgentRosterStore(tmp_path)
    store.directory.mkdir()
    store.path.write_text(json.dumps({"slots": [previous_version_slot("agent-a", **removed)]}))
    with pytest.raises(ValueError, match="removed in MathARCS 0.2"):
        store.load()
    with serving(WebService(tmp_path)) as (client, server):
        # Nothing is started through a route this version no longer has, and the page says why.
        assert "removed in MathARCS 0.2" in client.get("/api/bootstrap").json()["config_error"]
        refused = client.post("/api/runs", json={"workflow": "find"},
                              headers={"X-MathARCS-Token": server.csrf_token})
        assert refused.status_code == 400


def test_pool_entries_written_by_hand_in_the_old_layout_are_read(tmp_path):
    store = AgentRosterStore(tmp_path)
    store.directory.mkdir()
    store.path.write_text(json.dumps({"slots": [agent(), agent("agent-b", "chat")]}))
    assert [item.id for item in store.load().agents] == ["agent-a", "agent-b"]
    with serving(WebService(tmp_path)) as (client, _):
        listed = client.get("/api/agents").json()["agents"]
        assert [(item["id"], item["source"]) for item in listed] == [("agent-a", "workspace"), ("agent-b", "workspace")]


def test_pool_http_csrf_and_account_scope(tmp_path):
    service = WebService(tmp_path)
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        data = client.get("/api/agents").json()
        # A new agent starts from config.yaml's backend: the page gets what its form shows of it.
        assert data["template"] == {
            "kind": "codex", "mode": "codex", "provider": None, "model": "gpt-6-astra",
            "reasoning_effort": "max", "codex_auth": "chatgpt", "codex_api_key_env": "OPENAI_API_KEY",
            "chat": {"api_key_env": "OPENAI_API_KEY", "base_url": "https://api.openai.com/v1"}}
        assert (data["agents"], data["providers"], data["original_login"], data["legacy_default"]) == (
            [], [], False, None)
        headers = {"X-MathARCS-Token": data["csrf_token"]}
        payload = {"agents": [agent(), agent("agent-b")]}
        assert client.post("/api/agents", json=payload).status_code == 403
        assert client.post("/api/agents", json=payload, headers={
            **headers, "Origin": "https://example.com",
        }).status_code == 403
        assert not AgentRosterStore(tmp_path).path.exists()
        saved = client.post("/api/agents", json=payload, headers=headers)
        assert saved.status_code == 200
        assert saved.headers["cache-control"] == "no-store"
        assert saved.json()["csrf_token"] == server.csrf_token
        assert [(item["id"], item["source"], item["editable"]) for item in saved.json()["agents"]] == [
            ("agent-a", "workspace", True), ("agent-b", "workspace", True)]
        # The entries this page manages carry the settings its form edits, never connection details.
        assert [sorted(item["backend"]) for item in saved.json()["agents"]] == [sorted(
            ["mode", "provider", "model", "reasoning_effort", "codex_auth", "codex_api_key_env", "chat",
             "codex_identity"])] * 2
        assert "codex_command" not in saved.text and "native" not in saved.text
        assert saved.json()["agents"] == client.get("/api/bootstrap").json()["pool"]
        for identifier in ("agent-a", "agent-b"):
            response = client.get(f"/api/agents/{identifier}/account")
            assert response.json()["authenticated"]
        accounts = list(server.agents.accounts.values())
        # Every agent has its own login namespace unless it names another one.
        assert [item.profile for item in accounts] == ["agent-a", "agent-b"]
        assert client.post("/api/agents/agent-a/account/logout", json={}, headers=headers).status_code == 400
        assert client.post("/api/agents/agent-a/account/logout", json={
            "confirm_account_change": True,
        }, headers=headers).status_code == 200
        assert not client.get("/api/agents/agent-a/account").json()["authenticated"]
        assert client.get("/api/agents/agent-b/account").json()["authenticated"]
        # There is no built-in agent behind `default` any more; the refusal says how to keep its login.
        former = client.get("/api/agents/default/account")
        assert former.status_code == 400 and "no longer has a built-in `default` agent" in former.json()["error"]
        assert "--account default" in former.json()["error"]
        assert client.get("/api/agents/unknown/account").status_code == 400
        assert client.get("/api/agents/agent-a/account/logout").status_code == 405
        assert len(server.agents.accounts) == 2
        # Replacing the pool closes the clients of agents that left it, and only those.
        assert client.post("/api/agents", json={"agents": [agent()]}, headers=headers).status_code == 200
        assert [item.profile for item in server.agents.accounts.values()] == ["agent-a"]
        assert [item.closed for item in accounts] == [False, True]
        assert client.get("/api/agents/agent-b/account").status_code == 400
    assert all(account.closed for account in accounts)


def test_new_agents_start_from_the_backend_template_and_edits_keep_what_the_page_never_sees(tmp_path):
    """The page posts only what its form shows. A new agent starts from config.yaml's backend; an
    edit starts from the stored agent, keeps its connection details and keeps its place."""
    write_config(tmp_path, backend={"model": "template-model", "reasoning_effort": "high",
                                    "codex_command": "/opt/scripted/codex", "native_web_search": "cached",
                                    "codex_identity": "template-login"})
    save_roster(tmp_path, [
        {"id": "first", "label": "First", "backend": {
            "mode": "codex", "codex_command": "/opt/own/codex", "native_network_access": False,
            "model": "first-model", "reasoning_effort": "low"}},
        {"id": "second", "backend": {"mode": "chat", "model": "chat-model"}},
    ])
    with serving(WebService(tmp_path)) as (client, server):
        listing = client.get("/api/agents")
        template = listing.json()["template"]
        assert (template["kind"], template["model"], template["reasoning_effort"]) == ("codex", "template-model", "high")
        # Neither the template's login nor any agent's command reaches the page.
        assert "codex_identity" not in template and "/opt/" not in listing.text
        posted = {"agents": [
            {"id": "new", "label": "New"},
            {"id": "second"},
            {"id": "first", "backend": {"mode": "codex", "codex_auth": "chatgpt", "model": "edited-model"}},
        ]}
        saved = client.post("/api/agents", json=posted, headers={"X-MathARCS-Token": server.csrf_token})
        assert saved.status_code == 200, saved.text
        # Stored agents keep their places whatever order is posted; a new one follows them.
        assert [(item["id"], item["label"]) for item in saved.json()["agents"]] == [
            ("first", "First"), ("second", None), ("new", "New")]
        assert "/opt/" not in saved.text
    stored = {agent.id: agent.backend for agent in AgentRosterStore(tmp_path).load().agents}
    first, second, new = stored["first"], stored["second"], stored["new"]
    # The edit changed the model, dropped the effort chosen for the old one, and kept the rest.
    assert (first.model, first.reasoning_effort, first.codex_command, first.native_network_access,
            first.codex_identity) == ("edited-model", None, "/opt/own/codex", False, "first")
    assert (second.mode, second.model) == ("chat", "chat-model")
    # The new agent: the template's settings, Codex with a ChatGPT login, and a login of its own.
    assert (new.mode, new.codex_auth, new.model, new.reasoning_effort, new.codex_command,
            new.native_web_search, new.codex_identity) == (
        "codex", "chatgpt", "template-model", "high", "/opt/scripted/codex", "cached", "new")


def test_connection_test_is_an_explicit_request_through_the_agents_own_route(tmp_path):
    """A live check spends the agent's quota: one agent per click, never without the token."""
    save_roster(tmp_path, [agent("agent-a", "chat"), agent("agent-b")])
    asked = []

    def scripted(backend, root, config):
        asked.append((backend.mode, backend.chat.api_key_env, root))
        refused = backend.mode == "chat"
        return {"ok": not refused, "seconds": 0.4, "model": backend.model,
                "error": "The provider refused this account (restricted, HTTP 400)" if refused else None}

    with serving(WebService(tmp_path)) as (client, server):
        server.agents.probe = scripted
        headers = {"X-MathARCS-Token": client.get("/api/agents").json()["csrf_token"]}
        assert client.post("/api/agents/agent-a/test", json={}).status_code == 403
        assert client.get("/api/agents/agent-a/test").status_code == 404
        assert client.post("/api/agents/agent-a/test", json={"model": "other"}, headers=headers).status_code == 400
        assert client.post("/api/agents/unknown/test", json={}, headers=headers).status_code == 400
        former = client.post("/api/agents/default/test", json={}, headers=headers)
        assert former.status_code == 400 and "no longer has a built-in `default` agent" in former.json()["error"]
        assert asked == []
        refused = client.post("/api/agents/agent-a/test", json={}, headers=headers)
        assert refused.status_code == 200 and refused.json() == {
            "ok": False, "seconds": 0.4, "model": "test-model",
            "error": "The provider refused this account (restricted, HTTP 400)"}
        assert client.post("/api/agents/agent-b/test", json={}, headers=headers).json()["ok"] is True
        assert asked == [("chat", "TEST_AGENT_API_KEY", tmp_path), ("codex", "TEST_AGENT_API_KEY", tmp_path)]
        # Nothing about the pool or its logins changed.
        assert [item["id"] for item in client.get("/api/agents").json()["agents"]] == ["agent-a", "agent-b"]
        assert not server.agents.accounts


def test_config_yaml_agents_cannot_be_shadowed_or_edited_from_the_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    declared = agent("declared", "chat")
    declared["backend"]["model"] = "declared-model"
    write_config(tmp_path, agents=[declared])
    before = (tmp_path / "config.yaml").read_bytes()
    service = WebService(tmp_path)
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: None)
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        headers = {"X-MathARCS-Token": server.csrf_token}
        listed = client.get("/api/agents").json()["agents"]
        assert [(item["id"], item["source"], item["editable"], item["backend"]) for item in listed] == [
            ("declared", "config", False, None)]
        # Neither a config.yaml agent nor the name of the workspace's original login can be taken.
        for identifier, reason in (("declared", "Already defined in config.yaml: declared"),
                                   ("default", "`default` names the workspace's original Codex login")):
            response = client.post("/api/agents", json={"agents": [agent("extra"), agent(identifier)]},
                                   headers=headers)
            assert response.status_code == 400 and reason in response.json()["error"]
            assert not AgentRosterStore(tmp_path).path.exists()
        duplicate = client.post("/api/agents", json={"agents": [agent("extra"), agent("extra")]}, headers=headers)
        assert duplicate.status_code == 400 and "unique" in duplicate.json()["error"]
        saved = client.post("/api/agents", json={"agents": [agent("extra")]}, headers=headers)
        assert saved.status_code == 200
        assert [(item["id"], item["source"]) for item in saved.json()["agents"]] == [
            ("declared", "config"), ("extra", "workspace")]
        # A pool file that already contains the id (written before config.yaml declared it) loses.
        shadow = agent("declared")
        shadow["backend"]["model"] = "shadow-model"
        save_roster(tmp_path, [shadow, agent("extra")])
        listed = {item["id"]: item for item in client.get("/api/agents").json()["agents"]}
        assert (listed["declared"]["source"], listed["declared"]["model"], listed["declared"]["kind"]) == (
            "config", "declared-model", "responses")
        started = client.post("/api/runs", json={"workflow": "find", "agent": "declared"}, headers=headers)
        assert started.status_code == 202, started.text
        run = service.store.load(started.json()["id"])
        assert (run.mode, run.config["backend"]["model"]) == ("chat", "declared-model")
        assert not server.agents.accounts
    assert (tmp_path / "config.yaml").read_bytes() == before


def test_agents_sharing_a_login_namespace_share_one_account(tmp_path, monkeypatch):
    service = WebService(tmp_path)
    save_roster(tmp_path, [agent("fast", codex_identity="team"),
                           agent("deep", codex_identity="team", reasoning_effort="high"), agent("solo")])
    task = Orchestrator(service.store).create(service.config(), problem(), workflow=Workflow.SOLVE, agents=["deep"])
    busy = set()
    monkeypatch.setattr(service.jobs, "running", lambda identifier: identifier in busy)
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        headers = {"X-MathARCS-Token": server.csrf_token}
        confirmed = {"confirm_account_change": True}
        listed = {item["id"]: item for item in client.get("/api/agents").json()["agents"]}
        assert [listed[name]["account"] for name in ("fast", "deep", "solo")] == ["team", "team", "solo"]
        for identifier in ("fast", "deep", "solo"):
            assert client.get(f"/api/agents/{identifier}/account").json()["authenticated"]
        assert sorted(account.profile for account in server.agents.accounts.values()) == ["solo", "team"]
        # A task that uses the login through one agent protects it from the other agent too.
        busy.add(task.id)
        for action in ("switch", "logout"):
            for identifier in ("fast", "deep"):
                refused = client.post(f"/api/agents/{identifier}/account/{action}", json=confirmed, headers=headers)
                assert refused.status_code == 409
        assert client.get("/api/agents/deep/account").json()["authenticated"]
        assert client.post("/api/agents/solo/account/switch", json=confirmed, headers=headers).status_code == 200
        busy.clear()
        # Signing the namespace out through one agent signs the other out as well.
        assert client.post("/api/agents/fast/account/logout", json=confirmed, headers=headers).status_code == 200
        assert not client.get("/api/agents/deep/account").json()["authenticated"]
        assert client.get("/api/agents/solo/account").json()["authenticated"]
        launched = []
        monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launched.append(args))
        refused = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Do not persist", "team": {"agents": ["solo", "deep"]},
        }, headers=headers)
        assert refused.status_code == 400 and "Agent deep: sign in with ChatGPT" in refused.json()["error"]
        assert not launched and len(service.store.list_runs()) == 1
    seats = task.config["solve"]["agent_slots"]
    assert [(seat["id"], seat["agent"], seat["backend"]["codex_identity"]) for seat in seats] == [
        ("deep", "deep", "team")]


def test_mixed_start_pins_each_selected_agent_and_reads_only_their_logins(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    service = WebService(tmp_path)
    # The pool's first agent, a ChatGPT login, is one this task does not select.
    save_roster(tmp_path, [agent("idle"), agent("api-first", "chat"), agent("codex-second")])
    launched = []
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launched.append((args, kwargs)))
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Synthetic test proposition",
            "team": {"agents": ["api-first", "codex-second", "codex-second"]},
        }, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
        run = service.store.load(response.json()["id"])
        assert run.mode == "chat"
        assert run.config["backend"]["chat"]["api_key_env"] == "TEST_AGENT_API_KEY"
        assert run.config["solve"]["parallel_agents"] == 3
        assert run.config["solve"]["agents"] == ["api-first", "codex-second", "codex-second"]
        seats = run.config["solve"]["agent_slots"]
        # A repeated id opens another session of the same agent, on the same login.
        assert [(seat["id"], seat["agent"], seat["label"]) for seat in seats] == [
            ("api-first", "api-first", "api-first"), ("codex-second", "codex-second", "codex-second"),
            ("codex-second-2", "codex-second", "codex-second #2")]
        assert seats[1]["backend"] == seats[2]["backend"]
        assert seats[1]["backend"]["codex_identity"] == "codex-second"
        assert run.config["backend"] == seats[0]["backend"]
        assert run.config["solve"]["supervisor"] is None and run.config["solve"]["supervisor_backend"] is None
        shown = response.json()["settings"]["team"]
        assert [(seat["id"], seat["agent"], seat["mode"]) for seat in shown["seats"]] == [
            ("api-first", "api-first", "chat"), ("codex-second", "codex-second", "codex"),
            ("codex-second-2", "codex-second", "codex")]
        assert shown["agents"] == ["api-first", "codex-second", "codex-second"]
        assert "synthetic-private-key" not in response.text
        assert "synthetic-private-key" not in client.get(f"/api/runs/{run.id}").text
        # One status read for the selected login namespace; no other login is consulted.
        account, = server.agents.accounts.values()
        assert account.profile == "codex-second" and account.calls == ["status"]
    assert launched == [((run.id, "drive"), {})]
    assert "synthetic-private-key" not in json.dumps(run.config)


@pytest.mark.parametrize("failure,reason", [
    ("missing_key", "Agent agent-b: Chat API requires TEST_AGENT_API_KEY"),
    ("missing_model", "Agent agent-b: Chat API requires --model"),
    ("billing_refused", "allow_api_billing"),
    ("legacy_zero_cost", "allow_api_billing"),
    ("signed_out", "Agent agent-a: sign in with ChatGPT"),
    ("supervisor_signed_out", "Agent Supervisor: sign in with ChatGPT"),
    ("unknown_agent", "Unknown agent 'removed'"),
    ("unknown_supervisor", "Unknown agent 'removed'"),
    ("find_with_team", "single assistant"),
    ("no_seats", "team.agents"),
])
def test_pool_preflight_rejects_before_problem_or_run_creation(tmp_path, monkeypatch, failure, reason):
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    service = WebService(tmp_path)
    save_roster(tmp_path, [agent(), agent("agent-b", "chat")])
    monkeypatch.setattr(service.jobs, "launch", lambda *a, **kw: pytest.fail("Must not launch"))
    team = {"agents": ["agent-a", "agent-b"]}
    payload = {"workflow": "solve", "statement": "Do not persist", "team": team}
    if failure == "missing_key":
        monkeypatch.delenv("TEST_AGENT_API_KEY")
    elif failure == "missing_model":
        monkeypatch.delenv("OPENAI_MODEL", raising=False)
        missing = agent("agent-b", "chat")
        missing["backend"]["model"] = None
        save_roster(tmp_path, [agent(), missing])
    elif failure == "billing_refused":
        write_config(tmp_path, budget={"allow_api_billing": False})
    elif failure == "legacy_zero_cost":
        (tmp_path / "config.yaml").write_text("budget:\n  max_external_cost_usd: 0\n")
    elif failure == "supervisor_signed_out":
        team.update(agents=["agent-b"], supervisor="agent-a")
    elif failure == "unknown_agent":
        team["agents"].append("removed")
    elif failure == "unknown_supervisor":
        team["supervisor"] = "removed"
    elif failure == "find_with_team":
        payload = {"workflow": "find", "team": team}
    elif failure == "no_seats":
        team["agents"] = []
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        if failure in {"signed_out", "supervisor_signed_out"}:
            server.agents.account(server.agents.backend("agent-a")).signed_in = False
        response = client.post("/api/runs", json=payload, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400, response.text
        assert reason in response.json()["error"]
        assert "synthetic-private-key" not in response.text
    assert not service.store.list_runs()
    assert not service.store.list_problems()


def test_assistant_preflight_names_the_selected_agent(tmp_path, monkeypatch):
    service = WebService(tmp_path)
    # The pool's first agent, a ChatGPT login, is not the one selected.
    save_roster(tmp_path, [agent("idle"), agent("writer")])
    monkeypatch.setattr(service.jobs, "launch", lambda *a, **kw: pytest.fail("Must not launch"))
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        server.agents.account(server.agents.backend("writer")).signed_in = False
        response = client.post("/api/runs", json={"workflow": "find", "agent": "writer"},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400
        assert [account.profile for account in server.agents.accounts.values()] == ["writer"]
        assert response.json()["error"].startswith("Agent writer: ")
        assert "No agent was named" not in response.json()["error"]
        # A task that names no agent takes the pool's first, and a refusal says it was taken so.
        server.agents.account(server.agents.backend("idle")).signed_in = False
        for body in ({"workflow": "find"}, {"workflow": "solve", "statement": "Do not persist"}):
            response = client.post("/api/runs", json=body, headers={"X-MathARCS-Token": server.csrf_token})
            assert response.status_code == 400 and response.json()["error"] == (
                "Agent idle: sign in with ChatGPT on the Agent pool page. "
                "No agent was named, so this task took idle, the first agent in the pool.")


@pytest.mark.parametrize("change", ["removed", "edited"])
def test_resume_uses_pinned_seats_after_pool_edited_or_removed(tmp_path, monkeypatch, change):
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    service = WebService(tmp_path)
    store = save_roster(tmp_path, [agent("api-first", "chat"), agent("codex-second")])
    run = Orchestrator(service.store).create(
        service.config(), problem("snapshot"), workflow=Workflow.SOLVE,
        agents=["api-first", "codex-second"])
    pinned = service.store.load(run.id).config
    replacement = []
    if change == "edited":
        # The same ids now name another endpoint, model and login.
        replacement = [agent("api-first", "codex", model="replaced-model"),
                       agent("codex-second", codex_identity="another-login", model="replaced-model")]
    store.save(AgentRoster.model_validate({"agents": replacement}))
    launched = []
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launched.append((args, kwargs)))
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        headers = {"X-MathARCS-Token": server.csrf_token}
        response = client.post(f"/api/runs/{run.id}/resume", json={"budget_minutes": 2}, headers=headers)
        assert response.status_code == 202, response.text
        # Readiness is checked for the task's own routes, whatever the pool says today.
        assert {account.profile for account in server.agents.accounts.values()} == {"codex-second"}
        queued = launched[0][1]["config"]
        assert [item["id"] for item in queued["solve"]["agent_slots"]] == ["api-first", "codex-second"]
        assert queued["solve"]["agent_slots"] == pinned["solve"]["agent_slots"]
        assert queued["backend"] == pinned["backend"] and queued["budget"]["max_wall_time_minutes"] == 2
        shown = client.get(f"/api/runs/{run.id}").json()["settings"]["team"]["seats"]
        assert [(seat["id"], seat["mode"], seat["model"]) for seat in shown] == [
            ("api-first", "chat", "test-model"), ("codex-second", "codex", "test-model")]
        # A new task is seated from the pool as it is now.
        again = client.post("/api/runs", json={
            "workflow": "solve", "statement": "A new task", "team": {"agents": ["api-first", "codex-second"]},
        }, headers=headers)
        if change == "removed":
            assert again.status_code == 400 and "The agent pool is empty" in again.json()["error"]
        else:
            assert again.status_code == 202, again.text
            fresh = service.store.load(again.json()["id"]).config["solve"]["agent_slots"]
            assert [(seat["backend"]["mode"], seat["backend"]["model"], seat["backend"]["codex_identity"])
                    for seat in fresh] == [("codex", "replaced-model", "api-first"),
                                           ("codex", "replaced-model", "another-login")]
    assert service.store.load(run.id).config == pinned
    assert "synthetic-private-key" not in json.dumps(pinned)


@pytest.mark.parametrize("dedicated", [False, True])
def test_team_chosen_in_the_browser_replaces_the_one_config_yaml_defines(tmp_path, monkeypatch, dedicated):
    """Seats a 0.1 config.yaml defined inline are pool agents and the default team; the form overrides both."""
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    config = Config()
    config.backend.model = "visible-default-model"
    pooled(config)  # config.yaml also declares a pool agent of its own, `agent`
    inline = agent("api-slot", "chat")
    config.solve.agent_slots = [AgentSlot(id="api-slot", backend=BackendConfig.model_validate(inline["backend"]))]
    if dedicated:
        config.solve.supervisor_backend = config.backend.model_copy(deep=True)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config.model_dump(mode="json")))
    service = WebService(tmp_path)
    monkeypatch.setattr(service.jobs, "launch", lambda *a, **kw: None)
    with serving(service, account_status=SIGNED_IN) as (client, server):
        headers = {"X-MathARCS-Token": server.csrf_token}
        # The page lists what config.yaml defines, and offers it as the default team.
        shown = client.get("/api/bootstrap").json()
        assert [(item["id"], item["source"]) for item in shown["pool"]] == [
            ("agent", "config"), ("api-slot", "config"),
            *([("solve-supervisor", "config")] if dedicated else [])]
        assert shown["defaults"]["solve"]["agents"] == ["api-slot"]
        assert shown["defaults"]["solve"]["supervisor"] == ("solve-supervisor" if dedicated else None)
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Explicit browser choice",
            "team": {"agents": ["agent"]}, "model": "visible-selection",
        }, headers=headers)
        assert response.status_code == 202, response.text
        run = service.store.load(response.json()["id"])
        seats = run.config["solve"]["agent_slots"]
        assert [(seat["id"], seat["agent"], seat["backend"]["mode"]) for seat in seats] == [
            ("agent", "agent", "codex")]
        # The form states the whole team: no supervisor chosen means seat 1 supervises.
        assert run.config["solve"]["supervisor"] is None
        assert run.config["solve"]["supervisor_backend"] is None
        assert run.config["backend"]["model"] == "visible-selection"
        assert run.mode == "codex"
        # Without a selection the configured team runs: the same seats, drawn from the pool.
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Configured seats"}, headers=headers)
        assert response.status_code == 202, response.text
        configured = service.store.load(response.json()["id"])
        seats = configured.config["solve"]["agent_slots"]
        assert [(seat["id"], seat["agent"], seat["backend"]["mode"]) for seat in seats] == [
            ("api-slot", "api-slot", "chat")]
        assert configured.mode == "chat"
        supervisor = configured.config["solve"]["supervisor_backend"]
        assert (supervisor["model"] if dedicated else supervisor) == ("visible-default-model" if dedicated else None)
        if dedicated:
            # A supervisor that named no login keeps the workspace's original login, pinned as before.
            assert supervisor["codex_identity"] is None
            pinned = NativeWorkBackend(BackendConfig.model_validate(supervisor), tmp_path).identity.home
            assert pinned == tmp_path.resolve() / ".matharcs" / "codex-home"
            assert configured.config["solve"]["supervisor"] == "solve-supervisor"
    assert service.config().solve.agents == ["api-slot"] and not service.config().solve.agent_slots


@pytest.mark.parametrize("action", ["login", "cancel", "switch", "logout"])
def test_mixed_chat_primary_blocks_used_codex_account_changes(tmp_path, monkeypatch, action):
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    service = WebService(tmp_path)
    save_roster(tmp_path, [agent("api-first", "chat"), agent("codex-second"), agent("idle"),
                           agent("original", codex_identity="default")])
    run = Orchestrator(service.store).create(
        service.config(), problem("active"), workflow=Workflow.SOLVE, agents=["api-first", "codex-second"])
    assert run.mode == "chat"
    monkeypatch.setattr(service.jobs, "running", lambda identifier: identifier == run.id)
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        headers = {"X-MathARCS-Token": server.csrf_token}
        payload = {"confirm_account_change": True} if action in {"switch", "logout"} else {}
        response = client.post(f"/api/agents/codex-second/account/{action}", json=payload, headers=headers)
        if action in {"switch", "logout"}:
            # Refused before any account client is opened for that login.
            assert response.status_code == 409
            assert not server.agents.accounts
        else:
            # Signing in, or cancelling a pending code, cannot replace the login a worker is using.
            assert response.status_code == 200
            assert [account.calls for account in server.agents.accounts.values()] == [[action, "status"]]
        # Logins the running task does not use stay manageable, the workspace's original one included.
        for identifier in ("idle", "original"):
            other = client.post(f"/api/agents/{identifier}/account/{action}", json=payload, headers=headers)
            assert other.status_code == 200
        # An agent that adopts the original login signs in from it, as the former built-in agent did.
        assert {account.profile for account in server.agents.accounts.values()} == {
            None, "idle", *({"codex-second"} if action in {"login", "cancel"} else set())}
        assert client.post(f"/api/agents/api-first/account/{action}", json=payload,
                           headers=headers).status_code == 400


def test_named_rpc_credentials_are_separate_from_workspace_and_sibling(tmp_path, monkeypatch):
    executable = tmp_path / "scripted-codex"
    executable.write_text(f"#!{sys.executable}\n" + SCRIPT)
    executable.chmod(0o755)
    monkeypatch.setenv("ACCOUNT_TEST_LOG", str(tmp_path / "methods.log"))
    monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", "success")
    original = CodexAccount(lambda: str(executable), root=tmp_path)
    first = CodexAccount(lambda: str(executable), root=tmp_path, profile="first")
    second = CodexAccount(lambda: str(executable), root=tmp_path, profile="second")
    try:
        assert first.start()["login"]
        assert first.status()["authenticated"]
        assert not original.status()["authenticated"]
        assert not second.status()["authenticated"]
        assert second.start()["login"]
        assert second.status()["authenticated"]
        assert not second.logout()["authenticated"]
        first.close()
        assert first.status()["authenticated"]
        assert (tmp_path / ".matharcs/codex-accounts/first/auth.json").exists()
        assert not (tmp_path / ".matharcs/codex-home/auth.json").exists()
    finally:
        for account in (original, first, second):
            account.close()


def test_account_rpc_strips_other_agents_api_key_environment(tmp_path, monkeypatch):
    executable = tmp_path / "scripted-codex"
    executable.write_text(f"#!{sys.executable}\n" + SCRIPT.replace(
        "'HTTPS_PROXY', 'https_proxy', 'NO_PROXY',", "'TEST_AGENT_API_KEY', 'HTTPS_PROXY', 'https_proxy', 'NO_PROXY',",
    ))
    executable.chmod(0o755)
    monkeypatch.setenv("ACCOUNT_TEST_LOG", str(tmp_path / "methods.log"))
    monkeypatch.setenv("TEST_AGENT_API_KEY", "synthetic-private-key")
    service = WebService(tmp_path)
    codex = agent()
    codex["backend"]["codex_command"] = str(executable)
    save_roster(tmp_path, [codex, agent("api-agent", "chat")])
    with serving(service) as (client, _):
        assert client.get("/api/agents/agent-a/account").status_code == 200
        metadata = json.loads((tmp_path / "methods.log.process").read_text())
        assert metadata["environment"]["TEST_AGENT_API_KEY"] is None
        assert metadata["environment"]["CODEX_HOME"] == str(tmp_path / ".matharcs/codex-accounts/agent-a")
        assert os.environ["TEST_AGENT_API_KEY"] == "synthetic-private-key"


@pytest.mark.parametrize("completion", ["success", "cancel"])
def test_agent_rpc_releases_idle_process_but_preserves_pending_login(tmp_path, monkeypatch, completion):
    executable = tmp_path / "scripted-codex"
    executable.write_text(f"#!{sys.executable}\n" + SCRIPT)
    executable.chmod(0o755)
    monkeypatch.setenv("ACCOUNT_TEST_LOG", str(tmp_path / "methods.log"))
    monkeypatch.delenv("ACCOUNT_TEST_SIGNED_IN", raising=False)
    monkeypatch.delenv("ACCOUNT_TEST_COMPLETE", raising=False)
    if completion == "success":
        monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", "success")
    service = WebService(tmp_path)
    configured = agent()
    configured["backend"]["codex_command"] = str(executable)
    save_roster(tmp_path, [configured])
    processes = []

    class TrackedRPC(AccountRPC):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self.process)

    def account_factory(command, **kwargs):
        return CodexAccount(command, rpc_factory=TrackedRPC, **kwargs)

    with serving(service) as (client, server):
        server.agents.account_factory = account_factory
        headers = {"X-MathARCS-Token": server.csrf_token}
        account_path = "/api/agents/agent-a/account"
        assert not client.get(account_path).json()["authenticated"]
        assert len(processes) == 1 and processes[0].poll() is not None
        started = client.post(account_path + "/login", json={}, headers=headers).json()
        assert started["login"]["user_code"] == "TEST-CODE"
        pending = processes[-1]
        assert pending.poll() is None
        if completion == "cancel":
            assert client.get(account_path).json()["login"]
            assert pending.poll() is None
            completed = client.post(account_path + "/cancel", json={}, headers=headers).json()
        else:
            completed = client.get(account_path).json()
        assert completed["login"] is None
        assert completed["authenticated"] is (completion == "success")
        assert pending.poll() is not None
        assert all(account.rpc is None for account in server.agents.accounts.values())
        # The next read reconnects, preserving the credential file rather than logging out.
        assert client.get(account_path).json()["authenticated"] is (completion == "success")
        assert all(process.poll() is not None for process in processes)
        assert "account/logout" not in (tmp_path / "methods.log").read_text()


@pytest.mark.parametrize("primary_mode", ["codex", "chat"])
@pytest.mark.parametrize("api_codex", [False, True])
def test_http_pool_seats_drive_and_resume_through_exact_original_routes(
    tmp_path, monkeypatch, primary_mode, api_codex,
):
    """HTTP admission through real mixed-seat orchestration, using scripted transports."""
    service = WebService(tmp_path)

    def regroup(backend, payload, context, kwargs):
        # After the first wave the supervisor splits the same four conversations into two groups.
        if sum(call["author"] == "supervisor" for call in backend.calls) > 2:
            payload["groups"] = [{"id": "next-a", "agents": 2, "objective": "Check assumptions"},
                                 {"id": "next-b", "agents": 2, "objective": "Try another route"}]

    scripted = TeamBackend(complete=False, agents=4, supervision=regroup)
    barrier = threading.Barrier(4)
    lock = threading.Lock()
    routed, concurrency = [], {"active": 0, "peak": 0}
    roster = []
    for index in range(4):
        mode = primary_mode if index < 2 else ("chat" if primary_mode == "codex" else "codex")
        variable = f"TEST_SLOT_API_{index + 1}"
        monkeypatch.setenv(variable, f"private-test-credential-{index}")
        roster.append({
            "id": f"agent-{index + 1}", "label": f"Researcher {index + 1}",
            "backend": {"mode": mode, "model": f"model-{index + 1}",
                        "chat": {"api_key_env": variable}},
        })
        if mode == "codex" and api_codex and index % 2 == 0:
            roster[-1]["backend"].update(codex_auth="api_key", codex_api_key_env=variable)

    checked_api_identities = []

    def check_api(backend):
        assert backend.config.codex_auth == "api_key"
        checked_api_identities.append(backend.config.codex_identity)
        return {"available": True, "authentication": "API key"}

    monkeypatch.setattr("matharcs.web.pool.NativeWorkBackend.check", check_api)

    class Transport:
        def __init__(self, settings):
            self.settings = settings

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            supervisor = "Task: SOLVE global supervision" in prompt
            routed.append({
                "mode": self.settings.mode, "model": self.settings.model,
                "identity": self.settings.codex_identity,
                "key_env": self.settings.chat.api_key_env,
                "auth": self.settings.codex_auth,
                "codex_key_env": self.settings.codex_api_key_env,
                "multi_agent": self.settings.native_multi_agent,
                "supervisor": supervisor,
                "session": kwargs.get("session_id"),
            })
            if supervisor:
                return scripted.invoke_native(prompt, directory, workspace, timeout, **kwargs)
            with lock:
                concurrency["active"] += 1
                concurrency["peak"] = max(concurrency["peak"], concurrency["active"])
            try:
                # Every seat of a wave must be running at the same time.
                barrier.wait(timeout=120)
                return scripted.invoke_native(prompt, directory, workspace, timeout, **kwargs)
            finally:
                with lock:
                    concurrency["active"] -= 1

    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend",
                        lambda settings, root: Transport(settings))

    def launch(run_id, action, **options):
        engine = Orchestrator(service.store)
        if action == "resume":
            engine.resume(run_id, config=Config.model_validate(options["config"]),
                          message=options.get("message"))
        else:
            engine.drive(run_id)

    monkeypatch.setattr(service.jobs, "launch", launch)
    checked_identities = []

    class Account:
        def __init__(self, command, *, root, profile, excluded_env=()):
            self.profile = profile
            self.excluded_env = excluded_env

        def status(self):
            checked_identities.append(self.profile)
            return {"available": True, "authenticated": True,
                    "account": {"type": "chatgpt", "email": "tester@example.test"}}

        def close(self):
            pass

    with serving(service) as (client, server):
        # This fixture executes whole campaigns inside HTTP instead of the normal
        # detached queue; allow their durable fsyncs on slower local filesystems.
        client.timeout = 300
        server.agents.account_factory = Account
        client.headers["X-MathARCS-Token"] = client.get("/api/agents").json()["csrf_token"]
        # The pool's first agent, a ChatGPT login, is not one of the seats.
        idle = {"id": "idle", "backend": {"mode": "codex", "model": "idle-model"}}
        saved = client.post("/api/agents", json={"agents": [idle, *roster]})
        assert saved.status_code == 200, saved.text
        selection = [item["id"] for item in roster]
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": STATEMENT, "team": {"agents": selection},
            "options": {"max_iterations": 6, "max_groups": 2},
        })
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        original = service.store.load(run_id)
        # One plan, one turn of each of the four seats, one closing review.
        assert original.state == "COMPLETED", original.last_error
        assert "partial results" in original.stop_reason
        assert original.iteration == original.usage.measured_calls == 6
        assert len(original.candidates) == 4 and concurrency["peak"] == 4
        assert original.mode == primary_mode
        assert [seat["id"] for seat in original.config["solve"]["agent_slots"]] == selection
        assert {item["model"] for item in routed if not item["supervisor"]} == {
            "model-1", "model-2", "model-3", "model-4",
        }
        assert all(item["multi_agent"] is False for item in routed)
        # Without a dedicated supervisor, seat 1's agent supervises between its own turns.
        assert routed[0]["supervisor"] and routed[0]["model"] == "model-1"
        for item in original.native.history:
            if item.get("role") in {"research", "supervision"}:
                assert item["events"].endswith(
                    "response.json" if item["mode"] == "chat" else "codex.events.jsonl"
                )

        # A completely different saved pool must not alter an existing task's routes.
        replacement = [{"id": "replacement", "backend": {"mode": "codex", "model": "new-model"}}]
        assert client.post("/api/agents", json={"agents": replacement}).status_code == 200
        resumed = client.post(f"/api/runs/{run_id}/resume", json={
            "message": "Continue with the remaining case", "max_iterations": 12})
        assert resumed.status_code == 202, resumed.text
        finished = service.store.load(run_id)
        assert finished.state == "COMPLETED", finished.last_error
        assert finished.iteration == finished.usage.measured_calls == 12
        assert finished.config["solve"]["agent_slots"] == original.config["solve"]["agent_slots"]
        assert len(finished.native.solve_team.workers) == 4
        assert len(finished.native.solve_team.groups) == 2
        assert len(finished.candidates) == 8 and concurrency["peak"] == 4
        for model in ("model-1", "model-2", "model-3", "model-4"):
            calls = [item for item in routed if not item["supervisor"] and item["model"] == model]
            assert len(calls) == 2 and calls[0]["session"] is None and calls[1]["session"]
            assert calls[0]["identity"] == calls[1]["identity"]
            assert calls[0]["key_env"] == calls[1]["key_env"]
            assert calls[0]["auth"] == calls[1]["auth"]
            assert calls[0]["codex_key_env"] == calls[1]["codex_key_env"]
        supervision = [item for item in routed if item["supervisor"]]
        assert len(supervision) == 4 and {item["model"] for item in supervision} == {"model-1"}
        assert supervision[0]["session"] is None and all(item["session"] for item in supervision[1:])
        expected = {
            item["id"] for item in roster
            if item["backend"]["mode"] == "codex"
            and item["backend"].get("codex_auth", "chatgpt") == "chatgpt"
        }
        # Admission read exactly the logins the task is pinned to, never another one.
        assert set(checked_identities) == expected
        assert set(checked_api_identities) == {
            item["id"] for item in roster
            if item["backend"].get("codex_auth") == "api_key"
        }
        public = client.get(f"/api/runs/{run_id}").text
        shown = client.get(f"/api/runs/{run_id}").json()["team"]
        # Each conversation is shown with the pool agent of its seat; transport sessions stay private.
        assert [(worker["id"], worker["slot_id"], worker["agent"], worker["label"], worker["model"])
                for worker in shown["workers"]] == [
            ("primary" if index == 0 else f"slot-agent-{index + 1}", f"agent-{index + 1}",
             f"agent-{index + 1}", f"Researcher {index + 1}", f"model-{index + 1}") for index in range(4)]
        assert shown["seats"] == 4 and [group["id"] for group in shown["groups"]] == ["next-a", "next-b"]
        assert not any("session_id" in worker or "response_id" in worker for worker in shown["workers"])
        assert "session-primary" not in public and "session-supervisor" not in public
        assert "private-test-credential" not in public
        assert "private-test-credential" not in json.dumps(finished.config)
        assert "private-test-credential" not in (tmp_path / ".matharcs/agents.json").read_text()
