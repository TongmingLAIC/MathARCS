"""A dead local worker must not spend its remaining budget while the host is off."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
from agents import pooled
from test_solve_continuation import PARTIAL, ScriptedBackend, candidate, problem, research

from matharcs.config import Config
from matharcs.models import CandidateInput, Level, State, Workflow
from matharcs.runtime import budget
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import atomic_write, json_text
from matharcs.web.service import WebService


class HostDown(BaseException):
    """The machine went away mid-turn: no handler runs and nothing is settled."""


@pytest.fixture
def crashed(store, monkeypatch):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    current = start + timedelta(hours=20)
    monkeypatch.setattr(budget, "now", lambda: current.isoformat())
    monkeypatch.setattr("matharcs.runtime.native.now", lambda: current.isoformat())
    config = pooled(Config())
    config.budget.max_wall_time_minutes = 10
    config.budget.max_iterations = 5
    config.budget.solve_until_budget_exhausted = True

    def die(_):
        raise HostDown

    # The supervisor planned, and the worker's conversation had started, when the host died.
    engine = Orchestrator(store, ScriptedBackend(candidate(), on_call=die))
    run = engine.create(config, problem(), workflow=Workflow.SOLVE)
    with pytest.raises(HostDown):
        engine.drive(run.id)
    run = store.load(run.id)
    assert run.state == State.SOLVING and run.active_since and run.iteration == 1
    assert [attempt["worker_id"] for attempt in run.native.solve_team.active_attempts] == ["primary"]
    run.active_since = start.isoformat()
    run.elapsed_seconds = 60
    engine._candidate(run, CandidateInput.model_validate(candidate()["candidate"]))
    store.save(run, "test_crash")
    resources = {
        "state": "interrupted", "started_at": start.isoformat(),
        "updated_at": (start + timedelta(minutes=7)).isoformat(),
    }
    atomic_write(store.run_dir(run.id) / "resources.json", json_text(resources))
    return engine, run, resources


def test_resume_after_host_restart_preserves_session_results_and_remaining_budget(store, crashed):
    _, run, resources = crashed
    saved = store.run_dir(run.id) / "candidates" / f"{run.candidates[0].id}.json"
    original = saved.read_bytes()
    observed_errors = []
    backend = ScriptedBackend(candidate("PARTIAL", conclude=False),
                              on_call=lambda _: observed_errors.append(store.load(run.id).last_error))
    result = Orchestrator(store, backend).resume(run.id, message="Continue the same problem after restart.")
    assert len(backend.calls) == 1
    assert observed_errors == [None]
    assert backend.calls[0]["session"] == "test-solve-session"
    # Seven sampled minutes were spent, not twenty hours: two minutes of the ten remain.
    assert "about 120 active seconds" in backend.calls[0]["prompt"]
    assert "Continue the same problem after restart." in backend.calls[0]["prompt"]
    assert result.elapsed_seconds == 480
    assert result.active_since is None
    assert result.state == State.COMPLETED and result.stop_reason == PARTIAL
    interrupted = research(result)[0]
    assert interrupted["status"] == "INTERRUPTED" and "milestone" not in interrupted
    signals = result.native.solve_team.campaign.signals
    assert signals[0]["status"] == "unsolved"
    assert signals[0]["summary"] == "Recovered an interrupted team attempt; usage unknown"
    # The plan, the lost turn (charged as unknown), its review, one more turn and the closing review.
    assert result.iteration == 5 and result.usage.unknown_calls == 1
    assert result.native.solve_team.workers["primary"].turns == 2
    assert len(result.candidates) == 2 and saved.read_bytes() == original
    # Interrupted work was not silently accepted as a completed proof.
    assert all(item.level == Level.CLAIMED for item in result.candidates)
    assert result.native.solve_team.campaign.accepted_candidate_id is None
    assert not result.native.solve_team.active_attempts


def test_idle_web_clock_stops_at_observed_time_without_mutating_checkpoint(store, crashed, monkeypatch):
    _, run, _ = crashed
    service = WebService(store.root)
    before = store.load(run.id).model_dump()
    value = service.summary(run)
    assert not value["busy"]
    assert value["elapsed_seconds"] == 480
    assert value["elapsed_timing_basis"] == "last_resource_sample"
    assert value["resources"]["state"] == "interrupted"
    assert store.load(run.id).model_dump() == before
    monkeypatch.setattr(budget, "now", lambda: "2026-01-03T00:00:00+00:00")
    assert service.summary(run)["elapsed_seconds"] == 480
    # Never freeze a genuinely live worker based on a stale projection.
    monkeypatch.setattr(service.jobs, "running", lambda *a, **kw: True)
    assert service.summary(run)["elapsed_timing_basis"] == "wall_clock"


@pytest.mark.parametrize("change", [
    {"state": "running"}, {"state": "queued"},
    {"started_at": "2026-01-01T01:00:00+00:00"},
    {"updated_at": "2025-12-31T23:59:00+00:00"},
    {"updated_at": "2026-02-01T00:00:00+00:00"},
    {"updated_at": "2026-01-01T00:07:00"}, {"updated_at": "invalid"},
])
def test_invalid_or_other_execution_samples_do_not_reset_time(crashed, change):
    _, run, resources = crashed
    assert budget.interrupted_elapsed(run, resources) == 480
    assert budget.interrupted_elapsed(run, {**resources, **change}) is None


def test_remote_execution_keeps_its_existing_accounting(crashed):
    _, run, resources = crashed
    run = deepcopy(run)
    # A hosted response may still be running after the local worker died.
    run.mode = "chat"
    assert budget.interrupted_elapsed(run, resources) is None
