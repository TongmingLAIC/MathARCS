"""Codex API-key admission and browser configuration without paid model calls."""

import json
import sys

import pytest
import yaml
from agents import AGENT, pooled
from test_agent_pool_web import FakeAccount, agent, save_roster
from test_web import serving

from matharcs.config import Config
from matharcs.models import Problem, Workflow
from matharcs.providers.catalog import ModelCatalog
from matharcs.providers.pool import AgentRoster
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.service import WebService


def write_config(service_root, config):
    (service_root / "config.yaml").write_text(yaml.safe_dump(config.model_dump(mode="json")))


@pytest.fixture
def api_web(tmp_path, monkeypatch):
    executable = tmp_path / "codex-local-probe"
    executable.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
with open(os.environ['API_PROBE_LOG'], 'a') as file:
    file.write(json.dumps({'args': sys.argv[1:], 'has_key': any(
        name in os.environ for name in ('SELECTED_CODEX_KEY', 'CODEX_API_KEY', 'OPENAI_API_KEY')
    )}) + '\n')
if sys.argv[1:] == ['--version']:
    print('codex-cli local-test')
elif '--help' in sys.argv:
    print('--json --output-last-message --sandbox --listen')
else:
    raise SystemExit('No login, account RPC or model calls are allowed in this test')
''')
    executable.chmod(0o755)
    monkeypatch.setenv("API_PROBE_LOG", str(tmp_path / "probe.jsonl"))
    monkeypatch.setenv("SELECTED_CODEX_KEY", "synthetic-selected-api-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-default-api-secret")
    config = Config()
    config.backend.codex_command = str(executable)
    config.backend.model = "test-api-model"
    # The pool: config.yaml's `agent`, a ChatGPT-login Codex agent on this command.
    write_config(tmp_path, pooled(config))
    service = WebService(tmp_path)
    launches = []
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launches.append((args, kwargs)))
    return service, launches


def api_agent(service, identifier="api-native"):
    return agent(
        identifier, codex_auth="api_key", codex_api_key_env="SELECTED_CODEX_KEY",
        codex_command=service.config().backend.codex_command,
    )


def use_api_key_by_default(service):
    """The pool's own agent, the one a task takes when it names none, bills the selected API key."""
    config = service.config()
    config.backend.codex_auth = "api_key"
    config.backend.codex_api_key_env = "SELECTED_CODEX_KEY"
    write_config(service.store.root, pooled(config))


def no_account_rpc(*args, **kwargs):
    raise AssertionError("API authentication must not open a ChatGPT account RPC")


def test_main_codex_api_agent_and_readiness_skip_subscription(api_web):
    service, launches = api_web
    use_api_key_by_default(service)
    with serving(service) as (client, server):
        server.agents.account_factory = no_account_rpc
        listed, = client.get("/api/bootstrap").json()["pool"]
        assert (listed["id"], listed["kind"], listed["codex_auth"], listed["account"]) == (
            AGENT, "codex-api", "api_key", None)
        assert (listed["api_key_env"], listed["api_key_configured"]) == ("SELECTED_CODEX_KEY", True)
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Synthetic API-auth task",
        }, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
        seat, = response.json()["settings"]["team"]["seats"]
        assert (seat["agent"], seat["mode"], seat["codex_auth"]) == (AGENT, "codex", "api_key")
        assert "synthetic-selected-api-secret" not in response.text
        run = service.store.load(response.json()["id"])
        assert run.config["backend"]["codex_api_key_env"] == "SELECTED_CODEX_KEY"
        assert run.config["backend"]["codex_auth"] == "api_key"
        assert run.mode == "codex"
        assert "synthetic-selected-api-secret" not in json.dumps(run.config)
        assert not server.agents.accounts
    assert len(launches) == 1
    probes = [json.loads(line) for line in (service.store.root / "probe.jsonl").read_text().splitlines()]
    assert probes and all(not probe["has_key"] for probe in probes)
    # Only the CLI's help is read; no login and no account RPC process is started.
    assert all("login" not in probe["args"] for probe in probes)
    assert all("app-server" not in probe["args"] or "--help" in probe["args"] for probe in probes)


@pytest.mark.parametrize("pool", [False, True])
@pytest.mark.parametrize("issue", ["missing_key", "billing_refused", "legacy_zero_cost"])
def test_api_admission_fails_before_saving_inputs_without_fallback(api_web, monkeypatch, pool, issue):
    service, launches = api_web
    if not pool:
        use_api_key_by_default(service)
    if issue == "missing_key":
        monkeypatch.delenv("SELECTED_CODEX_KEY")
    else:
        document = service.config().model_dump(mode="json")
        if issue == "billing_refused":
            document["budget"]["allow_api_billing"] = False
        else:
            # A 0.1 configuration that forbade any external cost keeps forbidding API billing.
            del document["budget"]["allow_api_billing"]
            document["budget"]["max_external_cost_usd"] = 0
        (service.store.root / "config.yaml").write_text(yaml.safe_dump(document))
        assert service.config().budget.allow_api_billing is False
    request = {"workflow": "solve", "statement": "Do not save this input"}
    if pool:
        save_roster(service.store.root, [api_agent(service)])
        request["team"] = {"agents": [AGENT, "api-native"]}
    with serving(service) as (client, server):
        # Refusing the API route never falls back to a subscription login instead.
        server.agents.account_factory = no_account_rpc if not pool or issue != "missing_key" else FakeAccount
        response = client.post("/api/runs", json=request,
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400, response.text
        if issue == "missing_key":
            assert "SELECTED_CODEX_KEY" in response.json()["error"]
            assert response.json()["error"].startswith("Agent api-native: " if pool else f"Agent {AGENT}: ")
        else:
            assert "allow_api_billing" in response.json()["error"]
            assert client.get("/api/bootstrap").json()["defaults"]["allow_api_billing"] is False
        # A task that named no team took the pool's first agent, and the refusal says so.
        assert response.json()["error"].endswith(
            f"No agent was named, so this task took {AGENT}, the first agent in the pool.") is (not pool)
        assert "synthetic-default-api-secret" not in response.text
        assert "synthetic-selected-api-secret" not in response.text
    assert not launches and not service.store.list_runs() and not service.store.list_problems()


def test_subscription_agents_are_unaffected_by_refused_api_billing(api_web):
    service, launches = api_web
    config = service.config()
    config.budget.allow_api_billing = False
    write_config(service.store.root, config)
    save_roster(service.store.root, [api_agent(service), agent("subscription")])
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        headers = {"X-MathARCS-Token": server.csrf_token}
        allowed = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Subscription only",
            "team": {"agents": [AGENT, "subscription"]}}, headers=headers)
        assert allowed.status_code == 202, allowed.text
        # A dedicated supervisor that bills an API key is refused like a seat would be.
        refused = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Subscription seats, API supervisor",
            "team": {"agents": [AGENT], "supervisor": "api-native"}}, headers=headers)
        assert refused.status_code == 400 and "allow_api_billing" in refused.json()["error"]
        for workflow in ("find", "organize"):
            body = {"workflow": workflow, "agent": "api-native"}
            if workflow == "organize":
                body["from_run"] = allowed.json()["id"]
            refused = client.post("/api/runs", json=body, headers=headers)
            assert refused.status_code == 400 and "allow_api_billing" in refused.json()["error"]
    assert len(launches) == len(service.store.list_runs()) == 1


def test_codex_api_pool_key_readiness_and_mixed_subscription_preflight(api_web):
    service, launches = api_web
    save_roster(service.store.root, [api_agent(service), agent("subscription")])
    with serving(service) as (client, server):
        server.agents.account_factory = FakeAccount
        data = client.get("/api/agents").json()
        listed = {item["id"]: item for item in data["agents"]}
        assert (listed["api-native"]["kind"], listed["api-native"]["api_key_env"],
                listed["api-native"]["api_key_configured"]) == ("codex-api", "SELECTED_CODEX_KEY", True)
        # A Codex agent billed to a key has no login namespace; a subscription agent names no key.
        assert listed["api-native"]["account"] is None and listed["subscription"]["account"] == "subscription"
        assert listed["subscription"]["api_key_env"] is None
        assert listed["subscription"]["api_key_configured"] is None
        assert "synthetic-selected-api-secret" not in json.dumps(data)
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "Mixed authentication pool",
            "team": {"agents": ["api-native", "subscription"]},
        }, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
        assert {account.profile for account in server.agents.accounts.values()} == {"subscription"}
        assert [item["codex_auth"] for item in response.json()["settings"]["team"]["seats"]] == ["api_key", "chatgpt"]
        assert "synthetic-selected-api-secret" not in response.text
    assert len(launches) == 1
    probes = [json.loads(line) for line in (service.store.root / "probe.jsonl").read_text().splitlines()]
    assert probes and all(not probe["has_key"] for probe in probes)
    # Only the CLI's help is read; no login and no account RPC process is started.
    assert all("login" not in probe["args"] for probe in probes)
    assert all("app-server" not in probe["args"] or "--help" in probe["args"] for probe in probes)


@pytest.mark.parametrize("action", [None, "login", "switch", "logout", "cancel"])
def test_codex_api_agent_never_uses_device_account_operations(api_web, action):
    service, _ = api_web
    save_roster(service.store.root, [api_agent(service)])
    with serving(service) as (client, server):
        server.agents.account_factory = no_account_rpc
        path = "/api/agents/api-native/account"
        if action:
            body = {"confirm_account_change": True} if action in {"switch", "logout"} else {}
            response = client.post(path + "/" + action, json=body,
                                   headers={"X-MathARCS-Token": server.csrf_token})
        else:
            response = client.get(path)
        assert response.status_code == 400
        assert "environment" in response.json()["error"]
        assert not server.agents.accounts


def test_resume_preserves_saved_codex_api_key_choice(api_web):
    service, launches = api_web
    store = save_roster(service.store.root, [api_agent(service)])
    run = Orchestrator(service.store).create(service.config(), problem=Problem(
        id="api-resume", title="Resume", statement="Keep the API route",
    ), workflow=Workflow.SOLVE, agents=["api-native"])
    # Current defaults still use ChatGPT, and the pool entry is gone; neither changes the saved task.
    assert service.config().backend.codex_auth == "chatgpt"
    store.save(AgentRoster())
    with serving(service) as (client, server):
        server.agents.account_factory = no_account_rpc
        response = client.post(f"/api/runs/{run.id}/resume", json={"budget_minutes": 2},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
    assert launches[0][1]["config"]["backend"]["codex_auth"] == "api_key"
    assert launches[0][1]["config"]["backend"]["codex_api_key_env"] == "SELECTED_CODEX_KEY"
    seat, = launches[0][1]["config"]["solve"]["agent_slots"]
    assert (seat["agent"], seat["backend"]["codex_auth"]) == ("api-native", "api_key")
    probes = [json.loads(line) for line in (service.store.root / "probe.jsonl").read_text().splitlines()]
    assert probes and all(not probe["has_key"] for probe in probes)


def test_api_catalog_never_queries_or_reuses_chatgpt_capabilities():
    config = Config()
    config.backend.model = "test-model"
    catalog = ModelCatalog(lambda: config, lambda: [{
        "model": "test-model", "supportedReasoningEfforts": ["low"],
    }])
    assert catalog.get()["source"] == "live"
    selected = config.model_copy(deep=True)
    selected.backend.codex_auth = "api_key"
    selected.backend.reasoning_effort = "high"
    # A subscription cache must not reject an independently selected API model/effort.
    catalog.validate_selection(selected)
    catalog.register("codex", no_account_rpc)
    api = catalog.get("codex", codex_auth="api_key", codex_api_key_env="SELECTED_CODEX_KEY")
    assert api["source"] == "configured"
    assert api["error_code"] == "CATALOG_UNSUPPORTED"
    assert api["models"][0]["reasoning_efforts"] is None


def test_api_catalog_http_query_does_not_probe_subscription(api_web, monkeypatch):
    service, _ = api_web
    monkeypatch.setattr("matharcs.web.server.codex_models", no_account_rpc)
    with serving(service) as (client, _):
        response = client.get("/api/models?provider=codex&codex_auth=api_key&codex_api_key_env=SELECTED_CODEX_KEY")
        assert response.status_code == 200, response.text
        assert response.json()["source"] == "configured"
        assert response.json()["error_code"] == "CATALOG_UNSUPPORTED"
        assert "synthetic-selected-api-secret" not in response.text
        assert client.get("/api/models?provider=chat&codex_auth=api_key").status_code == 400
        assert client.get("/api/models?provider=codex&codex_auth=invalid").status_code == 400


@pytest.mark.parametrize("backend", [
    {"mode": "codex", "codex_auth": "api_key", "codex_api_key_env": "sk-not-a-variable"},
    {"mode": "codex", "codex_auth": "api_key", "codex_api_key": "synthetic-inline-secret"},
    {"mode": "codex", "codex_auth": "token"},
    # A key-billed Codex agent has no login namespace to borrow from the workspace or a sibling.
    {"mode": "chat", "codex_identity": "subscription"},
])
def test_invalid_api_connections_are_rejected(api_web, backend):
    service, _ = api_web
    with pytest.raises(ValueError):
        AgentRoster.model_validate({"agents": [{"id": "api-native", "backend": backend}]})
    with serving(service) as (client, server):
        response = client.post("/api/agents", json={"agents": [{"id": "api-native", "backend": backend}]},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400
        assert "synthetic-inline-secret" not in response.text and "sk-not-a-variable" not in response.text
    assert not (service.store.root / ".matharcs/agents.json").exists()
