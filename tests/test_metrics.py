from agents import STATEMENT, TeamBackend

from matharcs.config import Config
from matharcs.models import Problem, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.telemetry.metrics import run_metrics


def problem():
    return Problem(id="identity", title="Identity", statement=STATEMENT)


def test_measurements_distinguish_missing_handoffs_and_unknown_history(store):
    run = Orchestrator(store).create(Config(), problem(), workflow=Workflow.SOLVE)
    usage = {"input_tokens": 100, "output_tokens": 20}
    run.native.history = [
        {"role": "find", "status": "COMPLETED", "mode": "codex"},
        {
            "role": "find",
            "phase": "FIND",
            "status": "COMPLETED",
            "mode": "codex",
            "milestone": {"kind": "selection"},
            "invocation_seconds": 12.25,
            "usage": usage,
        },
        {"role": "research", "phase": "SOLVE", "worker_id": "primary", "slot_id": "default", "model": "model-a",
         "status": "COMPLETED", "mode": "codex", "milestone": {"kind": "candidate"},
         "invocation_seconds": 3.5, "usage": usage},
        {"role": "research", "phase": "SOLVE", "worker_id": "slot-default-2", "slot_id": "default-2",
         "status": "COMPLETED", "mode": "chat"},
        {"role": "supervision", "phase": "SOLVE", "worker_id": "supervisor", "status": "INTERRUPTED", "mode": "chat"},
        {
            "role": "supervision",
            "phase": "SOLVE",
            "worker_id": "supervisor",
            "status": "COMPLETED",
            "mode": "chat",
            "invocation_seconds": 5.0,
            "usage": usage,
        },
    ]
    metrics = run_metrics(run)
    assert metrics["schema_version"] == 2 and metrics["workflow"] == "solve"
    # A completed return without a milestone is a handoff error, wherever it was saved.
    assert metrics["stages"]["UNKNOWN"]["handoff_errors"] == 1
    assert metrics["stages"]["UNKNOWN"]["unmeasured_returns"] == 1
    # A return that reported no time leaves the total unknown, not zero.
    assert metrics["stages"]["UNKNOWN"]["timed_returns"] == 0
    assert metrics["stages"]["UNKNOWN"]["invocation_seconds"] is None
    assert metrics["stages"]["FIND"]["handoff_errors"] == 0
    assert metrics["stages"]["FIND"]["milestones"] == {"selection": 1}
    # Supervision returns a decision, not a milestone; an interrupted turn is not a handoff error.
    assert metrics["stages"]["SOLVE"] == {
        "returns": 4,
        "completed": 3,
        "handoff_errors": 1,
        "timed_returns": 2,
        "invocation_seconds": 8.5,
        "input_tokens": 200,
        "output_tokens": 40,
        "unmeasured_returns": 2,
        "milestones": {"candidate": 1},
    }
    agents = metrics["agents"]
    assert set(agents) == {"find", "primary", "slot-default-2", "supervisor"}
    assert (agents["primary"]["role"], agents["primary"]["seat"], agents["primary"]["model"]) == (
        "research", "default", "model-a")
    assert agents["slot-default-2"]["handoff_errors"] == agents["slot-default-2"]["unmeasured_returns"] == 1
    assert (agents["supervisor"]["returns"], agents["supervisor"]["completed"],
            agents["supervisor"]["handoff_errors"]) == (2, 1, 0)
    assert metrics["candidates"] == 0 and metrics["accepted_candidate_id"] is None
    assert "Missing measurements are unknown" in metrics["scope"]
    assert run.id not in str(metrics)


def test_metrics_of_a_supervised_run_record_levels_reviews_and_usage(store, config):
    engine = Orchestrator(store, TeamBackend())
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    metrics = run_metrics(run)
    assert metrics["state"] == "COMPLETED" and metrics["outcome"] == run.stop_reason
    assert metrics["model_calls"] == 3 and metrics["candidates"] == 1
    assert metrics["candidate_levels"] == {"TEAM_ACCEPTED": 1}
    assert metrics["supervisor_reviews"] == {"accepted": 1}
    assert metrics["accepted_candidate_id"] == run.candidates[0].id
    assert metrics["lean_checks"] == {}  # Nothing was formalized, so nothing was machine-checked.
    assert metrics["stages"]["SOLVE"]["milestones"] == {"candidate": 1}
    assert metrics["stages"]["SOLVE"]["handoff_errors"] == 0
    assert {name: (agent["role"], agent["returns"]) for name, agent in metrics["agents"].items()} == {
        "supervisor": ("supervision", 2), "primary": ("research", 1)}
    assert metrics["agents"]["primary"]["seat"] == "default"
    assert metrics["usage"]["input_tokens"] == 30 and metrics["supervisor_usage"]["input_tokens"] == 20
    assert run.id not in str(metrics)


def test_each_submission_is_attributed_to_the_seat_that_made_it(store, config):
    """An experiment record says who submitted what, so seats and their agents can be compared."""
    engine = Orchestrator(store, TeamBackend(agents=2))
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE,
                                     agents=["default", "default"]).id)
    authors = run_metrics(run)["candidate_authors"]
    assert sorted(authors) == sorted(c.id for c in run.candidates) and len(authors) == 2
    assert sorted(a["seat"] for a in authors.values()) == ["default", "default-2"]
    assert {a["group"] for a in authors.values()} == {"algebra"}
    record = (store.run_dir(run.id) / "report.md").read_text()
    for candidate in run.candidates:
        heading, attribution = record.split(f"### {candidate.id}", 1)[1].split("\n\n", 2)[:2]
        assert attribution == f"Submitted by seat `{authors[candidate.id]['seat']}` · group `algebra`"
