"""The terminal front end, driven end to end on scripted agents."""

import json
import re

import pytest
from agents import STATEMENT, AssistantBackend, TeamBackend, fake_lean
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.storage.core import Store

runner = CliRunner()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A workspace whose agents are scripted: every route resolves to the same fake transport."""
    (tmp_path / "config.yaml").write_text(
        "budget: {max_wall_time_minutes: 1, max_iterations: 10}\nfind: {fetch_sources: false}\n")
    state = {"backend": TeamBackend(agents="all")}
    monkeypatch.setattr("matharcs.runtime.orchestrator.research_backend",
                        lambda settings, root=None, **kwargs: state["backend"])
    monkeypatch.setattr("matharcs.cli.agents._login_status", lambda store, agent: "signed in")
    fake_lean(monkeypatch)

    def invoke(*args, ok=True):
        result = runner.invoke(app, ["--root", str(tmp_path), *args])
        if ok:
            assert result.exit_code == 0, result.output
        return result

    invoke.state, invoke.root = state, tmp_path
    return invoke


def run_id(output):
    return re.search(r"run-[a-f0-9]{12}", output).group(0)


def test_help_groups_core_workflows_and_assistants():
    output = runner.invoke(app, ["--help"]).output
    for word in ("Core workflows", "Assistants", "solve", "formalize", "find", "organize", "agents"):
        assert word in output
    for removed in ("verify", "submit", "demo"):
        assert not re.search(rf"^\s*│?\s*{removed}\b", output, re.M)


def test_solve_formalize_organize_chain(workspace):
    solved = workspace("solve", "--prompt", STATEMENT, "--agents", "default,default")
    assert "State: COMPLETED" in solved.output and "TEAM_ACCEPTED" in solved.output
    assert "matharcs formalize --from-run" in solved.output  # the next step is offered
    source = run_id(solved.output)
    seats = Store(workspace.root).load(source).config["solve"]["agent_slots"]
    assert [seat["id"] for seat in seats] == ["default", "default-2"]

    formal = workspace("formalize", "--from-run", source)
    assert "KERNEL_CHECKED" in formal.output and "Lean check KERNEL_REPLAYED" in formal.output
    assert "confirm it says what the problem says" in formal.output
    formal_id = run_id(formal.output)

    workspace.state["backend"] = AssistantBackend({
        "kind": "organization", "summary": "done",
        "report_markdowns": {"zh": "# 标题\n\n正文。", "en": "# Title\n\nBody."}})
    paper = workspace("organize", "--from-run", formal_id, "--language", "en")
    assert "Manuscript (en):" in paper.output and "Manuscript (zh):" in paper.output
    paper_id = run_id(paper.output)
    exported = workspace("export", paper_id, "--language", "zh")
    assert "证据声明" in exported.output and "正文。" in exported.output
    bundle = workspace.root / "bundle.zip"
    workspace("export", paper_id, "--format", "bundle", "--output", str(bundle))
    assert bundle.read_bytes().startswith(b"PK")
    assert workspace("export", paper_id, "--format", "bundle", ok=False).exit_code == 2  # needs --output

    listing = workspace("status").output
    assert all(identifier in listing for identifier in (source, formal_id, paper_id))
    assert json.loads(workspace("status", source, "--json").output)["workflow"] == "solve"
    assert "# MathARCS experiment record" in workspace("report", source, "--show").output


def test_run_formalizes_only_an_accepted_proof(workspace):
    chained = workspace("run", "--prompt", STATEMENT)
    assert chained.output.count("Starting run-") == 2 and "KERNEL_CHECKED" in chained.output
    workspace.state["backend"] = TeamBackend(complete=False)
    partial = workspace("run", "--prompt", "Prove something much harder.", "--max-calls", "4")
    assert partial.output.count("Starting run-") == 1
    assert "nothing was formalized" in partial.output


def test_find_then_solve_the_chosen_problem(workspace):
    item = {"id": "p1", "title": "A problem", "statement": "Prove X.", "status": "UNKNOWN"}
    workspace.state["backend"] = AssistantBackend(
        {"kind": "selection", "summary": "one", "problem": item, "shortlist": [item]})
    found = workspace("find", "--query", "number theory", "--count", "1")
    assert "1. p1 [UNKNOWN] A problem" in found.output and "solve --from-find" in found.output
    assert "p1" in workspace("problems").output
    workspace.state["backend"] = TeamBackend()
    solved = workspace("solve", "--from-find", run_id(found.output), "--problem", "p1")
    assert Store(workspace.root).load(run_id(solved.output)).discovery_context is not None


def test_agent_pool_commands_and_friendly_errors(workspace, monkeypatch):
    assert "default\tcodex" in workspace("agents").output
    workspace("agents", "add", "codex-b", "--label", "Account B")
    workspace("agents", "add", "api", "--kind", "responses", "--api-key-env", "MY_KEY")
    workspace("agents", "add", "fast", "--account", "codex-b", "--model", "other-model")
    listing = workspace("agents", "list").output
    assert "codex-b\tcodex" in listing and "api\tresponses" in listing and "Account B" in listing
    saved = json.loads((workspace.root / ".matharcs" / "agents.json").read_text())["agents"]
    assert {a["id"]: a["backend"]["codex_identity"] for a in saved} == {
        "codex-b": "codex-b", "api": None, "fast": "codex-b"}
    assert workspace("agents", "add", "x", "--api-key-env", "K", ok=False).exit_code == 2
    assert workspace("agents", "add", "default", ok=False).exit_code == 2
    assert workspace("agents", "login", "api", ok=False).exit_code == 2  # no ChatGPT login to perform

    unknown = workspace("solve", "--prompt", STATEMENT, "--agents", "nobody", ok=False)
    assert unknown.exit_code == 2 and "Unknown agent 'nobody'" in unknown.output
    assert workspace("formalize", "--problem", "missing", "--agents", "default,api", ok=False).exit_code == 2
    both = workspace("solve", "--prompt", "a", "--problem", "b", ok=False)
    assert both.exit_code == 2 and "exactly one" in both.output

    solved = workspace("solve", "--prompt", STATEMENT, "--agents", "codex-b,fast")
    seats = Store(workspace.root).load(run_id(solved.output)).config["solve"]["agent_slots"]
    assert [(s["id"], s["backend"]["model"]) for s in seats] == [("codex-b", "gpt-6-astra"), ("fast", "other-model")]
    workspace("agents", "remove", "fast")
    assert "fast" not in workspace("agents").output
    assert workspace("agents", "remove", "fast", ok=False).exit_code == 2


def test_agents_test_asks_each_route_once_and_fails_when_a_provider_refuses(workspace, monkeypatch):
    """Readiness is local; only this explicit command spends a request to ask the provider."""
    workspace("agents", "add", "api", "--kind", "responses", "--api-key-env", "MY_KEY")
    asked = []

    def scripted(backend, root, config, *, timeout):
        asked.append((backend.mode, timeout))
        refused = backend.mode == "chat"
        return {"ok": not refused, "seconds": 1.5, "model": backend.model,
                "error": "The provider refused this account (restricted, HTTP 400)" if refused else None}

    monkeypatch.setattr("matharcs.providers.probe.probe", scripted)
    assert "ok" not in workspace("agents").output and asked == []  # listing never sends a request
    result = workspace("agents", "test", "--timeout", "30", ok=False)
    assert result.exit_code == 1
    first, second = result.output.splitlines()
    assert first.startswith("default\tok\t1.5s\t") and "refused" not in first
    assert second.startswith("api\tFAILED\t1.5s\t")
    assert second.endswith("\tThe provider refused this account (restricted, HTTP 400)")
    assert sorted(asked) == [("chat", 30.0), ("codex", 30.0)]
    assert workspace("agents", "test", "default", "default").output.count("default\tok") == 1
    assert workspace("agents", "test", "default", "nobody", ok=False).exit_code == 2
    assert len(asked) == 3  # an unknown ID is refused before any request is sent


def test_a_direction_given_with_a_new_task_reaches_the_team_and_leaves_the_problem_alone(workspace):
    solved = workspace("solve", "--prompt", STATEMENT, "--message", "  Try a telescoping sum first. ")
    run = Store(workspace.root).load(run_id(solved.output))
    assert run.native.steering == "Try a telescoping sum first." and run.problem.statement == STATEMENT
    prompts = [call["prompt"] for call in workspace.state["backend"].calls]
    assert prompts and all("Try a telescoping sum first." in prompt for prompt in prompts)
    # Editorial instructions are Organize's own input; a research direction is refused there.
    assert "--message" not in workspace("organize", "--help").output


def test_resume_adds_direction_and_stop_preserves_the_checkpoint(workspace):
    workspace.state["backend"] = TeamBackend(complete=False)
    first = workspace("solve", "--prompt", STATEMENT, "--max-calls", "3")
    identifier = run_id(first.output)
    before = Store(workspace.root).load(identifier)
    resumed = workspace("resume", identifier, "--max-calls", "6", "--message", "Try induction on n.")
    after = Store(workspace.root).load(identifier)
    assert after.iteration > before.iteration and "Model calls" in resumed.output
    prompts = [call["prompt"] for call in workspace.state["backend"].calls]
    assert any("Try induction on n." in prompt for prompt in prompts)
    assert after.config["solve"]["agent_slots"] == before.config["solve"]["agent_slots"]
    stopped = workspace("stop", identifier)
    assert "Stopped by user" in stopped.output or "COMPLETED" in stopped.output
    # The run ended at its call limit without an accepted proof. It says so, and continues as
    # soon as the limit is raised: no new direction is needed for unfinished work.
    finished = workspace("resume", identifier, "--max-groups", "2", ok=False)
    assert finished.exit_code == 2 and "ended at its time or call limit" in finished.output
    assert "--budget-time, --max-calls or --message" in finished.output
    assert Store(workspace.root).load(identifier).iteration == after.iteration
    workspace("resume", identifier, "--max-groups", "2", "--max-calls", "9")
    extended = Store(workspace.root).load(identifier)
    assert extended.iteration > after.iteration and extended.config["solve"]["max_groups"] == 2
    assert extended.native.steering == "Try induction on n."  # The standing direction is kept.
    assert workspace("status", "run-000000000000", ok=False).exit_code == 2


def test_init_writes_a_short_starter_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr("matharcs.cli.workspace.diagnostics", lambda store, config: {"ready": True})
    result = runner.invoke(app, ["--root", str(tmp_path), "init"])
    assert result.exit_code == 0, result.output
    text = (tmp_path / "config.yaml").read_text()
    assert "agents: [default]" in text and len(text.splitlines()) < 20
    from matharcs.config import load_config

    assert load_config(tmp_path).solve.agents == ["default"]


def test_exit_code_says_whether_a_run_stopped_on_an_error(workspace):
    """Scripts can chain commands: a finished or budget-limited run is 0, a failure is 1."""
    from matharcs.providers.base import BackendResult, BackendStatus

    class Failing(TeamBackend):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            if "global supervision" in prompt or not self.fail:
                return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)
            return BackendResult(BackendStatus.FAILED, invoked=True, error="Scripted authentication failure",
                                 usage={"input_tokens": 1, "output_tokens": 1})

    backend = workspace.state["backend"] = Failing()
    backend.fail = True
    failed = workspace("solve", "--prompt", STATEMENT, ok=False)
    # One line says why it stopped and which agent it was; the reason is not repeated as an error.
    assert failed.exit_code == 1 and "Reason: Agent default: Scripted authentication failure" in failed.output
    assert "Outcome:" not in failed.output and failed.output.count("Scripted authentication failure") == 1
    assert "State: PAUSED" in failed.output  # Nothing is lost; the run can be resumed.
    identifier = run_id(failed.output)
    assert workspace("resume", identifier, ok=False).exit_code == 1  # The same failure again.
    backend.fail = False
    resumed = workspace("resume", identifier)
    assert "State: COMPLETED" in resumed.output
    # A finished run is not silently "resumed": it needs a direction to continue.
    again = workspace("resume", identifier, "--max-calls", "30", ok=False)
    assert again.exit_code == 2 and "This task is complete. Add a direction to continue it (--message)" in again.output
    extended = workspace("resume", identifier, "--message", "Also treat the boundary case.", "--max-calls", "30")
    assert "State: COMPLETED" in extended.output
    assert len(Store(workspace.root).load(identifier).candidates) == 2
    # Reaching a limit is an ordinary pause, not an error.
    workspace.state["backend"] = TeamBackend(complete=False)
    limited = workspace("solve", "--prompt", "Prove something much harder.", "--max-calls", "3")
    assert limited.exit_code == 0
