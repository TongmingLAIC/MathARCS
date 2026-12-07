"""Model selection reaches immutable task settings without running an agent."""

import json

import pytest
import yaml
from agents import AGENT, pooled
from test_web import SIGNED_IN, serving

from matharcs.config import BackendConfig, Config
from matharcs.providers.chat import ChatBackend
from matharcs.web.account import AccountError
from matharcs.web.model_directory import codex_models
from matharcs.web.service import WebService

CATALOG = {"data": [{
    "id": "catalog-id", "model": "gpt-6-astra", "displayName": "GPT-6 Astra",
    "supportedReasoningEfforts": [{"reasoningEffort": "high"}, {"reasoningEffort": "max"}],
    "defaultReasoningEffort": "high", "isDefault": True,
    "account_id": "secret-account-detail", "access_token": "secret-provider-token",
}]}


class FakeRPC:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []
        self.closed = False

    def call(self, method, params, timeout):
        self.calls.append((method, params, timeout))
        page = next(self.pages)
        if isinstance(page, Exception):
            raise page
        return page

    def close(self):
        self.closed = True


def test_codex_catalog_reads_pages_without_account_or_inference_calls(tmp_path):
    rpc = FakeRPC([{"data": [{"model": "first"}], "nextCursor": "next-page"},
                   {"data": [{"model": "second"}], "nextCursor": None}])
    factory_args = []

    def factory(command, *, root, catalog):
        factory_args.append((command, root, catalog))
        return rpc

    result = codex_models("configured-codex", tmp_path, rpc_factory=factory)
    assert result == {"data": [{"model": "first"}, {"model": "second"}]}
    # Read in the login-free catalog home: no agent's login, and no login namespace at all.
    assert factory_args == [("configured-codex", tmp_path, True)]
    assert [call[0] for call in rpc.calls] == ["model/list", "model/list"]
    assert rpc.calls[1][1]["cursor"] == "next-page"
    assert all(0 < call[2] <= 15 for call in rpc.calls)
    assert rpc.closed


@pytest.mark.parametrize("pages", [
    [{"data": "invalid"}],
    [{"data": [], "nextCursor": "loop"}, {"data": [], "nextCursor": "loop"}],
    [{"data": [], "nextCursor": ""}],
    [AccountError("private provider error")],
])
def test_codex_catalog_failures_close_only_the_catalog_rpc(tmp_path, pages):
    rpc = FakeRPC(pages)
    with pytest.raises(AccountError):
        codex_models("codex", tmp_path, rpc_factory=lambda *args, **kwargs: rpc)
    assert rpc.closed
    assert all(call[0] == "model/list" for call in rpc.calls)


PAYLOADS = [
    {"workflow": "find", "query": "small problems"},
    {"workflow": "solve", "statement": "A synthetic mathematical question"},
    {"workflow": "formalize", "statement": "A synthetic mathematical question", "proof": "A synthetic proof"},
]


def configured(tmp_path, *, agents=(), **settings):
    """config.yaml whose pool is `agent` on the configured route, followed by ``agents``."""
    config = Config()
    config.backend.model = "configured-model"
    config.backend.reasoning_effort = "high"
    # Starting a Formalize task must not depend on this machine providing Lean.
    config.formalize.lean.required = False
    document = {**pooled(config).model_dump(mode="json"), **settings}
    document["agents"] = [*document["agents"], *agents]
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(Config.model_validate(document).model_dump(mode="json")))
    return path


@pytest.mark.parametrize("payload", PAYLOADS)
def test_models_route_and_selection_are_private_and_reach_run(tmp_path, monkeypatch, payload):
    config_path = configured(tmp_path)
    before = config_path.read_bytes()
    service = WebService(tmp_path)
    launched = []
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launched.append((args, kwargs)))
    monkeypatch.setattr("matharcs.web.server.codex_models", lambda *args: CATALOG)
    with serving(service, account_status=SIGNED_IN) as (client, _):
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        response = client.get("/api/models?provider=codex&refresh=1")
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["provider"] == "codex"
        assert data["models"][0]["id"] == "gpt-6-astra"
        assert data["models"][0]["reasoning_efforts"] == ["high", "max"]
        assert "secret-account-detail" not in response.text
        assert "secret-provider-token" not in response.text
        # The one-run selection is part of the request itself; connections never are.
        for invalid in ({"model": ""}, {"model": "m" * 201}, {"reasoning_effort": ""},
                        {"options": {"provider": "codex", "model": "gpt-6-astra", "reasoning_effort": "max"}},
                        {"options": {"model": "gpt-6-astra"}}, {"provider": "codex"}):
            refused = client.post("/api/runs", json={**payload, **invalid})
            assert refused.status_code == 400, refused.text
        assert not launched and not service.store.list_runs() and not service.store.list_problems()
        response = client.post("/api/runs", json={
            **payload, "model": "gpt-6-astra", "reasoning_effort": "max"})
        assert response.status_code == 202, response.text
        run = service.store.load(response.json()["id"])
        assert run.config["backend"]["model"] == "gpt-6-astra"
        assert run.config["backend"]["reasoning_effort"] == "max"
        assert run.mode == "codex"
        settings = response.json()["settings"]["team"]
        selected = settings["seats"] if run.workflow.team else [settings]
        assert [(item["model"], item["reasoning_effort"]) for item in selected] == [("gpt-6-astra", "max")]
        if run.workflow.team:
            seats = run.config[run.workflow.value]["agent_slots"]
            assert [(seat["backend"]["model"], seat["backend"]["reasoning_effort"]) for seat in seats] == [
                ("gpt-6-astra", "max")]
        assert len(launched) == 1
    assert config_path.read_bytes() == before


@pytest.mark.parametrize("payload", PAYLOADS)
def test_a_fresh_catalog_refuses_an_effort_its_model_does_not_offer(tmp_path, monkeypatch, payload):
    configured(tmp_path)
    service = WebService(tmp_path)
    launched = []
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    monkeypatch.setattr("matharcs.web.server.codex_models", lambda *args: CATALOG)
    body = {**payload, "model": "gpt-6-astra", "reasoning_effort": "low"}
    with serving(service, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        assert client.get("/api/models?provider=codex&refresh=1").status_code == 200
        refused = client.post("/api/runs", json=body)
        assert refused.status_code == 400, refused.text
        assert "does not support this reasoning effort" in refused.json()["error"]
        assert not launched and not service.store.list_runs() and not service.store.list_problems()
        # Without catalog knowledge nothing is fetched to decide: the provider has the last word.
        server.catalog.clear()
        assert client.post("/api/runs", json=body).status_code == 202
    assert len(launched) == 1


@pytest.mark.parametrize("payload", PAYLOADS)
def test_model_selection_applies_to_every_selected_agent_and_resets_a_stale_effort(tmp_path, monkeypatch, payload):
    monkeypatch.setenv("OTHER_AGENT_KEY", "test-only-key")
    configured(tmp_path, agents=[
        {"id": "second", "backend": {"mode": "codex", "model": "second-model", "reasoning_effort": "low"}},
        {"id": "reviewer", "backend": {"mode": "chat", "model": "review-model", "reasoning_effort": "medium",
                                       "chat": {"api_key_env": "OTHER_AGENT_KEY", "reasoning_mode": "pro"}}},
    ])
    service = WebService(tmp_path)
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: None)
    team = payload["workflow"] in {"solve", "formalize"}
    choice = {"team": {"agents": [AGENT, "second"], "supervisor": "reviewer"}} if team else {"agent": "second"}
    with serving(service, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        # A new model drops the effort saved for the old one instead of sending an unsupported pair.
        response = client.post("/api/runs", json={**payload, **choice, "model": "one-run-model"})
        assert response.status_code == 202, response.text
        run = service.store.load(response.json()["id"])
        routes = [run.config["backend"]]
        if team:
            settings = run.config[payload["workflow"]]
            routes = [seat["backend"] for seat in settings["agent_slots"]] + [settings["supervisor_backend"]]
            assert len(routes) == 3 and routes[0] == run.config["backend"]
            assert routes[2]["chat"]["reasoning_mode"] is None
        assert [(route["model"], route["reasoning_effort"]) for route in routes] == [("one-run-model", None)] * len(routes)
        # An effort alone keeps each agent's own model.
        response = client.post("/api/runs", json={**payload, **choice, "reasoning_effort": "xhigh"})
        assert response.status_code == 202, response.text
        run = service.store.load(response.json()["id"])
        routes = [run.config["backend"]]
        expected = [("second-model", "xhigh")]
        if team:
            settings = run.config[payload["workflow"]]
            routes = [seat["backend"] for seat in settings["agent_slots"]] + [settings["supervisor_backend"]]
            expected = [("configured-model", "xhigh"), ("second-model", "xhigh"), ("review-model", "xhigh")]
            assert routes[2]["chat"]["reasoning_mode"] == "pro"
        assert [(route["model"], route["reasoning_effort"]) for route in routes] == expected
    # The pool entries themselves are untouched by one-run selections.
    saved = {agent.id: agent.backend for agent in service.config().agents}
    assert (saved["second"].model, saved["second"].reasoning_effort) == ("second-model", "low")
    assert (saved[AGENT].model, saved[AGENT].reasoning_effort) == ("configured-model", "high")
    assert service.config().backend.model == "configured-model"


LAB = {"label": "Lab", "reasoning_modes": ["standard"],
       "chat": {"base_url": "https://lab.example.invalid/v1", "api_key_env": "LAB_API_KEY", "tools": []},
       "models": [{"id": "lab-model", "reasoning_efforts": ["low"]}]}


def lab_agent(effort):
    return {"id": "lab", "backend": {"provider": "lab", "model": "lab-model", "reasoning_effort": effort}}


def test_pool_agent_must_respect_its_providers_declared_efforts(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_API_KEY", "test-only-key")
    configured(tmp_path, model_providers={"lab": LAB}, agents=[lab_agent("high")])
    service = WebService(tmp_path)
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: pytest.fail("Must not launch"))
    with serving(service, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json={"workflow": "find", "agent": "lab"},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400
        assert "does not support this reasoning effort" in response.json()["error"]
    assert not service.store.list_runs()


@pytest.mark.parametrize("workflow", ["find", "solve"])
def test_one_run_effort_must_respect_the_providers_declared_efforts(tmp_path, monkeypatch, workflow):
    monkeypatch.setenv("LAB_API_KEY", "test-only-key")
    configured(tmp_path, model_providers={"lab": LAB}, agents=[lab_agent("low")])
    service = WebService(tmp_path)
    launched = []
    monkeypatch.setattr(service.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    body = {"workflow": "find", "agent": "lab"}
    if workflow == "solve":
        # Both as a seat and as the dedicated supervisor.
        body = {"workflow": "solve", "statement": "Do not persist",
                "team": {"agents": [AGENT], "supervisor": "lab"}}
    with serving(service, account_status=SIGNED_IN) as (client, server):
        headers = {"X-MathARCS-Token": server.csrf_token}
        # A one-run override is held to the same declared capabilities as the pool entry.
        response = client.post("/api/runs", json={**body, "reasoning_effort": "high"}, headers=headers)
        assert response.status_code == 400, response.text
        assert "does not support this reasoning effort" in response.json()["error"]
        assert not launched and not service.store.list_runs() and not service.store.list_problems()
        accepted = client.post("/api/runs", json={**body, "reasoning_effort": "low"}, headers=headers)
        assert accepted.status_code == 202, accepted.text
    assert len(launched) == len(service.store.list_runs()) == 1


@pytest.mark.parametrize("action", ["login", "cancel", "switch", "logout"])
def test_account_actions_leave_the_login_free_model_catalog_alone(tmp_path, monkeypatch, action):
    # The pool's agent has its own login; `main` adopts the workspace's original one.
    configured(tmp_path, agents=[{"id": "main", "backend": {"mode": "codex", "codex_identity": "default"}}])
    service = WebService(tmp_path)
    calls = []
    monkeypatch.setattr("matharcs.web.server.codex_models", lambda *args: calls.append(1) or CATALOG)
    with serving(service, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        assert client.get("/api/models").status_code == 200
        assert client.get("/api/models").status_code == 200
        assert len(calls) == 1
        body = {"confirm_account_change": True} if action in {"switch", "logout"} else {}
        # The catalog is read in a home of its own, with no login: no account action changes it.
        for identifier in (AGENT, "main"):
            assert client.post(f"/api/agents/{identifier}/account/{action}", json=body).status_code == 200
        assert sorted((account.profile or "", account.calls) for account in server.agents.accounts.values()) == [
            ("", [action]), (AGENT, [action])]
        assert client.get("/api/models").status_code == 200
        assert len(calls) == 1


def test_saving_the_agent_pool_invalidates_model_catalog(tmp_path, monkeypatch):
    service = WebService(tmp_path)
    calls = []
    monkeypatch.setattr("matharcs.web.server.codex_models", lambda *args: calls.append(args) or CATALOG)
    with serving(service, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        assert client.get("/api/models").status_code == 200
        assert client.get("/api/models").status_code == 200
        assert len(calls) == 1
        saved = client.post("/api/agents", json={"agents": [{
            "id": "api", "backend": {"mode": "chat", "model": "api-model",
                                     "chat": {"api_key_env": "POOL_AGENT_KEY"}}}]})
        assert saved.status_code == 200, saved.text
        assert client.get("/api/models").status_code == 200
        assert len(calls) == 2
        # Catalog subprocesses never receive a key another pool agent names.
        assert "POOL_AGENT_KEY" not in calls[0][2] and "POOL_AGENT_KEY" in calls[1][2]


def test_catalog_local_origin_and_query_validation(tmp_path, monkeypatch):
    service = WebService(tmp_path)
    monkeypatch.setattr("matharcs.web.server.codex_models", lambda *args: CATALOG)
    with serving(service) as (client, _):
        assert client.get("/api/models", headers={"Origin": "https://external.example"}).status_code == 403
        for query in ("provider=codex&provider=chat", "refresh=oops", "provider=", "endpoint=https://external.example"):
            assert client.get("/api/models?" + query).status_code == 400


def test_custom_provider_does_not_inherit_openai_model(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "openai-only-model")
    monkeypatch.setenv("OTHER_API_KEY", "test-only-key")
    config = BackendConfig.model_validate({"mode": "chat", "provider": "other",
        "chat": {"api_key_env": "OTHER_API_KEY", "base_url": "https://api.example.invalid/v1", "tools": []}})
    with pytest.raises(ValueError, match="model"):
        ChatBackend(config).check()
    config.model = "other-model"
    assert ChatBackend(config).check()["model"] == "other-model"
    assert ChatBackend(config).capabilities()["billing"] == "Provider API"
    assert "test-only-key" not in json.dumps(ChatBackend(config).check())
