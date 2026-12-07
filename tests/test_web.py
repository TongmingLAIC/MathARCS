"""Local HTTP and background-process contracts; scripted agents, no model billing."""

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import yaml
from agents import AGENT, FAILING, LEAN, STATEMENT, TeamBackend, pooled
from fake_app_server import PREAMBLE
from typer.testing import CliRunner

from matharcs import __version__
from matharcs.cli import app
from matharcs.config import Config
from matharcs.models import (
    CandidateInput,
    FormalFile,
    FormalSubmission,
    Level,
    Phase,
    Problem,
    State,
    Workflow,
    digest,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import json_text
from matharcs.web.jobs import BusyError
from matharcs.web.server import LocalServer
from matharcs.web.service import ResumeRequest, StartRequest, WebService

SIGNED_IN = {
    "available": True, "authenticated": True,
    "account": {"type": "chatgpt", "email": "tester@example.com", "plan_type": "pro"},
    "login": None,
}

# A stand-in for the official Codex CLI, so detached workers run the real transport, campaign
# and checkpoints. The scripted team is the one the in-process tests use (tests/agents.py).
FAKE_CODEX = r"""
import json, os, re, sys, time, uuid
from pathlib import Path

args = sys.argv[1:]
if os.environ.get("MATHARCS_FAKE_ENV_LOG"):
    with Path(os.environ["MATHARCS_FAKE_ENV_LOG"]).open("a") as stream:
        stream.write(json.dumps({
            "args": args, "home": os.environ.get("CODEX_HOME"),
            "sqlite": os.environ.get("CODEX_SQLITE_HOME"),
            "api_key_present": "OPENAI_API_KEY" in os.environ}) + "\n")
if args == ["--version"]:
    print("codex-cli scripted-web-tests")
    raise SystemExit
if args[-2:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    raise SystemExit
if "--help" in args:
    print("--json --output-last-message --sandbox resume --listen")
    raise SystemExit

sys.path.insert(0, __TESTS__)
from agents import STATEMENT, TeamBackend


def emit(event):
    print(json.dumps(event), flush=True)


def counters(usage):
    return json.dumps({"type": "event_msg", "payload": {
        "type": "token_count", "info": {"total_token_usage": usage}}}) + "\n"


behavior = os.environ.get("MATHARCS_NATIVE_FAKE", "complete")
prompt = sys.stdin.read()
ids = dict(re.findall(r"(?m)^(run_id|task_id): (.+)$", prompt))
session = args[-2] if "resume" in args else os.environ.get("MATHARCS_FAKE_THREAD_ID") or str(uuid.uuid4())
record = Path(os.environ["CODEX_HOME"]) / "sessions" / (session + ".jsonl")
record.parent.mkdir(parents=True, exist_ok=True)
usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
if record.exists():
    usage = json.loads(record.read_text().splitlines()[-1])["payload"]["info"]["total_token_usage"]
else:
    record.write_text(counters(usage))
emit({"type": "thread.started", "thread_id": session})
supervising = re.search(r"(?m)^Task: (SOLVE|FORMALIZE) global supervision", prompt)
if behavior == "visible_then_slow" and not supervising:
    for message in ("First complete lemma.", "Second complete derivation."):
        emit({"type": "item.completed", "item": {"type": "agent_message", "text": message}})
    time.sleep(120)  # Until the test stops the turn; never long enough to finish by itself.
work = Path.cwd()
answer = "Full ordinary Markdown answer with mathematical derivations.\n"
if "Task: FIND" in prompt or "Task: ORGANIZE" in prompt:
    if "Task: FIND" in prompt:
        problem = {"id": "fixture-problem", "title": "Fixture discovery", "statement": STATEMENT,
                   "selection_reason": "Test ranking"}
        milestone = {"kind": "selection", "summary": "One scripted problem.",
                     "problem": problem, "shortlist": [problem]}
    else:
        milestone = {"kind": "organization", "summary": "Scripted manuscript.", "report_markdowns": {
            "en": "# Scripted exposition\n\nThe identity holds by definition.",
            "zh": "# 脚本化论文\n\n该恒等式由定义成立。"}}
    # The preferred Codex channel: a small milestone file next to an ordinary Markdown answer.
    path = work / "submissions" / (ids["task_id"] + ".json")
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({**ids, **milestone}))
else:
    counter = work / "fake-call-count"
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    team = TeamBackend(complete=behavior != "partial")
    team.research_turns = count - 1
    answer += team.invoke_native(prompt, None, work, None, on_session=lambda value: None).text
Path(args[args.index("--output-last-message") + 1]).write_text(answer)
emit({"type": "item.completed", "item": {
    "type": "command_execution", "command": "python research.py", "exit_code": 0}})
usage = {key: usage.get(key, 0) + value for key, value in
         {"input_tokens": 19, "output_tokens": 7, "cached_input_tokens": 3}.items()}
with record.open("a") as stream:
    stream.write(counters(usage))
emit({"type": "turn.completed", "usage": usage})
"""


def scripted_codex(path):
    """Write the stand-in CLI; returns the path to configure as backend.codex_command."""
    path.write_text(f"#!{sys.executable}\n" + PREAMBLE + FAKE_CODEX.replace(
        "__TESTS__", repr(str(Path(__file__).parent))))
    path.chmod(0o755)
    return str(path)


class ScriptedAccount:
    """Stands in for the Codex account RPC client: a scripted status, never a real login."""

    def __init__(self, status, command=None, root=None, profile=None, excluded_env=()):
        self.scripted, self.profile, self.excluded_env = status, profile, excluded_env
        self.calls, self.closed = [], False

    def status(self):
        self.calls.append("status")
        return self.scripted

    def start(self):
        self.calls.append("login")
        return self.scripted

    def switch(self):
        self.calls.append("switch")
        return self.scripted

    def logout(self):
        self.calls.append("logout")
        return self.scripted

    def cancel(self):
        self.calls.append("cancel")
        return self.scripted

    def close(self):
        self.closed = True


@contextmanager
def serving(service, *, account_status=None):
    server = LocalServer(service, port=0)
    if account_status is not None:
        # Scripted research fixtures do not implement account RPC. Never inspect real logins.
        server.agents.account_factory = lambda command, **options: ScriptedAccount(
            account_status, command, **options)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        # Requests that create or load a run wait for durable writes; allow for a busy disk.
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False,
                          timeout=60) as client:
            yield client, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def write_config(root, config):
    (root / "config.yaml").write_text(yaml.safe_dump(config.model_dump(mode="json")))


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "scripted-codex-home"))
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "complete")
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret-never-sent-to-browser")
    config = Config()
    config.backend.codex_command = scripted_codex(tmp_path / "scripted-codex")
    config.backend.model = "configured-model"
    config.backend.reasoning_effort = "high"
    config.budget.max_wall_time_minutes = 1
    config.budget.max_iterations = 10
    # No machine has to provide Lean, and one that does must not change these results:
    # the controller finds no checker, so drafts stay unchecked and are labelled as such.
    config.formalize.lean.required = False
    config.formalize.lean.command = "lean-absent-in-web-tests"
    # The workspace's pool: one config.yaml agent, `agent`, on this route and its own login.
    write_config(tmp_path, pooled(config))
    service = WebService(tmp_path)
    yield service
    # Never leave a slow fixture process behind, including after a failed assertion.
    for run in service.store.list_runs():
        if service.jobs.running(run.id):
            service.stop(run.id)
            wait_for(lambda: not service.jobs.running(run.id))


def wait_for(predicate, seconds=120):
    # Generous on purpose: every checkpoint is fsynced, and a loaded machine is several times slower.
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for background worker")


def finished(web, run_id):
    wait_for(lambda: not web.jobs.running(run_id))
    return web.detail(run_id)


def solved_run(service, **team):
    """A finished Solve task driven by the scripted team, without a worker process."""
    engine = Orchestrator(service.store, TeamBackend(**team))
    problem = service.store.save_problem(Problem(id="identity", title="Identity", statement=STATEMENT))
    return engine.drive(engine.create(service.config(), problem, workflow=Workflow.SOLVE).id)


def test_activity_download_keeps_all_attempts_beyond_polling_window(web):
    from matharcs.telemetry.activity import ActivityReporter

    run = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND)
    directory = web.store.run_dir(run.id)
    for number in range(25):
        attempt = f"tasks/attempt-{number}"
        ActivityReporter(directory / attempt).record("search", "completed", "PRIVATE_IDENTIFIER")
        run.native.history.append({"answer": f"{attempt}/answer.md"})
    # Legacy root-level answers remain readable and mark missing archives honestly.
    run.native.history.append({"answer": "old-answer.md"})
    web.store.save(run, "archive_fixture")
    with serving(web) as (client, _):
        response = client.get(f"/api/runs/{run.id}/activity")
        assert response.status_code == 200
        assert "application/x-ndjson" in response.headers["Content-Type"]
        records = [json.loads(line) for line in response.text.splitlines()]
        assert len([r for r in records if r.get("kind") == "search"]) == 25
        assert any(not stream["available"] for stream in records[0]["streams"])
        assert "PRIVATE_IDENTIFIER" not in response.text and str(directory) not in response.text
        assert client.get(f"/api/runs/{run.id}/activity?path=anything").status_code == 400


def test_bootstrap_describes_workspace_defaults_pool_and_lean_without_connection_details(web):
    run = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND)
    with web.store.connect() as db:
        # A checkpoint of an earlier MathARCS version is counted, never listed or migrated.
        db.execute("INSERT INTO runs VALUES (?, ?, ?)", ("run-0123456789ab", "2025-01-01", "{}"))
    with serving(web) as (client, server):
        response = client.get("/api/bootstrap")
        assert response.status_code == 200
        data = response.json()
        assert set(data) == {"version", "defaults", "pool", "lean", "config_error", "runs",
                             "problems", "legacy_runs", "csrf_token", "protocol"}
        assert data["csrf_token"] == server.csrf_token and data["config_error"] is None
        # The page sends no change to a server whose browser API is not its own.
        assert data["protocol"] == 4
        defaults = data["defaults"]
        assert defaults["budget_minutes"] == 1 and defaults["max_iterations"] == 10
        assert defaults["full_budget"] is False and defaults["allow_api_billing"] is True
        # No agent is preferred: a new task starts with none chosen unless config.yaml chose a team.
        assert defaults["solve"]["agents"] == defaults["formalize"]["agents"] == []
        assert defaults["solve"]["supervisor"] is None
        assert defaults["find"] == defaults["organize"] == {"agent": None}
        # Every agent is a peer from config.yaml or agents.json; there is no built-in one.
        assert [(agent["id"], agent["source"], agent["kind"], agent["model"], agent["editable"])
                for agent in data["pool"]] == [(AGENT, "config", "codex", "configured-model", False)]
        assert "model_defaults" not in defaults  # A new agent starts from GET /api/agents' template.
        assert data["version"] == __version__
        # This workspace names a checker that is not installed; the page is told so up front.
        assert data["lean"]["available"] is False and "lean" in data["lean"]["missing"]
        assert [item["id"] for item in data["runs"]] == [run.id]
        assert data["problems"] == [] and data["legacy_runs"] == 1
        for path in ("", "/report", "/activity"):
            legacy = client.get("/api/runs/run-0123456789ab" + path)
            assert legacy.status_code == 400 and "earlier MathARCS version" in legacy.json()["error"]
        assert "test-secret-never-sent-to-browser" not in response.text
        assert "codex_command" not in response.text and str(web.store.root) not in response.text
        instance = client.get("/api/instance").json()
        # The browser API changed with the usage route: `serve` never reuses an older server.
        assert instance["application"] == "MathARCS" and instance["protocol"] == 4
        # A configuration this version refuses is explained; saved tasks stay readable.
        (web.store.root / "config.yaml").write_text("backend:\n  mode: manual\n")
        broken = client.get("/api/bootstrap").json()
        assert broken["defaults"] is None and broken["pool"] == [] and broken["lean"] is None
        assert "config.yaml" in broken["config_error"] and "Manual handoff" in broken["config_error"]
        # A file that is not even YAML is a configuration error too: located, never quoted.
        (web.store.root / "config.yaml").write_text("backend:\n  model: [private-unclosed-value\n")
        unreadable = client.get("/api/bootstrap")
        assert unreadable.status_code == 200 and "not valid YAML (line " in unreadable.json()["config_error"]
        agents = client.get("/api/agents")
        assert agents.status_code == 400 and "not valid YAML" in agents.json()["error"]
        assert client.get("/api/models").json()["error_code"] == "CONFIG_INVALID"
        started = client.post("/api/runs", json={"workflow": "solve", "statement": "Typed."},
                              headers={"X-MathARCS-Token": server.csrf_token})
        assert started.status_code == 400 and "not valid YAML" in started.json()["error"]
        for response in (unreadable, agents, started):
            assert "private-unclosed-value" not in response.text
        assert len(web.store.list_runs()) == 1 and web.store.list_problems() == []
        assert [item["id"] for item in broken["runs"]] == [run.id]
        refused = client.post("/api/runs", json={"workflow": "find"},
                              headers={"X-MathARCS-Token": server.csrf_token})
        assert refused.status_code == 400 and len(web.store.list_runs()) == 1


def test_api_exposes_partial_scope_open_obligations_and_failed_lean_check(web):
    engine = Orchestrator(web.store)
    problem = Problem(id="coverage-fixture", title="Coverage fixture", statement="All n")
    run = engine.create(web.config(), problem, workflow=Workflow.FORMALIZE)
    run.iteration = 1
    source = FormalFile(path="formal/Main.lean", size=len(LEAN), sha256=digest(LEAN), content=LEAN)
    engine._candidate(
        run,
        CandidateInput(claim="theorem base : P 0", proof="Lean 4 formalization of the base case.",
                       scope="PARTIAL", remaining_obligations=["All positive n"]),
        FormalSubmission(statement="theorem base : P 0", files=[source], module_root="formal",
                         declarations=["base"], receipt=dict(FAILING)),
    )
    engine._finish(run, "Scripted coverage fixture, not a mathematical success")
    with serving(web, account_status=SIGNED_IN) as (client, _):
        data = client.get(f"/api/runs/{run.id}").json()
        candidate = data["candidates"][-1]
        assert candidate["level"] == "CLAIMED" and candidate["scope"] == "PARTIAL"
        assert candidate["author"] is None  # Recorded directly here; no seat submitted it.
        assert candidate["remaining_obligations"] == ["All positive n"]
        assert candidate["formal"]["receipt"]["status"] == "ERROR"
        assert candidate["formal"]["files"] == [
            {"path": "formal/Main.lean", "size": len(LEAN), "sha256": digest(LEAN)}]
        outcome = data["outcome"]
        assert outcome["accepted"] is False and outcome["candidate"]["id"] == candidate["id"]
        assert outcome["candidate"]["check"]["status"] == "ERROR"
        assert outcome["candidate"]["check"]["passed"] is False
        assert {step["step"]: step["reached"] for step in outcome["ladder"]} == {
            "submitted": True, "kernel_checked": False, "statement_reviewed": False,
            "human_confirmed": False}
        assert data["can_formalize"] is False and data["can_organize"] is True
        report = client.get(f"/api/runs/{run.id}/report").text
        assert "claimed scope: PARTIAL" in report and "Evidence level: **CLAIMED**" in report
        assert "All positive n" in report and "Controller Lean check: **ERROR**" in report
        assert "0 kernel-checked" in report


def team_sessions(run):
    team = run.native.solve_team
    return {team.supervisor_session_id, *(worker.session_id for worker in team.workers.values())}


def test_http_find_solve_formalize_use_shared_checkpoints_and_separate_sessions(web, monkeypatch):
    personal_home = web.store.root / "scripted-codex-home"
    personal_home.mkdir()
    sentinel = b'{"test_only": "personal login must stay unchanged"}'
    (personal_home / "auth.json").write_bytes(sentinel)
    env_log = web.store.root / "worker-codex-env.jsonl"
    monkeypatch.setenv("MATHARCS_FAKE_ENV_LOG", str(env_log))
    with serving(web, account_status=SIGNED_IN) as (client, _):
        bootstrap = client.get("/api/bootstrap")
        assert bootstrap.status_code == 200
        assert "test-secret-never-sent-to-browser" not in bootstrap.text
        assert "codex_command" not in bootstrap.text
        client.headers["X-MathARCS-Token"] = bootstrap.json()["csrf_token"]
        response = client.post("/api/runs", json={"workflow": "find", "query": "Small problems", "count": 2})
        assert response.status_code == 202, response.text
        found = finished(web, response.json()["id"])
        assert found["state"] == "COMPLETED", found["last_error"]
        assert found["shortlist"][0]["status"] == "UNKNOWN"
        assert found["can_formalize"] is False and found["can_organize"] is False
        problem_id = found["shortlist"][0]["id"]
        response = client.post("/api/runs", json={"workflow": "solve", "problem_id": problem_id,
                                                  "from_discovery": found["id"],
                                                  "discovery_problem_sha256": found["shortlist_bindings"][problem_id]})
        assert response.status_code == 202, response.text
        solved = finished(web, response.json()["id"])
        assert solved["state"] == "COMPLETED", solved["last_error"]
        # Solve ends at a team review: an informal proof is never kernel-checked by Solve.
        proof = solved["candidates"][0]
        assert proof["level"] == "TEAM_ACCEPTED" and proof["formal"] is None
        assert proof["author"]["seat"] == AGENT and proof["author"]["group"]  # who submitted it
        assert solved["outcome"]["accepted"] is True
        assert solved["outcome"]["ladder"][-1] == {"step": "kernel_checked", "reached": False}
        assert solved["can_formalize"] is True and solved["can_organize"] is True
        saved_source = json_text(web.store.load(solved["id"]))
        response = client.post("/api/runs", json={"workflow": "formalize", "from_run": solved["id"]})
        assert response.status_code == 202, response.text
        formal = finished(web, response.json()["id"])
        assert formal["workflow"] == "formalize" and formal["state"] == "COMPLETED", formal["last_error"]
        assert found["problem_id"] is None and found["problem_key"] is None
        assert solved["problem_id"] == formal["problem_id"] == problem_id
        assert solved["problem_key"] == formal["problem_key"]
        assert len(solved["problem_key"]) == 64
        assert solved["discovery_context"]["source_run_id"] == found["id"]
        assert solved["source_run_id"] == found["id"] and formal["source_run_id"] == solved["id"]
        assert solved["discovery_context"]["files"]
        assert formal["discovery_context"] is None
        # The formalizer starts from the exact accepted proof, frozen with its evidence level.
        assert formal["formal_source"]["source_run_id"] == solved["id"]
        assert formal["formal_source"]["candidate_id"] == proof["id"]
        assert formal["formal_source"]["candidate_sha256"] == proof["sha256"]
        assert formal["formal_source"]["source_level"] == "TEAM_ACCEPTED"
        assert formal["formal_source"]["proof"] == proof["proof"]
        draft = formal["candidates"][0]
        # Without a passing controller check the level stays an agent's claim, whatever the review says.
        assert draft["formal"]["receipt"]["status"] == "UNAVAILABLE"
        assert draft["level"] == "CLAIMED" and draft["level"] != "KERNEL_CHECKED"
        assert draft["formal"]["files"][0]["path"] == "formal/Main.lean"
        assert "WITHOUT a kernel check" in formal["stop_reason"]
        assert formal["settings"]["lean"]["required"] is False
        solving, formalizing = web.store.load(solved["id"]), web.store.load(formal["id"])
        assert None not in team_sessions(solving) | team_sessions(formalizing)
        assert len(team_sessions(solving)) == len(team_sessions(formalizing)) == 2
        assert not team_sessions(solving) & team_sessions(formalizing)
        assert web.store.load(found["id"]).native.solver_session_id not in team_sessions(solving)
        assert solving.native.solver_session_id is None and formalizing.native.solver_session_id is None
        assert json_text(solving) == saved_source
        detail = client.get(f"/api/runs/{formal['id']}")
        assert detail.json()["events"] and detail.json()["report"]["text"]
        download = client.get(f"/api/runs/{formal['id']}/report")
        assert download.status_code == 200
        assert "attachment" in download.headers["content-disposition"]
        assert "Controller Lean check: **UNAVAILABLE**" in download.text
        source = client.get(f"/api/runs/{formal['id']}/formal-source",
                            params={"candidate": draft["id"], "path": "formal/Main.lean"})
        assert source.status_code == 200 and source.text == LEAN
        # The pool agent signs in from its own login namespace in the workspace.
        isolated_home = web.store.root / ".matharcs" / "codex-accounts" / AGENT
        calls = [json.loads(line) for line in env_log.read_text().splitlines()]
        turns = found["iteration"] + solved["iteration"] + formal["iteration"]
        assert (found["iteration"], solved["iteration"], formal["iteration"]) == (1, 3, 3)
        assert len([call for call in calls if "exec" in call["args"] and "--help" not in call["args"]]) == turns
        assert all(call["home"] == call["sqlite"] == str(isolated_home) for call in calls)
        assert all(not call["api_key_present"] for call in calls)
        assert len(list((isolated_home / "sessions").glob("*.jsonl"))) == 5
        assert not (isolated_home / "auth.json").exists()
        assert list(personal_home.iterdir()) == [personal_home / "auth.json"]
        assert (personal_home / "auth.json").read_bytes() == sentinel
        assert os.environ["CODEX_HOME"] == str(personal_home)


def test_history_identity_separates_same_titles_and_changed_statements(web):
    problem = Problem(id="sample-problem", title="A shared title", statement="For all n > 0, P(n).")
    run = Orchestrator(web.store).create(web.config(), problem=problem, workflow=Workflow.SOLVE)
    original = web.summary(run)
    run.problem.title = "A more descriptive title"
    run.problem.status = "SOLVED"
    assert web.summary(run)["problem_key"] == original["problem_key"]

    run.problem.title = original["title"]
    run.problem.id = "different-problem"
    assert web.summary(run)["problem_key"] != original["problem_key"]
    run.problem.id = "sample-problem"
    run.problem.statement = "For all n >= 0, P(n)."
    assert web.summary(run)["problem_key"] != original["problem_key"]
    # Grouping metadata is a projection; reading it does not change saved checkpoints.
    assert web.summary(web.store.load(run.id)) == original


def test_http_choose_second_find_problem_rejects_stale_selection(web):
    engine = Orchestrator(web.store)
    source = engine.create(web.config(), workflow=Workflow.FIND, discovery_request="Prefer elementary proofs")
    source.shortlist = [Problem(id=f"choice-{i}", title=f"Choice {i}", statement=f"Statement {i}",
                                lean_feasibility="Finite sum lemmas") for i in (1, 2)]
    source.problem = source.shortlist[0]
    source.state, source.phase = State.COMPLETED, Phase.REPORT
    web.store.save(source, "fixture_shortlist")
    with serving(web, account_status=SIGNED_IN) as (client, _):
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        found = client.get(f"/api/runs/{source.id}").json()
        assert found["shortlist_count"] == 2 and found["problem_id"] is None
        request = {"workflow": "solve", "problem_id": "choice-2", "from_discovery": source.id,
                   "discovery_problem_sha256": "0" * 64}
        assert client.post("/api/runs", json=request).status_code == 400
        assert len(web.store.list_runs()) == 1
        request["discovery_problem_sha256"] = found["shortlist_bindings"]["choice-2"]
        response = client.post("/api/runs", json=request)
        assert response.status_code == 202, response.text
        solved = finished(web, response.json()["id"])
        assert solved["problem"]["statement"] == "Statement 2"
        assert solved["source_run_id"] == source.id
        assert solved["discovery_context"]["source_run_id"] == source.id
        assert web.store.load(source.id).problem.id == "choice-1"
        assert len(web.store.list_runs()) == 2


@pytest.mark.parametrize("fields", [
    {"workflow": "find", "from_discovery": "run-aaaaaaaaaaaa", "problem_id": "p"},
    {"workflow": "solve", "problem_id": "p", "discovery_problem_sha256": "0" * 64},
    {"workflow": "solve", "statement": "Typed", "discovery_problem_sha256": "0" * 64},
    {"workflow": "solve", "problem_id": "p", "from_discovery": "run-aaaaaaaaaaaa"},
    {"workflow": "solve", "statement": "Typed", "from_discovery": "run-aaaaaaaaaaaa",
     "discovery_problem_sha256": "0" * 64},
    {"workflow": "formalize", "problem_id": "p", "from_discovery": "run-aaaaaaaaaaaa",
     "discovery_problem_sha256": "0" * 64},
    {"workflow": "solve", "problem_id": "p", "from_discovery": "run-aaaaaaaaaaaa",
     "discovery_problem_sha256": "not-a-hash"},
])
def test_discovery_selection_requires_explicit_valid_binding(fields):
    with pytest.raises(ValueError):
        StartRequest(**fields)


def test_history_unselected_searches_keep_individual_run_identities(web):
    engine = Orchestrator(web.store)
    searches = [
        engine.create(web.config(), workflow=Workflow.FIND, discovery_request="Small problems")
        for _ in range(2)
    ]
    records = web.bootstrap()["runs"]
    assert {record["id"] for record in records} == {run.id for run in searches}
    assert all(record["problem_id"] is None and record["problem_key"] is None for record in records)


@pytest.mark.parametrize("criteria", [
    "First line\n" + "Detailed requirements. " * 200,
    "A long first line " * 100,
])
def test_find_history_title_is_bounded_but_full_request_is_preserved(web, criteria):
    run = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND, discovery_request=criteria)
    summary = web.summary(run)
    assert len(summary["title"]) <= 120
    assert "\n" not in summary["title"]
    assert summary["title"].removesuffix("…") in criteria
    detail = web.detail(run.id)
    assert detail["discovery_request"] == criteria
    assert web.store.load(run.id).discovery_request == criteria


@pytest.mark.parametrize("title", ["A custom problem", None])
def test_http_custom_problem_starts_at_solve_and_keeps_formalization_in_same_group(web, title):
    statement = "For every positive integer n, determine whether P(n) holds."
    with serving(web, account_status=SIGNED_IN) as (client, _):
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        response = client.post("/api/runs", json={
            "workflow": "solve", "statement": statement, "title": title,
        })
        assert response.status_code == 202, response.text
        solved = finished(web, response.json()["id"])
        expected_title = title or statement[:100]
        assert solved["title"] == expected_title
        assert solved["problem"]["statement"] == statement
        assert solved["problem"]["status"] == "UNKNOWN"
        assert solved["shortlist"] == []
        bootstrap = client.get("/api/bootstrap").json()
        assert [run["workflow"] for run in bootstrap["runs"]] == ["solve"]
        assert bootstrap["problems"][0]["id"] == solved["problem_id"]

        response = client.post("/api/runs", json={"workflow": "formalize", "from_run": solved["id"]})
        assert response.status_code == 202, response.text
        formal = finished(web, response.json()["id"])
        assert formal["problem"] == solved["problem"]
        assert formal["problem_key"] == solved["problem_key"]
        records = client.get("/api/bootstrap").json()["runs"]
        assert sorted(run["workflow"] for run in records) == ["formalize", "solve"]
        assert {run["title"] for run in records} == {expected_title}
        assert len({run["problem_key"] for run in records}) == 1


def source_with_candidates(web):
    """A finished Solve task with three submitted versions, the second one accepted."""
    engine = Orchestrator(web.store)
    source = engine.create(web.config(), Problem(id="identity", title="Identity", statement=STATEMENT),
                           workflow=Workflow.SOLVE)
    source.iteration = 1
    first, accepted, latest = (
        engine._candidate(source, CandidateInput(claim=STATEMENT, proof=proof, scope=scope,
                                                 remaining_obligations=obligations))
        for proof, scope, obligations in (
            ("A first, incomplete argument.", "PARTIAL", ["The inductive step"]),
            ("By the defining equation of addition.", "COMPLETE", []),
            ("A later variant nobody reviewed.", "COMPLETE", []),
        )
    )
    accepted.level = Level.TEAM_ACCEPTED
    source.native.solve_team.campaign.accepted_candidate_id = accepted.id
    engine._finish(source, "Scripted source, not a mathematical result")
    return source, first, accepted, latest


def test_http_formalize_freezes_the_accepted_or_the_requested_candidate(web, monkeypatch):
    source, first, accepted, latest = source_with_candidates(web)
    saved = json_text(web.store.load(source.id))
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        assert client.get(f"/api/runs/{source.id}").json()["can_formalize"] is True
        response = client.post("/api/runs", json={"workflow": "formalize", "from_run": source.id})
        assert response.status_code == 202, response.text
        created = response.json()
        assert created["workflow"] == "formalize" and created["source_run_id"] == source.id
        assert created["problem_id"] == "identity" and created["candidate_count"] == 0
        frozen = client.get(f"/api/runs/{created['id']}").json()["formal_source"]
        # Not simply the newest version: the one the Solve team accepted.
        assert (frozen["candidate_id"], frozen["candidate_sha256"]) == (accepted.id, accepted.sha256)
        assert frozen["source_level"] == "TEAM_ACCEPTED" and frozen["proof"] == accepted.proof
        response = client.post("/api/runs", json={
            "workflow": "formalize", "from_run": source.id, "candidate_id": first.id})
        assert response.status_code == 202, response.text
        chosen = client.get(f"/api/runs/{response.json()['id']}").json()["formal_source"]
        assert (chosen["candidate_id"], chosen["proof"]) == (first.id, first.proof)
        # An explicit choice is formalized as it stands, with its own level and open obligations.
        assert chosen["source_level"] == "CLAIMED"
        assert chosen["remaining_obligations"] == ["The inductive step"]
        response = client.post("/api/runs", json={
            "workflow": "formalize", "from_run": source.id, "candidate_id": "candidate-000000000000"})
        assert response.status_code == 400 and "not part of this Solve task" in response.json()["error"]
    runs = web.store.list_runs()
    assert sorted(run.workflow for run in runs) == ["formalize", "formalize", "solve"]
    assert [args[1] for args in launched] == ["drive", "drive"] and len(launched) == 2
    formalizations = [run for run in runs if run.workflow == Workflow.FORMALIZE]
    assert all(run.candidates == [] and run.problem == source.problem for run in formalizations)
    assert all(run.config["formalize"]["agent_slots"][0]["agent"] == AGENT for run in formalizations)
    assert json_text(web.store.load(source.id)) == saved


@pytest.mark.parametrize("source,workflow,reason", [
    ("find", "formalize", "starts from a Solve task"),
    ("formalize", "formalize", "starts from a Solve task"),
    ("empty", "formalize", "no candidate proof to formalize"),
    ("find", "organize", "at least one result"),
    ("empty", "organize", "at least one result"),
    ("unknown", "formalize", "Unknown run"),
    ("unknown", "organize", "Unknown run"),
])
def test_http_follow_up_tasks_require_a_source_with_a_submitted_result(web, monkeypatch, source, workflow, reason):
    engine = Orchestrator(web.store)
    problem = Problem(id="identity", title="Identity", statement=STATEMENT)
    run_id = "run-000000000000"
    if source == "find":
        run_id = engine.create(web.config(), workflow=Workflow.FIND).id
    elif source != "unknown":
        run_id = engine.create(web.config(), problem, workflow=Workflow(
            "solve" if source == "empty" else source)).id
    saved = {run.id: json_text(run) for run in web.store.list_runs()}
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: pytest.fail("Must not launch"))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json={"workflow": workflow, "from_run": run_id},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400, response.text
        assert reason in response.json()["error"]
        if source != "unknown":
            summary = client.get(f"/api/runs/{run_id}").json()
            assert summary["can_formalize"] is False and summary["can_organize"] is False
    assert {run.id: json_text(run) for run in web.store.list_runs()} == saved


def test_typed_statement_is_kept_only_when_its_task_is_accepted(web, monkeypatch):
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: None)
    with serving(web, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        for workflow in ("solve", "formalize"):
            refused = client.post("/api/runs", json={
                "workflow": workflow, "statement": "Typed.", "team": {"agents": ["nobody"]}})
            assert refused.status_code == 400 and "Unknown agent" in refused.json()["error"]
        assert web.store.list_problems() == [] and web.store.list_runs() == []
        for workflow in ("solve", "formalize"):
            accepted = client.post("/api/runs", json={"workflow": workflow, "statement": "Typed."})
            assert accepted.status_code == 202, accepted.text
        saved, = web.store.list_problems()
        assert saved.statement == "Typed." and {run.problem.id for run in web.store.list_runs()} == {saved.id}
    result = CliRunner().invoke(app, ["--root", str(web.store.root), "solve", "--prompt", "Typed in a terminal.",
                                      "--agents", "nobody"])
    assert result.exit_code == 2 and "Unknown agent" in result.output
    assert [item.id for item in web.store.list_problems()] == [saved.id]


def test_an_interrupted_solve_feeds_nothing_until_it_is_stopped(web, monkeypatch):
    source, *_ = source_with_candidates(web)
    source.active_since = "2026-01-01T00:00:00+00:00"  # A worker died mid-turn; nothing is running now.
    web.store.save(source, "fixture_interrupted")
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: pytest.fail("Must not launch"))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        summary = client.get(f"/api/runs/{source.id}").json()
        # The page offers exactly what the server would accept.
        assert summary["can_formalize"] is False and summary["can_organize"] is False
        refused = client.post("/api/runs", json={"workflow": "formalize", "from_run": source.id},
                              headers={"X-MathARCS-Token": server.csrf_token})
        assert refused.status_code == 400 and "finish or stop" in refused.json()["error"]


def test_detail_reads_a_history_answer_kept_in_the_run_directory(web):
    run = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND)
    (web.store.run_dir(run.id) / "answer.md").write_text("An answer saved beside the checkpoint.")
    run.native.history.append({"task_id": "task-1", "role": "find", "answer": "answer.md"})
    web.store.save(run, "fixture_root_answer")
    detail = web.detail(run.id)
    assert detail["progress"]["text"] == "An answer saved beside the checkpoint."
    assert detail["activity"]["attempt"] is None


def test_http_formalize_needs_a_checker_and_local_codex_seats(web, monkeypatch):
    source, _, accepted, _ = source_with_candidates(web)
    config = web.config()
    config.formalize.lean.required = True
    document = config.model_dump(mode="json")
    document["agents"].append(chat_agent())  # The pool: the Codex agent, then the API agent.
    write_config(web.store.root, Config.model_validate(document))
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        assert client.get("/api/bootstrap").json()["lean"]["available"] is False
        body = {"workflow": "formalize", "from_run": source.id}
        # Required by default: without a checker on this machine no Formalize task is created.
        refused = client.post("/api/runs", json=body)
        assert refused.status_code == 400 and "Lean check" in refused.json()["error"]
        assert "formalize.lean.required: false" in refused.json()["error"]
        typed = client.post("/api/runs", json={"workflow": "formalize", "statement": "n + 0 = n"})
        assert typed.status_code == 400 and "Lean check" in typed.json()["error"]
        assert len(web.store.list_runs()) == 1 and launched == []
        # A typed statement joins the problem list only once its task was accepted.
        assert web.store.list_problems() == []

        document["formalize"]["lean"]["required"] = False
        write_config(web.store.root, Config.model_validate(document))
        # A formalizer writes and compiles files locally, so a hosted API agent cannot take a seat...
        hosted = client.post("/api/runs", json={**body, "team": {"agents": [AGENT, "api"]}})
        assert hosted.status_code == 400 and "must be Codex agents" in hosted.json()["error"]
        assert len(web.store.list_runs()) == 1 and launched == []
        # ...but it can review the team's work as the dedicated supervisor.
        supervised = client.post("/api/runs", json={
            **body, "team": {"agents": [AGENT, AGENT], "supervisor": "api"}})
        assert supervised.status_code == 202, supervised.text
        team = supervised.json()["settings"]["team"]
        assert [(seat["id"], seat["agent"], seat["mode"]) for seat in team["seats"]] == [
            (AGENT, AGENT, "codex"), (f"{AGENT}-2", AGENT, "codex")]
        assert team["supervisor"] == "api" and team["supervisor_route"]["mode"] == "chat"
        unchecked = supervised.json()["settings"]["lean"]
        assert unchecked["required"] is False and "library_paths" not in unchecked
    run = web.store.load(supervised.json()["id"])
    assert run.formal_source.candidate_id == accepted.id
    assert run.config["formalize"]["supervisor_backend"]["mode"] == "chat"
    assert launched == [(run.id, "drive")]


def test_http_boundaries_reject_cross_site_mutations_and_file_access(web):
    with serving(web, account_status=SIGNED_IN) as (client, server):
        # Headers are a property of the server; page contents are tested with the frontend.
        for path in ("/mark.svg", "/api/instance", "/api/bootstrap"):
            response = client.get(path)
            assert response.status_code == 200
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            assert "script-src 'self'" in response.headers["content-security-policy"]
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["x-frame-options"] == "DENY"
            assert response.headers["cache-control"] == "no-store"
        assert client.get("/mark.svg").headers["content-type"] == "image/svg+xml"
        assert client.post("/api/runs", json={"workflow": "find"}).status_code == 403
        headers = {"X-MathARCS-Token": server.csrf_token}
        for extra in ({"Origin": "https://example.com"}, {"Host": "attacker.example"}):
            response = client.post("/api/runs", json={"workflow": "find"}, headers={**headers, **extra})
            assert response.status_code == 403
        assert client.get("/api/bootstrap", headers={"Host": "attacker.example"}).status_code == 403
        assert client.get("/mark.svg", headers={"Host": "attacker.example"}).status_code == 403
        assert client.get("/mark.svg", headers={"Origin": "https://example.com"}).status_code == 403
        for path in ("/config.yaml", "/.matharcs/state.sqlite3", "/%2e%2e/config.yaml", "/api/runs/../../config.yaml",
                     "/.matharcs/agents.json", "/static/mark.svg", "/api/account"):
            assert client.get(path).status_code == 404
        assert client.post("/api/runs", content=b"x", headers=headers).status_code == 415
        assert client.post("/api/runs", content=b"{" * 1_000_001, headers={**headers, "Content-Type": "application/json"}).status_code == 413
        assert client.post("/api/runs", json={"workflow": "solve"}, headers=headers).status_code == 400
        assert client.post("/api/runs", json={"workflow": "verify", "statement": "Claim", "proof": "Proof"},
                           headers=headers).status_code == 400
        assert client.post("/api/account/login", json={}, headers=headers).status_code == 404
        assert web.store.list_runs() == []
        assert web.store.list_problems() == []


@pytest.mark.parametrize("payload", [
    {"workflow": "find", "statement": "Unexpected problem"},
    {"workflow": "find", "count": 0},
    {"workflow": "find", "source": "file:///etc/passwd"},
    {"workflow": "find", "source": "https://"},
    {"workflow": "find", "source": "https://user:password@example.org/problems"},
    {"workflow": "solve", "statement": "   "},
    {"workflow": "solve", "statement": "A", "problem_id": "b"},
    {"workflow": "formalize", "statement": "   ", "proof": "A proof of nothing"},
    {"workflow": "formalize", "from_run": "../secret"},
    {"workflow": "organize", "from_run": "run-000000000001/../../secret"},
    {"workflow": "find", "options": {"budget_minutes": float("inf")}},
    {"workflow": "find", "options": {"api_key": "must not be accepted"}},
    {"workflow": "find", "instructions": "x" * 30001},
    # Removed workflows and the old per-request connection overrides are refused, not ignored.
    {"workflow": "verify", "statement": "Claim", "proof": "Proof"},
    {"workflow": "pipeline", "statement": "Claim"},
    {"workflow": "solve", "statement": "A", "options": {"backend": "chat"}},
    {"workflow": "solve", "statement": "A", "options": {"provider": "chat", "model": "m"}},
    {"workflow": "solve", "statement": "A", "options": {"codex_auth": "api_key"}},
    {"workflow": "solve", "statement": "A", "options": {"use_agent_slots": True}},
    {"workflow": "solve", "statement": "A", "backend": {"mode": "chat"}},
    {"workflow": "solve", "statement": "A", "model": ""},
    {"workflow": "solve", "statement": "A", "reasoning_effort": "x" * 51},
])
def test_invalid_browser_inputs_are_rejected(payload):
    with pytest.raises(ValueError):
        StartRequest.model_validate(payload)


SOURCE, CANDIDATE = "run-000000000001", "candidate-000000000001"


@pytest.mark.parametrize("payload", [
    {"workflow": "solve", "statement": "A"},
    {"workflow": "solve", "problem_id": "saved", "team": {"agents": [AGENT, AGENT]}},
    {"workflow": "solve", "statement": "A", "team": {"agents": ["a", "b"], "supervisor": "c"},
     "model": "m", "reasoning_effort": "high", "instructions": "Prefer induction",
     "options": {"budget_minutes": 30, "max_iterations": 12, "max_groups": 2, "full_budget": True,
                 "adaptive_coordination": True}},
    {"workflow": "solve", "problem_id": "chosen", "from_discovery": SOURCE,
     "discovery_problem_sha256": "0" * 64},
    {"workflow": "formalize", "from_run": SOURCE},
    {"workflow": "formalize", "from_run": SOURCE, "candidate_id": CANDIDATE,
     "team": {"agents": [AGENT]}},
    {"workflow": "formalize", "statement": "A", "proof": "By definition."},
    {"workflow": "formalize", "problem_id": "saved"},
    {"workflow": "find"},
    {"workflow": "find", "query": "Number theory", "source": "https://example.org/problems",
     "count": 50, "agent": AGENT},
    {"workflow": "organize", "from_run": SOURCE},
    {"workflow": "organize", "from_run": SOURCE, "language": "en", "agent": "writer",
     "instructions": "For a seminar audience"},
])
def test_start_request_accepts_each_workflows_own_inputs(payload):
    request = StartRequest.model_validate(payload)
    assert request.workflow == payload["workflow"]
    assert request.model_dump(exclude_unset=True, mode="json") == payload


@pytest.mark.parametrize("payload,reason", [
    # A team workflow selects seats; an assistant selects one agent.
    ({"workflow": "solve", "statement": "A", "agent": AGENT}, "takes a team"),
    ({"workflow": "formalize", "from_run": SOURCE, "agent": AGENT}, "takes a team"),
    ({"workflow": "find", "team": {"agents": [AGENT]}}, "single assistant"),
    ({"workflow": "organize", "from_run": SOURCE, "team": {"agents": [AGENT]}}, "single assistant"),
    ({"workflow": "solve", "statement": "A", "team": {"agents": []}}, "agents"),
    ({"workflow": "solve", "statement": "A", "team": {"agents": [AGENT] * 33}}, "agents"),
    ({"workflow": "solve", "statement": "A", "team": {"agents": [AGENT], "supervisor": "Not An Id"}},
     "supervisor"),
    ({"workflow": "solve", "statement": "A", "team": {"agents": [AGENT], "backend": {}}}, "backend"),
    ({"workflow": "find", "agent": "../writer"}, "agent"),
    # Inputs of another workflow are refused instead of being ignored.
    ({"workflow": "solve", "statement": "A", "language": "en"}, "only to organize"),
    ({"workflow": "find", "language": "zh"}, "only to organize"),
    ({"workflow": "solve", "statement": "A", "query": "search"}, "only to find"),
    ({"workflow": "organize", "from_run": SOURCE, "source": "https://example.org"}, "only to find"),
    ({"workflow": "find", "from_discovery": SOURCE}, "starts a Solve task"),
    ({"workflow": "solve", "statement": "A", "from_run": SOURCE}, "formalize and organize"),
    ({"workflow": "find", "from_run": SOURCE}, "formalize and organize"),
    ({"workflow": "solve", "statement": "A", "proof": "By definition."}, "only to formalize"),
    ({"workflow": "organize", "from_run": SOURCE, "candidate_id": CANDIDATE}, "only to formalize"),
    ({"workflow": "organize", "from_run": SOURCE, "proof": "replacement"}, "only to formalize"),
    ({"workflow": "find", "problem_id": "saved"}, "not a problem"),
    # Exactly one source of the problem.
    ({"workflow": "solve"}, "saved problem or enter"),
    ({"workflow": "formalize"}, "Solve run, a saved problem"),
    ({"workflow": "formalize", "proof": "A proof without a statement"}, "Solve run, a saved problem"),
    ({"workflow": "formalize", "statement": "A", "problem_id": "saved"}, "Solve run, a saved problem"),
    ({"workflow": "formalize", "from_run": SOURCE, "statement": "A"}, "not both"),
    ({"workflow": "formalize", "from_run": SOURCE, "problem_id": "saved"}, "not both"),
    ({"workflow": "formalize", "from_run": SOURCE, "proof": "By definition."}, "not both"),
    ({"workflow": "formalize", "statement": "A", "candidate_id": CANDIDATE}, "belongs to a source run"),
    ({"workflow": "formalize", "from_run": SOURCE, "candidate_id": "candidate-1"}, "candidate_id"),
    ({"workflow": "organize"}, "run to write up"),
    ({"workflow": "organize", "from_run": SOURCE, "statement": "A"}, "run to write up"),
    ({"workflow": "organize", "from_run": SOURCE, "problem_id": "saved"}, "run to write up"),
    ({"workflow": "organize", "from_run": SOURCE, "language": "fr"}, "language"),
    ({"workflow": "find", "count": 51}, "count"),
    ({"workflow": "solve", "statement": "A", "options": {"max_groups": 0}}, "max_groups"),
    ({"workflow": "solve", "statement": "A", "options": {"max_groups": 33}}, "max_groups"),
    ({"workflow": "solve", "statement": "A", "options": {"max_iterations": 0}}, "max_iterations"),
    ({"workflow": "solve", "statement": "A", "options": {"full_budget": "yes"}}, "full_budget"),
    ({"workflow": "solve", "statement": "A", "options": {"adaptive_coordination": 1}},
     "adaptive_coordination"),
])
def test_start_request_refuses_inputs_of_another_workflow(payload, reason):
    with pytest.raises(ValueError, match=reason):
        StartRequest.model_validate(payload)


@pytest.mark.parametrize("workflow,options,reason", [
    ("find", {"max_groups": 2}, "team workflows"),
    ("find", {"adaptive_coordination": True}, "team workflows"),
    ("find", {"full_budget": True}, "team workflows"),
    ("organize", {"full_budget": False}, "team workflows"),
    ("formalize", {"full_budget": True}, "only to Solve"),
])
def test_team_only_limits_are_refused_before_any_input_is_saved(web, monkeypatch, workflow, options, reason):
    source = solved_run(web)
    known = {(run.id, run.revision) for run in web.store.list_runs()}
    problems = [problem.id for problem in web.store.list_problems()]
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **kw: pytest.fail("Invalid request launched"))
    body = {"workflow": workflow, "options": options}
    if workflow in {"formalize", "organize"}:
        body["from_run"] = source.id
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json=body, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400
        assert reason in response.json()["error"]
    assert {(run.id, run.revision) for run in web.store.list_runs()} == known
    assert [problem.id for problem in web.store.list_problems()] == problems


def test_pasted_proof_and_candidate_integrity(web, monkeypatch):
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    created = web.start(StartRequest(workflow="formalize", statement="n + 0 = n", proof="By identity."))
    pasted = web.detail(created["id"])
    assert pasted["problem"]["statement"] == "n + 0 = n"
    assert pasted["formal_source"]["claim"] == "n + 0 = n"
    assert pasted["formal_source"]["proof"] == "By identity."
    assert pasted["formal_source"]["candidate_sha256"] == digest("n + 0 = n\nBy identity.")
    # A proof typed by the user has no Solve task behind it and no reviewed level.
    assert pasted["formal_source"]["source_run_id"] is None and pasted["source_run_id"] is None
    assert pasted["formal_source"]["source_level"] == "CLAIMED"
    assert pasted["candidates"] == [] and launched == [(created["id"], "drive")]
    bare = web.detail(web.start(StartRequest(workflow="formalize", statement="n + 0 = n", proof=" \n"))["id"])
    assert bare["formal_source"] is None and bare["problem_id"] == pasted["problem_id"]

    source = solved_run(web)
    path = web.store.run_dir(source.id) / "candidates" / f"{source.candidates[0].id}.json"
    data = json.loads(path.read_text())
    data["assumptions"] = ["Tampered assumption"]
    path.write_text(json.dumps(data))
    count = len(web.store.list_runs())
    for workflow in ("formalize", "organize"):
        with pytest.raises(ValueError, match="modified"):
            web.start(StartRequest(workflow=workflow, from_run=source.id))
    assert len(web.store.list_runs()) == count and len(launched) == 2


def prompts(web, run, role):
    root = web.store.run_dir(run.id)
    return [(root / Path(entry["answer"]).with_name("prompt.md")).read_text()
            for entry in run.native.history if entry["role"] == role]


@pytest.mark.parametrize("workflow", ["find", "solve", "formalize"])
def test_initial_direction_reaches_first_prompt_without_changing_problem(web, workflow):
    problem = web.store.save_problem(Problem(
        id="fixed-statement", title="An immutable research objective", statement="For every n, n + 0 = n.",
    ))
    before = problem.model_dump()
    instruction = "Provide a complete Lean proof and record the compiler version and axiom check."
    request = {"workflow": workflow, "instructions": f"  {instruction}\n"}
    if workflow == "find":
        request["query"] = "Find a publicly stated problem suitable for formalization."
    else:
        request["problem_id"] = problem.id
        if workflow == "formalize":
            request["proof"] = "Apply the right additive identity."
    created = web.start(StartRequest.model_validate(request))
    completed = finished(web, created["id"])
    assert completed["state"] == "COMPLETED", completed["last_error"]
    run = web.store.load(created["id"])
    first = run.native.history[0]
    if workflow == "find":
        prompt = (web.store.run_dir(run.id) / "tasks" / first["task_id"] / "prompt.md").read_text()
        assert prompts(web, run, "find") == [prompt]
        assert "Additional user direction:\n" + instruction in prompt
    else:
        # The supervisor plans with the direction, and every worker turn receives it too.
        assert first["role"] == "supervision"
        assert f"User direction: {instruction}\n" in prompts(web, run, "supervision")[0]
        research = prompts(web, run, "research")
        assert research and all("Additional user direction:\n" + instruction in text for text in research)
        assert f"Task: {workflow.upper()} the registered" in research[0]
        assert run.problem.model_dump() == before
    assert web.store.load_problem(problem.id).model_dump() == before
    if workflow == "formalize":
        assert run.formal_source.claim == problem.statement
        assert run.formal_source.proof == request["proof"]
        assert (web.store.run_dir(run.id) / "workspace/source-proof/proof.md").read_text() == request["proof"]


@pytest.mark.parametrize("instructions", [None, "", " \n\t "])
def test_blank_initial_direction_does_not_create_steering(web, monkeypatch, instructions):
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: None)
    created = web.start(StartRequest(workflow="find", instructions=instructions))
    assert web.store.load(created["id"]).native.steering is None


def test_a_direction_typed_with_a_new_task_is_saved_with_it(web, monkeypatch):
    """It is part of the task from its first checkpoint, not a later amendment."""
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: None)
    created = web.start(StartRequest(workflow="solve", statement="Prove that 1 + 1 = 2.",
                                     instructions="  Try induction first. \n"))
    run = web.store.load(created["id"])
    assert run.native.steering == "Try induction first." and run.problem.statement == "Prove that 1 + 1 = 2."
    with web.store.connect() as db:
        first = json.loads(db.execute("SELECT data FROM events WHERE run_id=? ORDER BY rowid LIMIT 1",
                                      (created["id"],)).fetchone()[0])
    assert first["event"] == "created"


def test_run_selection_is_temporary_and_resume_preserves_saved_settings(web, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "partial")
    config_before = (web.store.root / "config.yaml").read_bytes()
    created = web.start(StartRequest(
        workflow="solve", statement="A precise question", model="override-model",
        reasoning_effort="max", options={"max_iterations": 3},
    ))
    done = finished(web, created["id"])
    assert done["state"] == "COMPLETED", done["last_error"]
    seat = done["settings"]["team"]["seats"][0]
    assert (seat["model"], seat["reasoning_effort"]) == ("override-model", "max")
    assert done["iteration"] == 3 and len(done["candidates"]) == 1
    assert (web.store.root / "config.yaml").read_bytes() == config_before
    # The pool agent now names another model; the saved task keeps the route it was given.
    (web.store.root / "config.yaml").write_text(
        f"agents:\n  - id: {AGENT}\n    backend:\n      model: changed-model\n")
    web.resume(done["id"], ResumeRequest(message="Check another case", max_iterations=6, budget_minutes=2))
    resumed = finished(web, done["id"])
    assert resumed["state"] == "COMPLETED", resumed["last_error"]
    assert resumed["settings"]["team"]["seats"][0]["model"] == "override-model"
    assert resumed["settings"]["max_iterations"] == 6
    assert resumed["settings"]["budget_minutes"] == 2
    assert resumed["iteration"] == 6
    assert len(resumed["candidates"]) == 2
    # It ended at its call limit again; without more room there is nothing to resume.
    with pytest.raises(ValueError, match="ended at its time or call limit"):
        web.resume(done["id"], ResumeRequest())


def primary_session(service, run_id):
    worker = service.store.load(run_id).native.solve_team.workers.get("primary")
    return worker.session_id if worker else None


def test_live_worker_survives_server_restart_and_stop_preserves_checkpoint(web, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "visible_then_slow")
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post("/api/runs", json={"workflow": "solve", "statement": "A question"}, headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 202
        run_id = response.json()["id"]
        session = wait_for(lambda: primary_session(web, run_id))
    reopened = WebService(web.store.root)
    assert reopened.jobs.running(run_id)
    with pytest.raises(BusyError):
        reopened.jobs.launch(run_id, "resume", config=reopened.store.load(run_id).config)
    with serving(reopened, account_status=SIGNED_IN) as (client, server):
        headers = {"X-MathARCS-Token": server.csrf_token}
        def visible_progress():
            detail = client.get(f"/api/runs/{run_id}").json()
            return detail if "Second complete derivation." in detail["progress"]["text"] else None

        # Messages the agent has already shown are readable while its turn is still running.
        live = wait_for(visible_progress)
        assert "First complete lemma." in live["progress"]["text"]
        assert live["busy"] is True and live["can_formalize"] is False and live["can_organize"] is False
        assert live["state"] == "SOLVING" and live["team"]["supervisor_running"] is False
        assert client.post(f"/api/runs/{run_id}/resume", json={}, headers=headers).status_code == 409
        for workflow in ("formalize", "organize"):
            assert client.post("/api/runs", json={"workflow": workflow, "from_run": run_id},
                               headers=headers).status_code == 409
        assert client.post(f"/api/runs/{run_id}/stop", json={}, headers=headers).status_code == 202
        stopped = finished(reopened, run_id)
        assert stopped["state"] == "CANCELLED"
        # One planning turn by the supervisor, then the interrupted research turn.
        assert stopped["iteration"] == 2
        assert stopped["candidates"] == []
        assert stopped["report"]["text"]
    assert len(reopened.store.list_runs()) == 1
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "complete")
    reopened.resume(run_id, ResumeRequest(message="Continue", max_iterations=8))
    resumed = finished(reopened, run_id)
    assert resumed["state"] == "COMPLETED", resumed["last_error"]
    assert primary_session(reopened, run_id) == session
    assert resumed["outcome"]["accepted"] is True


def chat_agent(identifier="api", **backend):
    return {"id": identifier, "backend": {"mode": "chat", "model": "configured-chat-model", **backend}}


def test_browser_uses_selected_chat_agent_without_provider_or_billing_fallback(web, monkeypatch):
    config = web.config()
    codex = config.model_dump(mode="json")["agents"]  # The workspace's Codex agent, first in the pool.
    write_config(web.store.root, Config.model_validate({
        **config.model_dump(mode="json"),
        "agents": [*codex, chat_agent(chat={"reasoning_mode": "pro"})],
    }))
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda run_id, action, **kw: launched.append(run_id))
    run = web.start(StartRequest(workflow="find", agent="api"))
    saved = web.store.load(run["id"])
    assert saved.mode == "chat"
    assert saved.config["find"]["agent"] == "api"
    assert saved.config["backend"]["model"] == "configured-chat-model"
    assert saved.config["backend"]["chat"]["reasoning_mode"] == "pro"
    # Exactly these display fields: no endpoint, key name or other connection detail.
    assert run["settings"]["team"] == {
        "agent": "api", "mode": "chat", "model": "configured-chat-model", "reasoning_effort": None,
        "reasoning_mode": "pro"}
    assert len(launched) == 1
    # Without a selection the pool's first agent is used: the Codex agent, not the API agent after it.
    first = web.store.load(web.start(StartRequest(workflow="find"))["id"])
    assert first.mode == "codex" and first.config["find"]["agent"] == AGENT
    with pytest.raises(ValueError, match="Unknown agent"):
        web.start(StartRequest(workflow="find", agent="unlisted"))
    # A subscription-only workspace refuses the API agent instead of quietly rerouting the task...
    config.budget.allow_api_billing = False
    write_config(web.store.root, Config.model_validate({
        **config.model_dump(mode="json"), "agents": [*codex, chat_agent()],
    }))
    with pytest.raises(ValueError, match="allow_api_billing"):
        web.start(StartRequest(workflow="find", agent="api"))
    # ...also when the API agent is first in the pool and taken because the task named none.
    write_config(web.store.root, Config.model_validate({
        **config.model_dump(mode="json"), "agents": [chat_agent(), *codex],
    }))
    with pytest.raises(ValueError, match="allow_api_billing.* No agent was named, so this task took api"):
        web.start(StartRequest(workflow="find"))
    assert len(web.store.list_runs()) == len(launched) == 2


@pytest.mark.parametrize("status,message", [
    ({"available": True, "authenticated": False, "account": None}, "sign in with ChatGPT"),
    ({"available": True, "authenticated": False, "account": None,
      "login": {"status": "pending"}}, "sign in with ChatGPT"),
    ({"available": False, "authenticated": False, "account": None}, "Codex CLI is unavailable"),
    ({"available": False, "authenticated": False, "account": None,
      "error": "Codex account request timed out"}, "Codex account request timed out"),
    ({"available": True, "authenticated": False, "account": {"type": "apiKey"}}, "sign in with ChatGPT"),
    ({"available": True, "authenticated": True, "account": {"type": "unknown"}}, "sign in with ChatGPT"),
])
@pytest.mark.parametrize("workflow", ["solve", "find"])
def test_http_auth_preflight_rejects_before_saving_problem_or_run(web, monkeypatch, status, message, workflow):
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    body = {"workflow": "solve", "statement": "An input that must not be persisted yet",
            "instructions": "Request Lean verification after sign-in."}
    if workflow == "find":
        body = {"workflow": "find", "query": "A search that must not start"}
    with serving(web, account_status=status) as (client, server):
        response = client.post("/api/runs", json=body, headers={"X-MathARCS-Token": server.csrf_token})
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert response.json()["error"].startswith(f"Agent {AGENT}: ")
    assert web.store.list_runs() == []
    assert web.store.list_problems() == []
    assert launched == []


@pytest.mark.parametrize("workflow", [Workflow.FIND, Workflow.SOLVE])
def test_http_resume_checks_saved_backend_before_launch(web, monkeypatch, workflow):
    config = web.config()
    problem = Problem(id="saved", title="Saved", statement=STATEMENT) if workflow.team else None
    run = Orchestrator(web.store).create(config, problem, workflow=workflow)
    saved = web.store.load(run.id).model_dump()
    assert saved["mode"] == "codex"
    # The pool agent now runs on the Responses API; the saved task keeps its pinned Codex route.
    config.backend.mode = "chat"
    write_config(web.store.root, pooled(config))
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    with serving(web, account_status={
        "available": True, "authenticated": False, "account": None,
    }) as (client, server):
        response = client.post(f"/api/runs/{run.id}/resume", json={
            "message": "Continue this saved task", "budget_minutes": 2,
        }, headers={"X-MathARCS-Token": server.csrf_token})
    assert response.status_code == 400
    assert "sign in with ChatGPT" in response.json()["error"]
    assert web.store.load(run.id).model_dump() == saved
    assert launched == []


def test_http_chat_start_and_resume_do_not_require_codex_account(web, monkeypatch):
    config = web.config()
    config.backend.mode = "chat"
    write_config(web.store.root, pooled(config))  # The pool's agent is a Responses API agent.
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append((args, kwargs)))
    with serving(web) as (client, server):
        def no_account_access(*args, **kwargs):
            raise AssertionError("Chat tasks must not inspect the Codex login")

        server.agents.account_factory = no_account_access
        headers = {"X-MathARCS-Token": server.csrf_token}
        response = client.post("/api/runs", json={"workflow": "find"}, headers=headers)
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        resumed = client.post(f"/api/runs/{run_id}/resume", json={}, headers=headers)
        assert resumed.status_code == 202, resumed.text
        solving = client.post("/api/runs", json={"workflow": "solve", "statement": "A question"},
                              headers=headers)
        assert solving.status_code == 202, solving.text
        assert not server.agents.accounts
    assert web.store.load(run_id).mode == "chat"
    assert web.store.load(solving.json()["id"]).mode == "chat"
    assert len(launched) == 3


def test_http_selected_agent_and_fresh_status_control_preflight(web, monkeypatch):
    config = web.config()
    subscription = {"id": "subscription", "backend": {
        "mode": "codex", "model": "configured-model", "codex_command": config.backend.codex_command}}
    # The pool's first agent, which a task naming none would take, is a ChatGPT login this task
    # does not select; an API agent follows it.
    idle = {**subscription, "id": "idle"}
    config.backend.mode = "chat"
    document = pooled(config).model_dump(mode="json")
    document["agents"] = [idle, *document["agents"], subscription]
    write_config(web.store.root, Config.model_validate(document))
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append(args))
    status = dict(SIGNED_IN)
    with serving(web, account_status=status) as (client, server):
        headers = {"X-MathARCS-Token": server.csrf_token}
        body = {"workflow": "find", "agent": "subscription"}
        first = client.post("/api/runs", json=body, headers=headers)
        assert first.status_code == 202, first.text
        # The selected agent's own login namespace is checked, not the pool's first agent.
        assert [account.profile for account in server.agents.accounts.values()] == ["subscription"]
        status.update(authenticated=False, account=None)
        second = client.post("/api/runs", json=body, headers=headers)
        assert second.status_code == 400
        # The refusal names the agent whose login is missing, not the pool's first agent.
        assert "Agent subscription: sign in with ChatGPT" in second.json()["error"]
    assert len(web.store.list_runs()) == len(launched) == 1
    assert web.store.load(first.json()["id"]).mode == "codex"


def test_bounded_progress_and_path_escape(web, tmp_path):
    run = Orchestrator(web.store).create(web.config(), Problem(id="test", title="Test", statement="Claim"), workflow=Workflow.SOLVE)
    target = web.store.run_dir(run.id) / "report.md"
    target.write_text("a" * 200)
    assert web.text_artifact(run.id, "report.md", limit=100) == {"text": "a" * 100, "truncated": True}
    target.unlink()
    target.symlink_to(tmp_path / "config.yaml")
    with pytest.raises(ValueError, match="inside"):
        web.detail(run.id)


@pytest.mark.parametrize("saved,expected", [
    ({"progress.md"}, "Current visible research progress"),
    ({"answer.md"}, "Current final research answer"),
    ({"progress.md", "answer.md"}, "Current visible research progress"),
])
def test_pending_source_checks_keep_current_visible_progress(web, saved, expected):
    run = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND)
    root = web.store.run_dir(run.id)
    directory = root / "tasks/task-current/attempt-current"
    directory.mkdir(parents=True)
    if "progress.md" in saved:
        (directory / "progress.md").write_text("Current visible research progress")
    if "answer.md" in saved:
        (directory / "answer.md").write_text("Current final research answer")
    stale = "tasks/task-earlier/attempt-earlier/answer.md"
    (root / stale).parent.mkdir(parents=True)
    (root / stale).write_text("Stale previous milestone")
    run.native.history = [{"answer": stale, "role": "find", "status": "COMPLETED"}]
    run.native.active_attempt = None
    run.native.pending_result = {"directory": "tasks/task-current/attempt-current",
                                 "milestone": {"kind": "selection"}}
    web.store.save(run, "pending_fixture")
    detail = web.detail(run.id)
    assert detail["progress"] == {"text": expected, "truncated": False}
    assert detail["activity"]["attempt"] == "tasks/task-current/attempt-current"
    assert web.store.load(run.id).native.pending_result == run.native.pending_result
    run.native.pending_result = None
    web.store.save(run, "fixture_consumed")
    consumed = web.detail(run.id)
    assert consumed["progress"] == {"text": "Stale previous milestone", "truncated": False}
    assert consumed["activity"]["attempt"] == "tasks/task-earlier/attempt-earlier"


def test_a_finished_task_says_what_it_needs_to_continue(web, monkeypatch):
    """Unfinished work that stopped at a limit needs only a higher limit; an accepted result needs a direction."""
    def solved(backend, calls):
        config = web.config()
        config.budget.max_iterations = calls
        engine = Orchestrator(web.store, backend)
        return engine.drive(engine.create(
            config, Problem(id="identity", title="Identity", statement=STATEMENT), workflow=Workflow.SOLVE).id)

    limited, accepted = solved(TeamBackend(complete=False), 4), solved(TeamBackend(), 10)
    assert limited.state == accepted.state == State.COMPLETED
    launched = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launched.append((args, kwargs)))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        client.headers["X-MathARCS-Token"] = server.csrf_token
        assert client.get(f"/api/runs/{limited.id}").json()["ended_at_limit"] is True
        assert client.get(f"/api/runs/{accepted.id}").json()["ended_at_limit"] is False
        # The same limits leave no room, and say which kind of change would.
        for body in ({}, {"max_iterations": 4}, {"max_groups": 1}):
            refused = client.post(f"/api/runs/{limited.id}/resume", json=body)
            assert refused.status_code == 400 and "ended at its time or call limit" in refused.json()["error"]
        for body in ({}, {"max_iterations": 40, "budget_minutes": 60}):
            refused = client.post(f"/api/runs/{accepted.id}/resume", json=body)
            assert refused.status_code == 400 and "is complete. Add a direction" in refused.json()["error"]
        assert not launched
        assert client.post(f"/api/runs/{limited.id}/resume", json={"max_iterations": 8}).status_code == 202
        assert client.post(f"/api/runs/{accepted.id}/resume",
                           json={"message": "Also the boundary case."}).status_code == 202
    assert [(args, kwargs["message"], kwargs["config"]["budget"]["max_iterations"])
            for args, kwargs in launched] == [((limited.id, "resume"), None, 8),
                                             ((accepted.id, "resume"), "Also the boundary case.", 10)]


@pytest.mark.parametrize("limits", [{}, {"budget_minutes": 30}, {
    "budget_minutes": 30, "max_iterations": 12, "max_groups": 2,
}])
@pytest.mark.parametrize("workflow", [Workflow.SOLVE, Workflow.FORMALIZE])
def test_resume_can_adjust_limits_without_replacing_saved_run_settings(web, monkeypatch, limits, workflow):
    config = web.config()
    config.backend.model = "saved-research-model"
    pooled(config)  # This task's agent uses a model that config.yaml does not name.
    config.formalize.lean.max_object_mb = 128
    config.team(workflow).agents = [AGENT, AGENT]
    run = Orchestrator(web.store).create(
        config, Problem(id="saved", title="Saved", statement=STATEMENT), workflow=workflow)
    saved = web.store.load(run.id).config
    assert saved["backend"]["model"] == "saved-research-model"
    launches = []
    monkeypatch.setattr(web.jobs, "launch", lambda *args, **kwargs: launches.append((args, kwargs)))
    summary = web.resume(run.id, ResumeRequest(message="Retry the check", **limits))
    assert summary["id"] == run.id and len(launches) == 1
    args, kwargs = launches[0]
    assert args == (run.id, "resume")
    queued = kwargs["config"]
    assert queued["budget"] == {**saved["budget"], **{
        key: limits[field] for field, key in (("budget_minutes", "max_wall_time_minutes"),
                                              ("max_iterations", "max_iterations")) if field in limits}}
    assert queued[workflow.value] == {**saved[workflow.value], **{
        key: value for key, value in limits.items() if key == "max_groups"}}
    assert queued["formalize"]["lean"] == saved["formalize"]["lean"]
    assert queued["formalize"]["lean"]["max_object_mb"] == 128
    assert queued["backend"] == saved["backend"]
    assert kwargs["message"] == "Retry the check"
    assert web.store.load(run.id).config == saved  # Applied by the worker, not a partial HTTP write.
    assert len(web.store.list_runs()) == 1


@pytest.mark.parametrize("limits", [
    {"budget_minutes": 0}, {"budget_minutes": -1}, {"max_iterations": 0},
    {"max_groups": 0}, {"max_groups": 33}, {"max_groups": "2"},
    {"full_budget": "true"}, {"adaptive_coordination": 1},
    # Lean check limits belong to the saved configuration; a browser resume cannot change them.
    {"formal_memory_mb": 16384}, {"formal_timeout_seconds": 1800}, {"lean": {"memory_mb": 16384}},
    # Agents, accounts and models of a saved task never change on resume.
    {"model": "another-model"}, {"team": {"agents": [AGENT]}}, {"agent": AGENT},
])
def test_invalid_resume_limits_never_launch_a_worker(web, monkeypatch, limits):
    run = Orchestrator(web.store).create(
        web.config(), Problem(id="saved", title="Saved", statement=STATEMENT), workflow=Workflow.SOLVE)
    saved = web.store.load(run.id).model_dump()
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **k: pytest.fail("Must reject invalid limits"))
    with serving(web, account_status=SIGNED_IN) as (client, server):
        response = client.post(f"/api/runs/{run.id}/resume", json={"message": "Retry", **limits},
                               headers={"X-MathARCS-Token": server.csrf_token})
        assert response.status_code == 400
    assert len(web.store.list_runs()) == 1
    assert web.store.load(run.id).model_dump() == saved


@pytest.mark.parametrize("limits,reason", [
    ({"max_groups": 2}, "team workflows"),
    ({"adaptive_coordination": True}, "team workflows"),
    ({"full_budget": True}, "team workflows"),
])
def test_team_limits_do_not_apply_when_resuming_an_assistant(web, monkeypatch, limits, reason):
    run = Orchestrator(web.store).create(web.config(), workflow=Workflow.FIND)
    monkeypatch.setattr(web.jobs, "launch", lambda *a, **k: pytest.fail("Must reject team limits"))
    with pytest.raises(ValueError, match=reason):
        web.resume(run.id, ResumeRequest(message="Continue", **limits))


def test_serve_cli_passes_workspace_and_port(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("matharcs.web.server.serve", lambda *args: calls.append(args))
    result = CliRunner().invoke(app, ["--root", str(tmp_path), "serve", "--port", "9001", "--open"])
    assert result.exit_code == 0, result.output
    assert calls == [(tmp_path, None, 9001, True, False, False)]
