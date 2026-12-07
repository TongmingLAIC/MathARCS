"""The terminal front end, driven end to end on scripted agents."""

import json
import re
import time

import pytest
from agents import STATEMENT, AssistantBackend, TeamBackend, fake_lean
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.storage.core import Store

runner = CliRunner()


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A workspace whose agents are scripted: every route resolves to the same fake transport.

    Its pool is one agent declared in config.yaml, `agent`: a Codex agent with its own login.
    """
    (tmp_path / "config.yaml").write_text(
        "budget: {max_wall_time_minutes: 1, max_iterations: 10}\nfind: {fetch_sources: false}\n"
        "agents: [{id: agent}]\n")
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


# What a task that names no agent says about the one it takes.
FIRST = "No agent named; using agent (Codex · ChatGPT), the first in the pool."
FIRST_CODEX = "No agent named; using agent (Codex · ChatGPT), the first Codex agent in the pool."


def test_help_groups_core_workflows_and_assistants():
    output = runner.invoke(app, ["--help"]).output
    for word in ("Core workflows", "Assistants", "solve", "formalize", "find", "organize", "agents"):
        assert word in output
    for removed in ("verify", "submit", "demo"):
        assert not re.search(rf"^\s*│?\s*{removed}\b", output, re.M)


def test_solve_formalize_organize_chain(workspace):
    solved = workspace("solve", "--prompt", STATEMENT, "--agents", "agent,agent")
    assert "State: COMPLETED" in solved.output and "TEAM_ACCEPTED" in solved.output
    assert "matharcs formalize --from-run" in solved.output  # the next step is offered
    assert "No agent named" not in solved.output
    source = run_id(solved.output)
    seats = Store(workspace.root).load(source).config["solve"]["agent_slots"]
    assert [seat["id"] for seat in seats] == ["agent", "agent-2"]

    formal = workspace("formalize", "--from-run", source)
    assert FIRST_CODEX in formal.output
    assert "KERNEL_CHECKED" in formal.output and "Lean check KERNEL_REPLAYED" in formal.output
    assert "confirm it says what the problem says" in formal.output
    formal_id = run_id(formal.output)

    workspace.state["backend"] = AssistantBackend({
        "kind": "organization", "summary": "done",
        "report_markdowns": {"zh": "# 标题\n\n正文。", "en": "# Title\n\nBody."}})
    paper = workspace("organize", "--from-run", formal_id, "--language", "en")
    assert FIRST in paper.output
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
    # Both stages say up front which agent they take: Formalize's seats must be Codex agents.
    assert chained.output.count(FIRST) == chained.output.count(FIRST_CODEX) == 1
    assert chained.output.index(FIRST_CODEX) < chained.output.index("Starting run-")
    workspace.state["backend"] = TeamBackend(complete=False)
    partial = workspace("run", "--prompt", "Prove something much harder.", "--max-calls", "4")
    assert partial.output.count("Starting run-") == 1
    assert "nothing was formalized" in partial.output


@pytest.mark.parametrize("problem", ["responses-seat", "no-lean", "former-default"])
def test_run_refuses_a_formalize_team_that_cannot_run_before_solve_spends_anything(workspace, monkeypatch, problem):
    args, config = ["run", "--prompt", STATEMENT], workspace.root / "config.yaml"
    if problem == "responses-seat":
        workspace("agents", "add", "api", "--kind", "responses")
        args += ["--formalize-agents", "api"]
        reason = "Formalize seats need a local workspace to write and compile Lean"
    elif problem == "no-lean":
        fake_lean(monkeypatch, available=False)  # and formalize.lean.required stays true
        reason = "The independent Lean check needs lean on PATH"
    else:
        config.write_text(config.read_text() + "formalize: {agents: [default]}\n")
        reason = "no longer has a built-in `default` agent"
    refused = workspace(*args, ok=False)
    assert refused.exit_code == 2 and reason in refused.output
    # The refusal says it is about the Formalize stage, and comes before Solve started.
    assert "Error: Formalize stage (its agents: --formalize-agents, else formalize in config.yaml)" in refused.output
    assert "Starting run-" not in refused.output and Store(workspace.root).list_runs() == []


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
    assert workspace("agents").output.splitlines() == ["agent\tcodex\tgpt-6-astra\tmax\tconfig\tsigned in"]
    workspace("agents", "add", "codex-b", "--label", "Account B")
    workspace("agents", "add", "api", "--kind", "responses", "--api-key-env", "MY_KEY")
    workspace("agents", "add", "fast", "--account", "codex-b", "--model", "other-model")
    listing = workspace("agents", "list").output
    assert "codex-b\tcodex" in listing and "api\tresponses" in listing and "Account B" in listing
    saved = json.loads((workspace.root / ".matharcs" / "agents.json").read_text())["agents"]
    assert {a["id"]: a["backend"]["codex_identity"] for a in saved} == {
        "codex-b": "codex-b", "api": None, "fast": "codex-b"}
    assert workspace("agents", "add", "x", "--api-key-env", "K", ok=False).exit_code == 2
    declared = workspace("agents", "add", "agent", ok=False)
    assert declared.exit_code == 2 and "already defined in config.yaml" in declared.output
    # `default` is the name of the workspace's original login, never an agent's id.
    reserved = workspace("agents", "add", "default", ok=False)
    assert reserved.exit_code == 2 and "--account default" in reserved.output
    assert workspace("agents", "login", "api", ok=False).exit_code == 2  # no ChatGPT login to perform

    unknown = workspace("solve", "--prompt", STATEMENT, "--agents", "nobody", ok=False)
    assert unknown.exit_code == 2 and "Unknown agent 'nobody'" in unknown.output
    assert workspace("formalize", "--problem", "missing", "--agents", "agent,api", ok=False).exit_code == 2
    both = workspace("solve", "--prompt", "a", "--problem", "b", ok=False)
    assert both.exit_code == 2 and "exactly one" in both.output

    solved = workspace("solve", "--prompt", STATEMENT, "--agents", "codex-b,fast")
    seats = Store(workspace.root).load(run_id(solved.output)).config["solve"]["agent_slots"]
    assert [(s["id"], s["backend"]["model"]) for s in seats] == [("codex-b", "gpt-6-astra"), ("fast", "other-model")]
    # Adding an id the pool already has changes that agent where it stands, keeping what is not given.
    changed = workspace("agents", "add", "codex-b", "--model", "newer-model")
    assert "Changed codex-b (codex) in place" in changed.output
    saved = json.loads((workspace.root / ".matharcs" / "agents.json").read_text())["agents"]
    assert [(a["id"], a["label"], a["backend"]["model"], a["backend"]["reasoning_effort"]) for a in saved] == [
        ("codex-b", "Account B", "newer-model", None), ("api", None, "gpt-6-astra", "max"),
        ("fast", None, "other-model", None)]
    workspace("agents", "remove", "fast")
    assert "fast" not in workspace("agents").output
    assert workspace("agents", "remove", "fast", ok=False).exit_code == 2


def test_agents_usage_reads_each_chatgpt_login_once_and_says_when_it_resets(workspace, monkeypatch):
    """Usage is OpenAI's record of a login, read only by this command: no model request."""
    workspace("agents", "add", "api", "--kind", "responses", "--api-key-env", "MY_KEY")
    workspace("agents", "add", "twin", "--account", "agent")  # the same login as `agent`
    reads, answer = [], {}

    def usage(self):
        reads.append(self.profile)
        return answer

    monkeypatch.setattr("matharcs.web.account.CodexAccount.usage", usage)
    answer.update({"authenticated": True, "account": None, "error": None, "error_code": None, "usage": {
        "allowed": False, "resets_available": 1, "read_at": 0, "limits": [{
            "id": "codex", "name": None, "model": None, "reached": "rate_limit_reached", "credits": None,
            "windows": [{"used_percent": 100.0, "minutes": 10080, "resets_at": int(time.time()) + 4 * 86400 + 600}]}]}})
    assert "left" not in workspace("agents").output and reads == []  # listing never asks
    lines = workspace("agents", "usage").output.splitlines()
    # One read for the login both agents use; none for the agent billed to a key.
    assert reads == ["agent"] and len(lines) == 2
    assert lines[0].startswith("agent\tLIMIT REACHED · weekly 0% left, resets ") and "(in 4 d)" in lines[0]
    assert lines[0].endswith("1 usage reset(s) available in the official Codex")
    assert lines[1] == "twin\t" + lines[0].split("\t", 1)[1]
    assert workspace("agents", "usage", "api").output == "api\tno usage limit to read: it is billed to an API key\n"
    assert workspace("agents", "usage", "nobody", ok=False).exit_code == 2
    answer.update({"usage": None, "error": "Codex could not read this account's usage. Try again later.",
                   "error_code": "USAGE_FAILED", "authenticated": None})
    failed = workspace("agents", "usage", "agent", ok=False)
    assert failed.exit_code == 1 and failed.output == f"agent\tunavailable: {answer['error']}\n"
    answer.update({"usage": None, "error": None, "error_code": None, "authenticated": False})
    assert workspace("agents", "usage", "agent").output == "agent\tnot signed in\n"


def test_agents_usage_closes_each_connection_and_fails_when_an_agent_cannot_be_read(workspace, monkeypatch):
    workspace("agents", "add", "twin", "--account", "agent")
    workspace("agents", "add", "main", "--account", "default")
    (workspace.root / ".matharcs" / "codex-accounts" / "default").mkdir(parents=True)  # `default` is ambiguous
    opened, closed = [], []

    def usage(self):
        opened.append(self.profile)
        return {"authenticated": False, "account": None, "usage": None, "error": None, "error_code": None}

    monkeypatch.setattr("matharcs.web.account.CodexAccount.usage", usage)
    monkeypatch.setattr("matharcs.web.account.CodexAccount.close", lambda self: closed.append(self.profile))
    result = workspace("agents", "usage", ok=False)
    # Listed and read, the others still are; the agent the pool cannot resolve fails the command.
    assert result.exit_code == 1 and "main\tunusable: " in result.output and "twin\tnot signed in" in result.output
    assert opened == closed == ["agent"]  # one connection for the shared login, and it is closed


def test_a_reset_time_the_platform_cannot_show_leaves_the_rest_of_the_line():
    from matharcs.cli.agents import describe_usage

    line = describe_usage({"usage": {"allowed": True, "resets_available": None, "read_at": 0, "limits": [{
        "id": "codex", "name": None, "model": None, "reached": None, "credits": None,
        "windows": [{"used_percent": 40.0, "minutes": 10080, "resets_at": 2**63}]}]}}, time.time())
    assert line == "weekly 60% left"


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
    assert first.startswith("agent\tok\t1.5s\t") and "refused" not in first
    assert second.startswith("api\tFAILED\t1.5s\t")
    assert second.endswith("\tThe provider refused this account (restricted, HTTP 400)")
    assert sorted(asked) == [("chat", 30.0), ("codex", 30.0)]
    assert workspace("agents", "test", "agent", "agent").output.count("agent\tok") == 1
    assert workspace("agents", "test", "agent", "nobody", ok=False).exit_code == 2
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


def test_init_writes_a_short_starter_configuration_and_says_how_to_fill_the_pool(tmp_path, monkeypatch):
    fake_lean(monkeypatch)
    monkeypatch.setattr("matharcs.cli.workspace.python_exec", lambda *args, **kwargs: {"status": "OK"})
    result = runner.invoke(app, ["--root", str(tmp_path), "init"])
    assert result.exit_code == 0, result.output
    text = (tmp_path / "config.yaml").read_text()
    # `backend` is what a new agent starts from; no team names an agent the pool may not have.
    assert "backend:" in text and "default" not in text and len(text.splitlines()) < 20
    from matharcs.config import load_config

    config = load_config(tmp_path)
    assert (config.agents, config.solve.agents, config.formalize.agents) == ([], None, None)
    # The pool starts empty, and init says how to fill it: add an agent, then sign it in.
    report = json.loads(result.output.split("\n", 1)[1])
    assert report["agents"] == {}
    assert "add an agent (`matharcs agents add <id>`" in report["notes"][0]
    assert "then sign it in (`matharcs agents login <id>`" in report["notes"][0]
    # No login directory is created for an agent that does not exist.
    assert not (tmp_path / ".matharcs" / "codex-home").exists()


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
    assert failed.exit_code == 1 and "Reason: Agent agent: Scripted authentication failure" in failed.output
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
