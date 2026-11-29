"""The built-in default agent can be edited in the browser, over config.yaml's backend."""

import json

from test_web import serving
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.models import Workflow
from matharcs.providers.pool import AgentPool, AgentRosterStore, assign, workspace_config
from matharcs.web.service import WebService

CONFIG = ("backend:\n  model: gpt-6-astra\n  codex_command: /opt/scripted/codex\n"
          "  native_turn_timeout_seconds: 900\n")


def agents(client):
    return {agent["id"]: agent for agent in client.get("/api/agents").json()["agents"]}


def test_the_default_agent_is_edited_in_the_browser_over_config_yaml(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    service = WebService(tmp_path)
    with serving(service) as (client, server):
        token = {"X-MathARCS-Token": server.csrf_token}
        default = agents(client)["default"]
        assert default["source"] == "builtin" and not default["customized"] and default["settings"]["model"] == "gpt-6-astra"
        assert default["backend"] is None and "codex_command" not in json.dumps(default)  # no connection details
        edited = client.post("/api/agents/default", headers=token, json={"edits": {
            "label": "Main", "backend": {"model": "gpt-6.2-sol", "reasoning_effort": "high"}}})
        assert edited.status_code == 200, edited.text
        default = agents(client)["default"]
        assert (default["label"], default["model"], default["reasoning_effort"], default["customized"]) == (
            "Main", "gpt-6.2-sol", "high", True)
        # Only the edited settings change; the rest of config.yaml's backend still applies,
        # and the command line starts tasks from the same configuration as the browser.
        for config in (service.config(), workspace_config(tmp_path)):
            assert (config.backend.model, config.backend.reasoning_effort) == ("gpt-6.2-sol", "high")
            assert config.backend.codex_command == "/opt/scripted/codex"
            assert config.backend.native_turn_timeout_seconds == 900
        # A new task that names no agent pins the edited route.
        config = service.config()
        pinned = assign(config, Workflow.SOLVE, AgentPool.load(tmp_path, config))
        assert {slot.backend.model for slot in pinned.solve.agent_slots} == {"gpt-6.2-sol"}
        # Saving the other agents keeps these edits.
        saved = client.post("/api/agents", headers=token, json={"agents": [{"id": "extra", "backend": {"mode": "codex"}}]})
        assert saved.status_code == 200 and agents(client)["default"]["model"] == "gpt-6.2-sol"
        for refused in ({"backend": {"codex_command": "/bin/sh"}}, {"backend": {"chat": {"tools": []}}},
                        {"backend": {"provider": "missing"}}):
            assert client.post("/api/agents/default", headers=token, json={"edits": refused}).status_code == 400
        assert client.post("/api/agents/default", json={"edits": None}).status_code == 403  # no request token
        restored = client.post("/api/agents/default", headers=token, json={"edits": None})
        assert restored.status_code == 200
        default = agents(client)["default"]
        assert (default["model"], default["label"], default["customized"]) == ("gpt-6-astra", None, False)
        assert "extra" in agents(client)
    assert service.config().backend.model == "gpt-6-astra"


def test_command_line_pool_changes_keep_the_default_agents_edits(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    with serving(WebService(tmp_path)) as (client, server):
        client.post("/api/agents/default", headers={"X-MathARCS-Token": server.csrf_token},
                    json={"edits": {"backend": {"model": "gpt-6.2-astra"}}})
    runner = CliRunner()
    for args in (["agents", "add", "spare", "--kind", "responses", "--api-key-env", "SPARE_KEY"], ["agents", "remove", "spare"]):
        result = runner.invoke(app, ["--root", str(tmp_path), *args])
        assert result.exit_code == 0, result.output
        stored = json.loads((tmp_path / ".matharcs" / "agents.json").read_text())
        assert stored["default"]["backend"] == {"model": "gpt-6.2-astra"}
    assert AgentRosterStore(tmp_path).load().default.backend == {"model": "gpt-6.2-astra"}
    listed = runner.invoke(app, ["--root", str(tmp_path), "agents"])
    assert "gpt-6.2-astra" in listed.output


def test_without_a_default_tasks_that_name_no_agent_use_the_first_in_the_pool(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    service = WebService(tmp_path)
    with serving(service) as (client, server):
        token = {"X-MathARCS-Token": server.csrf_token}
        client.post("/api/agents", headers=token, json={"agents": [{"id": "lab", "backend": {"mode": "codex", "model": "gpt-6-sol"}}]})
        removed = client.post("/api/agents/default", headers=token, json={"edits": {"removed": True}})
        assert removed.status_code == 200 and removed.json()["default_removed"] is True
        assert [agent["id"] for agent in removed.json()["agents"]] == ["lab"]
        # A new task in the browser starts with no agent chosen.
        defaults = client.get("/api/bootstrap").json()["defaults"]
        assert defaults["solve"]["agents"] == [] and defaults["find"]["agent"] is None
    config = service.config()
    pool = AgentPool.load(tmp_path, config)
    assert pool.first() == "lab"
    assert [slot.agent for slot in assign(config, Workflow.SOLVE, pool).solve.agent_slots] == ["lab"]
    assert assign(config, Workflow.FIND, pool).find.agent == "lab"
    with serving(service) as (client, server):
        restored = client.post("/api/agents/default", headers={"X-MathARCS-Token": server.csrf_token}, json={"edits": None})
        assert [agent["id"] for agent in restored.json()["agents"]] == ["default", "lab"]
        assert restored.json()["default_removed"] is False


def test_an_empty_pool_names_the_way_out(tmp_path):
    (tmp_path / "config.yaml").write_text(CONFIG)
    result = CliRunner().invoke(app, ["--root", str(tmp_path), "agents", "remove", "default"])
    assert result.exit_code == 0, result.output
    assert AgentRosterStore(tmp_path).load().default.removed
    config = workspace_config(tmp_path)
    try:
        assign(config, Workflow.SOLVE, AgentPool.load(tmp_path, config))
    except ValueError as error:
        assert "pool is empty" in str(error)
    else:
        raise AssertionError("an empty pool must not start a task")
