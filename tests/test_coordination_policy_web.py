"""Browser selection of optional coordination tuning; fake accounts, no model calls."""

import pytest
from agents import AGENT
from test_web import SIGNED_IN, serving, solved_run
from test_web import web as web

from matharcs.models import Problem, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.requests import ResumeRequest


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("workflow", ["solve", "formalize"])
def test_start_saves_task_toggle_without_editing_global_configuration(web, monkeypatch, flag, workflow):
    original = (web.store.root / "config.yaml").read_bytes()
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: launches.append((a, kw)))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json={"workflow": workflow, "statement": "For all n, n+0=n",
            "team": {"agents": [AGENT, AGENT]},
            "options": {"adaptive_coordination": flag}},
            headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
        data = response.json()
        assert data["settings"]["adaptive_coordination"] is flag
        assert data["settings"]["team"]["adaptive_coordination"] is flag
        saved = web.store.load(data["id"])
        assert saved.config[workflow]["adaptive_coordination"] is flag
        # The toggle belongs to this task's team only.
        other = "formalize" if workflow == "solve" else "solve"
        assert saved.config[other]["adaptive_coordination"] is False
        assert saved.config[workflow]["parallel_agents"] == 2
        policy = client.get(f"/api/runs/{data['id']}").json()["team"]["coordination_policy"]
        assert policy["enabled"] is flag
    assert len(launches) == 1 and (web.store.root / "config.yaml").read_bytes() == original
    assert web.config().solve.adaptive_coordination is False


@pytest.mark.parametrize("saved_flag", [False, True])
@pytest.mark.parametrize("requested_flag", [None, False, True])
def test_resume_preserves_omitted_toggle_and_applies_explicit_user_choice(web, monkeypatch, saved_flag, requested_flag):
    config = web.config()
    config.solve.parallel_agents = 2
    config.solve.adaptive_coordination = saved_flag
    run = Orchestrator(web.store).create(config, Problem(id="identity", title="Identity", statement="n+0=n"), workflow=Workflow.SOLVE)
    before = web.store.load(run.id)
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: launches.append((a, kw)))
    request = ResumeRequest(message="Continue", adaptive_coordination=requested_flag)
    web.resume(run.id, request)
    expected = saved_flag if requested_flag is None else requested_flag
    queued = launches[0][1]["config"]
    assert queued["solve"]["adaptive_coordination"] is expected
    assert queued["solve"]["agent_slots"] == before.config["solve"]["agent_slots"]
    assert queued["backend"] == before.config["backend"]
    assert web.store.load(run.id).config == before.config


def test_toggle_does_not_apply_to_single_assistants(web, monkeypatch):
    source = solved_run(web)
    known = len(web.store.list_runs())
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: pytest.fail("Invalid request launched"))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        headers = {"X-MathARCS-Token": server.csrf_token}
        for body in [
            {"workflow": "find", "query": "A problem", "options": {"adaptive_coordination": True}},
            {"workflow": "find", "query": "A problem", "options": {"adaptive_coordination": False}},
            {"workflow": "organize", "from_run": source.id, "options": {"adaptive_coordination": True}},
            # A flag, not something to coerce from text or numbers.
            {"workflow": "solve", "statement": "n+0=n", "options": {"adaptive_coordination": "true"}},
            {"workflow": "solve", "statement": "n+0=n", "options": {"solve_adaptive_coordination": True}},
        ]:
            response = client.post("/api/runs", json=body, headers=headers)
            assert response.status_code == 400, body
    assert len(web.store.list_runs()) == known
    found = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND)
    with pytest.raises(ValueError, match="team workflows"):
        web.resume(found.id, ResumeRequest(message="Continue", adaptive_coordination=True))


def test_single_seat_team_can_opt_in_because_every_solve_is_supervised(web, monkeypatch):
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: launches.append((a, kw)))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "n+0=n", "options": {"adaptive_coordination": True},
        }, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
        saved = web.store.load(response.json()["id"])
        assert saved.config["solve"]["adaptive_coordination"] is True
        assert saved.config["solve"]["parallel_agents"] == 1
    assert len(launches) == 1
