"""Independent limits on active groups and their combined researcher count."""

import pytest
from agents import pooled
from test_solve_team import TeamBackend, by, problem, supervising
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.config import Config, SolveConfig
from matharcs.models import State, Workflow
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.service import Options, ResumeRequest, StartRequest, WebService


def group_config(parallel=4, groups=2, calls=8):
    config = Config()
    config.solve = SolveConfig(parallel_agents=parallel, max_groups=groups)
    config.budget.max_iterations = calls
    return pooled(config)


@pytest.mark.parametrize("value", [0, -1, 33, True, 2.5, "2"])
def test_group_limits_reject_noninteger_and_out_of_range_values(value):
    with pytest.raises(ValueError):
        SolveConfig(parallel_agents=4, max_groups=value)
    with pytest.raises(ValueError):
        Options(max_groups=value)
    with pytest.raises(ValueError):
        ResumeRequest(max_groups=value)


def test_group_limit_never_exceeds_the_number_of_seats():
    original = Config()
    # Every team is supervised, so a group cap needs no seat count; one seat is one group.
    assert Config.model_validate({"solve": {"max_groups": 2}}).solve.group_limit == 1
    configured = Options(max_groups=2).apply(original, "solve")
    assert configured.solve.max_groups == 2 and configured.formalize.max_groups is None
    assert original.solve.max_groups is None and original.solve.parallel_agents is None
    # Without an extra cap, groups still need an agent each.
    uncapped = Config.model_validate({"solve": {"parallel_agents": 4}})
    assert uncapped.solve.max_groups is None and uncapped.solve.group_limit == 4
    assert SolveConfig(parallel_agents=2, max_groups=8).group_limit == 2


def test_one_group_can_use_multiple_researcher_slots(store):
    backend = TeamBackend(synchronize=True)
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(group_config(parallel=2, groups=1), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    assert backend.peak == 2 and len(run.native.solve_team.groups) == 1
    assert run.native.solve_team.groups[0].agents == 2
    assert len(run.candidates) == 2
    assert "Seat cap: 2; group cap: 1." in backend.calls[0]["prompt"]
    detail = WebService(store.root).detail(run.id)["team"]
    assert detail["max_groups"] == detail["effective_max_groups"] == 1


def test_supervisor_cannot_exceed_group_limit_even_below_agent_limit(store):
    backend = TeamBackend(seats=4, plans=[
        [{"id": f"route-{i}", "agents": 1, "objective": f"Route {i}"} for i in range(3)],
        [{"id": f"route-{i}", "agents": 1, "objective": f"Route {i}"} for i in range(2)],
    ])
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(group_config(parallel=4, groups=2), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.PAUSED
    assert "exceeds the configured seat/group limits" in run.last_error
    # Three groups of one agent fit the four seats, not the two groups: nobody was started.
    assert len(backend.calls) == 1 and not run.native.solve_team.groups and backend.peak == 0
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED, resumed.last_error
    assert "exceeds the configured seat/group limits" in backend.calls[1]["prompt"]
    assert [group.id for group in resumed.native.solve_team.groups] == ["route-0", "route-1"]
    assert set(resumed.native.solve_team.workers) == {"primary", "slot-agent-2"} and backend.peak <= 2


@pytest.mark.parametrize("planning_failure", ["oversized", "timeout"])
def test_lower_group_cap_on_resume_clamps_old_plan_and_retains_inactive_sessions(store, planning_failure):
    groups = [{"id": name, "agents": 1, "objective": name} for name in ["route-a", "route-b"]]

    class ResumeBackend(TeamBackend):
        failures = 0

        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            # The first supervision turn under the lowered cap fails to produce a usable plan.
            if supervising(prompt) and "group cap: 1." in prompt and not self.failures:
                self.failures += 1
                if planning_failure == "timeout":
                    self.calls.append({"author": "supervisor", "session": kwargs.get("session_id"),
                                       "prompt": prompt, "workspace": workspace})
                    return BackendResult(BackendStatus.INTERRUPTED, invoked=True,
                                         usage={"input_tokens": 1, "output_tokens": 1}, error="Planning timed out")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    # Plan, closing review, the old plan again (now too large), then one group within the cap.
    backend = ResumeBackend(complete=False, plans=[groups, groups] + ([groups] * (planning_failure == "oversized"))
                            + [groups[:1]])
    engine = Orchestrator(store, backend)
    run = engine.drive(engine.create(group_config(calls=4), problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED and len(run.native.solve_team.groups) == 2
    assert {worker.id: worker.group for worker in run.native.solve_team.workers.values()} == {
        "primary": "route-a", "slot-agent-2": "route-b"}
    peer = run.native.solve_team.workers["slot-agent-2"]
    saved_session, saved_turns = peer.session_id, peer.turns
    assert (saved_session, saved_turns) == ("session-slot-agent-2", 1)

    config = Config.model_validate(run.config)
    config.solve.max_groups = 1
    config.budget.max_iterations = 8
    paused = engine.resume(run.id, config=config, message="Continue with a single group.")
    assert paused.state == State.PAUSED and paused.iteration == 5
    assert ("exceeds the configured seat/group limits" if planning_failure == "oversized"
            else "Planning timed out") in paused.last_error
    # A missing plan starts nobody, and never falls back to the plan the new cap forbids.
    assert backend.research_turns == 2

    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED and resumed.iteration == 8, resumed.last_error
    assert [group.id for group in resumed.native.solve_team.groups] == ["route-a"]
    inactive = resumed.native.solve_team.workers["slot-agent-2"]
    assert (inactive.session_id, inactive.turns, inactive.group) == (saved_session, saved_turns, "route-b")
    researchers = [call for call in backend.calls if call["author"] != "supervisor"]
    assert len(researchers) == 3
    assert researchers[-1]["author"] == "primary" and researchers[-1]["workspace"].name == "workspace"
    assert researchers[-1]["session"] == "session-primary"
    assert "Continue with a single group." in researchers[-1]["prompt"]
    assert all("Seat cap: 4; group cap: 1." in call["prompt"] for call in by(backend, "supervisor")[2:])


def test_web_start_and_resume_preserve_or_override_group_limit_per_task(store, monkeypatch):
    web = WebService(store.root)
    monkeypatch.setattr(web, "config", lambda: pooled(Config()))
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launches.append((args, kwargs)))
    created = web.start(StartRequest(workflow="solve", statement=problem().statement,
                                    team={"agents": ["agent"] * 6}, options=Options(max_groups=2)))
    assert created["settings"]["max_groups"] == created["settings"]["effective_max_groups"] == 2
    assert len(created["settings"]["team"]["seats"]) == 6
    web.resume(created["id"], ResumeRequest())
    assert launches[-1][1]["config"]["solve"]["max_groups"] == 2
    web.resume(created["id"], ResumeRequest(max_groups=1))
    assert launches[-1][1]["config"]["solve"]["max_groups"] == 1
    assert launches[-1][1]["config"]["solve"]["parallel_agents"] == 6
    assert store.load(created["id"]).config["solve"]["max_groups"] == 2
    with pytest.raises(ValueError, match="team workflows"):
        web.start(StartRequest(workflow="find", options=Options(max_groups=2)))
    found = Orchestrator(store).create(pooled(Config()), workflow=Workflow.FIND)
    with pytest.raises(ValueError, match="team workflows"):
        web.resume(found.id, ResumeRequest(max_groups=1))


def test_cli_start_and_resume_pass_both_limits_to_execution(store, monkeypatch):
    backend = TeamBackend(complete=False, seats=4)

    def factory(*args):
        return Orchestrator(store, backend)

    monkeypatch.setattr("matharcs.cli.common.Orchestrator", factory)
    monkeypatch.setattr("matharcs.cli.research.Orchestrator", factory)
    monkeypatch.setattr("matharcs.cli.tasks.Orchestrator", factory)
    # The workspace's pool: one agent, seated four times.
    (store.root / "config.yaml").write_text("agents: [{id: agent}]\n")
    cli = CliRunner()
    prefix = ["--root", str(store.root)]
    started = cli.invoke(app, prefix + ["solve", "--prompt", problem().statement,
                        "--agents", "agent,agent,agent,agent", "--max-groups", "2",
                        "--max-iterations", "3"])
    assert started.exit_code == 0, started.output
    run = store.list_runs()[0]
    assert run.config["solve"]["max_groups"] == 2 and run.config["solve"]["parallel_agents"] == 4
    assert run.state == State.COMPLETED and run.iteration == 3
    # Seats belong to the saved task; a continuation can only change limits and direction.
    refused = cli.invoke(app, prefix + ["resume", run.id, "--agents", "agent,agent"])
    assert refused.exit_code == 2 and store.load(run.id).config == run.config
    resumed = cli.invoke(app, prefix + ["resume", run.id, "--max-groups", "1", "--max-iterations", "6",
                                       "--message", "Try the boundary case."])
    assert resumed.exit_code == 0, resumed.output
    saved = store.load(run.id)
    assert saved.config["solve"]["parallel_agents"] == 4
    assert saved.config["solve"]["agent_slots"] == run.config["solve"]["agent_slots"]
    assert saved.config["solve"]["max_groups"] == 1 and saved.iteration == 6
    rejected = cli.invoke(app, prefix + ["solve", "--prompt", problem().statement, "--max-groups", "0"])
    assert rejected.exit_code == 2
    assert len(store.list_runs()) == 1
    found = Orchestrator(store).create(pooled(Config()), workflow=Workflow.FIND)
    limited = cli.invoke(app, prefix + ["resume", found.id, "--max-groups", "1"])
    assert limited.exit_code == 2 and "apply only to Solve and Formalize" in limited.output
