"""Browser request contracts for full-budget Solve; never call a model or real account."""

import pytest
from agents import pooled
from test_web import SIGNED_IN, serving
from test_web import web as web

from matharcs.models import Problem, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.service import ResumeRequest


@pytest.mark.parametrize("enabled", [False, True])
def test_http_start_persists_full_solve_budget_for_only_this_task(web, monkeypatch, enabled):
    config_before = (web.store.root / "config.yaml").read_bytes()
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: launches.append((a, kw)))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        assert client.get("/api/bootstrap").json()["defaults"]["full_budget"] is False
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": "For every natural n, n + 0 = n.",
            "options": {"full_budget": enabled, "budget_minutes": 360},
        }, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202, response.text
        created = response.json()
        assert created["settings"]["full_budget"] is enabled
        assert created["settings"]["budget_minutes"] == 360
        saved = web.store.load(created["id"])
        assert saved.config["budget"]["solve_until_budget_exhausted"] is enabled
        assert saved.config["budget"]["max_wall_time_minutes"] == 360
        detail = client.get(f"/api/runs/{saved.id}").json()
        assert detail["settings"]["full_budget"] is enabled
        assert client.get("/api/bootstrap").json()["defaults"]["full_budget"] is False

    assert launches == [((saved.id, "drive"), {})]
    assert (web.store.root / "config.yaml").read_bytes() == config_before


@pytest.mark.parametrize("saved_flag", [False, True])
@pytest.mark.parametrize("requested_flag", [None, False, True])
def test_resume_preserves_omitted_full_budget_policy_and_accepts_explicit_toggle(
    web, monkeypatch, saved_flag, requested_flag,
):
    config = web.config()
    config.budget.solve_until_budget_exhausted = saved_flag
    config.backend.model = "saved-research-model"
    # Seated after the edit: the pinned route differs from the workspace's own agent, so the
    # resume check below shows the saved route is kept rather than read again from the pool.
    run = Orchestrator(web.store).create(pooled(config), problem=Problem(
        id="test-addition", title="Addition identity", statement="For every natural n, n + 0 = n.",
    ), workflow=Workflow.SOLVE)
    assert run.config["backend"]["model"] == "saved-research-model"
    run.elapsed_seconds = 1200
    team = run.native.solve_team
    team.supervisor_session_id = "test-saved-supervisor-session"
    web.store.save(run, "test_saved_partial_research")
    saved = web.store.load(run.id)
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: launches.append((a, kw)))
    request = {"message": "Continue from the saved research.", "budget_minutes": 360}
    if requested_flag is not None:
        request["full_budget"] = requested_flag

    response = web.resume(run.id, ResumeRequest.model_validate(request))

    assert response["id"] == run.id and len(launches) == 1
    args, payload = launches[0]
    assert args == (run.id, "resume")
    expected = saved_flag if requested_flag is None else requested_flag
    assert payload["config"]["budget"]["solve_until_budget_exhausted"] is expected
    assert payload["config"]["budget"]["max_wall_time_minutes"] == 360
    assert payload["config"]["backend"] == saved.config["backend"]
    assert payload["config"]["solve"] == saved.config["solve"]
    assert payload["message"] == request["message"]
    # Applying a queued change belongs to the worker. HTTP must not alter the
    # old checkpoint, erase active time or fork a fresh research session.
    unchanged = web.store.load(run.id)
    assert unchanged.config == saved.config
    assert unchanged.elapsed_seconds == 1200
    assert unchanged.native.solve_team.supervisor_session_id == "test-saved-supervisor-session"
    assert len(web.store.list_runs()) == 1


@pytest.mark.parametrize("workflow,reason", [
    ("formalize", "only to Solve"), ("find", "team workflows"), ("organize", "team workflows"),
])
def test_full_budget_research_applies_only_to_solve(web, monkeypatch, workflow, reason):
    # Researching past an accepted proof is meaningful for Solve alone: a Formalize task
    # ends with its checked statement, and the assistants have no team budget policy.
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: pytest.fail("Invalid request launched"))
    problem = Problem(id="test-addition", title="Addition identity", statement="For every natural n, n + 0 = n.")
    engine = Orchestrator(web.store)
    source = engine.create(web.config(), problem, workflow=Workflow.SOLVE)
    body = {"workflow": workflow, "options": {"full_budget": True}}
    if workflow == "formalize":
        body["statement"] = problem.statement
    elif workflow == "organize":
        body["from_run"] = source.id
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json=body, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400 and reason in response.json()["error"]
    assert len(web.store.list_runs()) == 1 and web.store.list_problems() == []
    saved = (engine.create(web.config(), problem, workflow=Workflow.FORMALIZE) if workflow == "formalize"
             else engine.create(web.config(), workflow=Workflow.FIND))
    with pytest.raises(ValueError, match=reason):
        web.resume(saved.id, ResumeRequest(message="Continue", full_budget=True))
    assert web.detail(saved.id)["settings"]["full_budget"] is None
