"""The Codex CLI transport against a scripted executable: setup, isolation, limits and usage."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest
from agents import AGENT, pooled
from fake_app_server import PREAMBLE

from matharcs.config import BackendConfig, Config
from matharcs.models import State, Workflow
from matharcs.providers.base import BackendStatus, CodexCLIError, WorkBackend, resolve_codex
from matharcs.providers.codex import NativeWorkBackend, provider_error
from matharcs.providers.probe import probe
from matharcs.runtime.orchestrator import Orchestrator

FAKE = r"""
import json, os, sys, time, uuid
from pathlib import Path
args = sys.argv[1:]
if os.environ.get('MATHARCS_FAKE_ENV_LOG'):
    with Path(os.environ['MATHARCS_FAKE_ENV_LOG']).open('a') as stream:
        stream.write(json.dumps({'args':args, 'home':os.environ.get('CODEX_HOME'),
            'sqlite':os.environ.get('CODEX_SQLITE_HOME'),
            'api_key_present':'OPENAI_API_KEY' in os.environ}) + '\n')
behavior = os.environ.get('MATHARCS_FAKE_BEHAVIOR', 'ok')
if args == ['--version']:
    if behavior == 'slow_version':
        time.sleep(20)
    print('codex-cli fake-for-tests')
elif args[-2:] == ['login', 'status']:
    if behavior == 'slow_login':
        time.sleep(20)
    print('Logged in using API key' if behavior == 'api_auth' else 'Logged in using ChatGPT')
    sys.exit(1 if behavior == 'no_login' else 0)
elif '--help' in args:
    print('--json --output-last-message --sandbox resume --listen')
else:
    if behavior == 'slow':
        time.sleep(20)
    if behavior == 'rate':
        print(json.dumps({'type':'turn.failed','error':{'message':'429 usage limit exceeded'}}))
        sys.exit(1)
    if behavior == 'error':
        print(json.dumps({'type':'turn.failed','error':{'message':'connection failed'}}))
        sys.exit(1)
    if behavior == 'refused':
        # The shape Codex really emits: the provider's JSON reply, as a string, twice.
        reply = json.dumps({'type':'error','status':400,'error':{'type':'invalid_request_error','param':None,
            'message':'This organization cannot be used for Codex usage.','code':'byok_restricted'}})
        print(json.dumps({'type':'thread.started','thread_id':str(uuid.uuid4())}), flush=True)
        print(json.dumps({'type':'error','message':reply}))
        print(json.dumps({'type':'turn.failed','error':{'message':reply}}))
        sys.exit(1)
    prompt = sys.stdin.read()
    fields = dict(line.split(': ', 1) for line in prompt.splitlines()
                  if line.startswith(('run_id: ', 'task_id: ')))
    # One persistent session; its record carries the cumulative token counters, as Codex's does.
    session = args[-2] if 'resume' in args else os.environ.get('MATHARCS_FAKE_THREAD_ID') or str(uuid.uuid4())
    record = Path(os.environ['CODEX_HOME']) / 'sessions' / (session + '.jsonl')
    record.parent.mkdir(parents=True, exist_ok=True)
    total = (json.loads(record.read_text().splitlines()[-1])['payload']['info']['total_token_usage']
             if record.exists() else {'input_tokens':0,'output_tokens':0,'cached_input_tokens':0})
    print(json.dumps({'type':'thread.started','thread_id':session}), flush=True)
    if behavior == 'spend_then_slow':
        # Codex reports the thread's running total as it goes; then the turn is cut short.
        total = {key: total[key] + value for key, value in
                 {'input_tokens':17,'output_tokens':5,'cached_input_tokens':3}.items()}
        with record.open('a') as stream:
            stream.write(json.dumps({'type':'event_msg','payload':{'type':'token_count',
                         'info':{'total_token_usage':total}}}) + '\n')
        print(json.dumps({'type':'matharcs.token_usage','usage':total}), flush=True)
        time.sleep(20)
    milestone = Path.cwd() / 'submissions' / (fields.get('task_id', 'task') + '.json')
    milestone.parent.mkdir(exist_ok=True)
    milestone.write_text(json.dumps(dict(fields, kind='progress', summary='A visible mathematical observation.')))
    Path(args[args.index('--output-last-message') + 1]).write_text('A visible mathematical observation.\n')
    event = {'type':'turn.completed'}
    if behavior != 'no_usage':
        total = {key: total[key] + value for key, value in
                 {'input_tokens':17,'output_tokens':5,'cached_input_tokens':3}.items()}
        event['usage'] = total
    with record.open('a') as stream:
        stream.write(json.dumps({'type':'event_msg','payload':{'type':'token_count',
                     'info':{'total_token_usage':total}}}) + '\n')
    print(json.dumps(event), flush=True)
"""


@pytest.fixture
def fake_codex(tmp_path):
    path = tmp_path / "codex"
    path.write_text(f"#!{sys.executable}\n" + PREAMBLE + FAKE)
    path.chmod(0o755)
    return str(path)


def native(command, root):
    return NativeWorkBackend(BackendConfig(codex_command=command), root=root)


def test_codex_invokes_real_process_and_accounts_reported_usage(store, config, fake_codex):
    config.backend.codex_command = fake_codex
    pooled(config)  # The pool agent is a copy of the route; seat the edited one.
    config.budget.max_iterations = 2
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED
    assert run.iteration == 2
    assert run.usage.input_tokens == 34
    assert run.usage.cached_input_tokens == 6
    assert run.usage.output_tokens == 10
    assert run.usage.unknown_calls == 0
    root = store.run_dir(run.id)
    assert len(list(root.glob("tasks/*/attempt-*/command.json"))) == 2
    # Saved turn order is authoritative; file timestamps are not.
    command, continued = (json.loads((root / turn["answer"]).with_name("command.json").read_text())
                          for turn in run.native.history)
    assert 'forced_login_method="chatgpt"' in command
    assert "features.shell_tool=true" in command and 'sandbox_mode="workspace-write"' in command
    assert "--dangerously-bypass-approvals-and-sandbox" not in command
    assert "app-server" in command and command == continued
    # The second turn continues the first one's conversation instead of starting another.
    opened = [json.loads((root / turn["answer"]).with_name("thread.json").read_text())
              for turn in run.native.history]
    assert [item["method"] for item in opened] == ["thread/start", "thread/resume"]
    assert opened[1]["thread_id"] == opened[0]["thread_id"] == run.native.solver_session_id


@pytest.mark.parametrize("behavior", ["api_auth", "no_login"])
def test_work_requires_chatgpt_login(fake_codex, tmp_path, monkeypatch, behavior):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", behavior)
    backend = WorkBackend(BackendConfig(codex_command=fake_codex), root=tmp_path)
    with pytest.raises(ValueError, match="not signed in with ChatGPT") as refused:
        backend.check()
    # No namespace: the workspace's original login, and how an agent adopts it; never the normal login.
    assert ".matharcs/codex-home" in str(refused.value) and "--account default" in str(refused.value)
    named = WorkBackend(BackendConfig(codex_command=fake_codex, codex_identity="lab"), root=tmp_path)
    with pytest.raises(ValueError, match="not signed in with ChatGPT") as refused:
        named.check()
    assert "matharcs agents login <agent-id>" in str(refused.value) and "codex-home" not in str(refused.value)
    # The literal `default` an earlier version pinned: that directory, which no pool agent reaches.
    former = WorkBackend(BackendConfig(codex_command=fake_codex, codex_identity="default"), root=tmp_path)
    with pytest.raises(ValueError, match="not signed in with ChatGPT") as refused:
        former.check()
    assert ".matharcs/codex-accounts/default" in str(refused.value)
    assert "no pool agent can sign it in again" in str(refused.value) and "agents login" not in str(refused.value)


def test_work_missing_installation_has_clear_error(tmp_path):
    backend = native("/missing/codex", tmp_path)
    result = backend.invoke_native("prompt", tmp_path / "attempt", tmp_path / "workspace", 2)
    assert result.status == BackendStatus.UNSUPPORTED
    assert not result.invoked
    assert "No working Codex CLI found" in result.error and "/missing/codex" not in result.error
    assert not (tmp_path / "attempt").exists()


def test_the_lookup_stops_at_the_test_guard_before_any_installed_codex(codex_guard):
    # The lookup skips a broken `codex` on PATH; the guard must end it, so no test can reach a
    # real Codex CLI installed further along PATH.
    guard = str(codex_guard / "codex")
    assert resolve_codex("codex") == guard
    assert subprocess.run([guard, "login"], capture_output=True).returncode == 97


def test_codex_lookup_uses_child_path(fake_codex, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "unrelated"))
    env = {**os.environ, "PATH": str(tmp_path)}
    assert resolve_codex("codex", env=env) == fake_codex


def test_codex_lookup_skips_broken_platform_launcher(fake_codex, tmp_path):
    shim_dir = tmp_path / "windows-npm"
    shim_dir.mkdir()
    shim = shim_dir / "codex"
    shim.write_text(f"#!{sys.executable}\nimport sys\n"
                    "sys.stderr.write('Missing optional dependency @openai/codex-linux-x64')\n"
                    "sys.exit(1)\n")
    shim.chmod(0o755)
    env = {**os.environ, "PATH": os.pathsep.join([str(shim_dir), str(tmp_path)])}
    assert resolve_codex("codex", env=env) == fake_codex
    # An explicit executable remains authoritative, even when PATH has a working alternative.
    with pytest.raises(CodexCLIError) as caught:
        resolve_codex(str(shim), env=env)
    assert caught.value.code == "CLI_PLATFORM_DEPENDENCY_MISSING"
    assert str(shim) not in str(caught.value)


def test_rate_limit_preserves_run_without_backend_switch(store, config, fake_codex, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "rate")
    config.backend.codex_command = fake_codex
    pooled(config)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.RATE_LIMITED
    assert run.mode == "codex"
    assert "429" in run.last_error
    assert run.usage.unknown_calls == 1
    assert (store.run_dir(run.id) / "report.md").exists()


def test_failure_is_charged_and_never_retried(store, config, fake_codex, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "error")
    config.backend.codex_command = fake_codex
    pooled(config)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.FAILED
    assert run.iteration == 1
    assert run.usage.unknown_calls == 1
    assert len(list(store.run_dir(run.id).glob("tasks/*/attempt-*/command.json"))) == 1


REFUSAL = "This organization cannot be used for Codex usage. (byok_restricted, HTTP 400)"


def test_provider_refusal_is_reported_once_in_the_providers_own_words(store, config, fake_codex, monkeypatch):
    """Codex wraps the provider's JSON reply in JSON; a reader gets the sentence and its code."""
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "refused")
    config.backend.codex_command = fake_codex
    pooled(config)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.FAILED and run.last_error == REFUSAL
    # The raw events stay on disk for anyone who needs the wrapping.
    events = next(store.run_dir(run.id).glob("tasks/*/attempt-*/codex.events.jsonl")).read_text()
    assert events.count("byok_restricted") == 2
    report = (store.run_dir(run.id) / "report.md").read_text()
    assert report.count("This organization cannot be used") == 1


@pytest.mark.parametrize(("event", "expected"), [
    ({"type": "error", "message": "stream disconnected before completion"},
     "stream disconnected before completion"),
    ({"type": "turn.failed", "error": {"message": "{not json"}}, "{not json"),
    ({"type": "error", "message": json.dumps({"error": {"message": "Rate limit reached",
                                                           "code": "rate_limit_exceeded"}, "status": 429})},
     "Rate limit reached (rate_limit_exceeded, HTTP 429)"),
    ({"type": "error", "message": json.dumps({"detail": "Model not found"})}, "Model not found"),
    ({"type": "error"}, ""),
    ({"type": "error", "message": {"status": "failed", "code": 7}}, ""),
])
def test_provider_error_unwraps_nested_replies(event, expected):
    assert provider_error(event) == expected


def test_connection_test_goes_through_the_agents_real_route(fake_codex, tmp_path, monkeypatch):
    """One minimal request, the same CLI, login directory and options a task would use."""
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("MATHARCS_FAKE_ENV_LOG", str(log))
    settings = BackendConfig(codex_command=fake_codex, model="scripted-model")
    answered = probe(settings, tmp_path, Config())
    assert answered["ok"] is True and answered["error"] is None and answered["model"] == "scripted-model"
    turn = [json.loads(line) for line in log.read_text().splitlines()][-1]
    assert "exec" in turn["args"] and turn["args"][-1] == "-"
    assert turn["home"] == str(tmp_path / ".matharcs" / "codex-home")
    # The scratch workspace is gone; nothing is left in the workspace but the login directory.
    scratch = turn["args"][turn["args"].index("--cd") + 1]
    assert "matharcs-check-" in scratch and not os.path.exists(scratch)
    assert sorted(path.name for path in tmp_path.iterdir() if path.name != "calls.jsonl") == [".matharcs", "codex"]

    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "refused")
    refused = probe(settings, tmp_path, Config())
    assert refused["ok"] is False and refused["error"] == REFUSAL

    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "no_login")
    signed_out = probe(settings, tmp_path, Config())
    assert signed_out["ok"] is False and "not signed in" in signed_out["error"]


def test_missing_usage_stops_requested_token_budget(store, config, fake_codex, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "no_usage")
    config.backend.codex_command = fake_codex
    pooled(config)
    config.budget.max_input_tokens = 100
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED
    assert run.usage.input_tokens is None
    assert run.iteration == 1
    assert "unknown" in run.stop_reason


def test_token_threshold_is_checked_between_calls(store, config, fake_codex):
    config.backend.codex_command = fake_codex
    pooled(config)
    config.budget.max_input_tokens = 20
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED
    assert run.usage.input_tokens == 34  # Per-call output is not known before the call.
    assert run.iteration == 2
    assert "between calls" in run.stop_reason


def test_stop_active_work_kills_child_and_checkpoints(store, config, fake_codex, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "slow")
    config.backend.codex_command = fake_codex
    pooled(config)
    engine = Orchestrator(store)
    run = engine.create(config, workflow=Workflow.FIND)
    thread = threading.Thread(target=engine.drive, args=(run.id,))
    thread.start()
    deadline = time.monotonic() + 10
    while not list(store.run_dir(run.id).glob("tasks/*/attempt-*/command.json")):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    engine.stop(run.id)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert store.load(run.id).state == State.CANCELLED


def test_work_timeout_is_bounded(fake_codex, tmp_path, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "slow")
    backend = native(fake_codex, tmp_path)
    started = time.monotonic()
    result = backend.invoke_native("prompt", tmp_path / "attempt", tmp_path / "workspace", 0.5)
    assert result.status == BackendStatus.INTERRUPTED
    assert time.monotonic() - started < 3


def test_api_credentials_are_not_forwarded(tmp_path, monkeypatch):
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_ACCESS_TOKEN"):
        monkeypatch.setenv(key, "should-not-forward")
    env = WorkBackend(BackendConfig(), root=tmp_path).environment()
    assert not any(
        key in env
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "CODEX_ACCESS_TOKEN")
    )
    assert env.get("PATH") == os.environ.get("PATH")


@pytest.mark.parametrize("behavior", ["slow_version", "slow_login"])
def test_setup_obeys_the_same_wall_time_budget(fake_codex, tmp_path, monkeypatch, behavior):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", behavior)
    backend = native(fake_codex, tmp_path)
    started = time.monotonic()
    result = backend.invoke_native("prompt", tmp_path / "attempt", tmp_path / "workspace", 0.3)
    assert result.status == BackendStatus.INTERRUPTED
    assert not result.invoked
    assert time.monotonic() - started < 2


def test_failed_auth_is_not_cached_as_ready(fake_codex, tmp_path, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "api_auth")
    backend = native(fake_codex, tmp_path)
    for _ in range(2):
        result = backend.invoke_native("prompt", tmp_path / "attempt", tmp_path / "workspace", 20)
        assert result.status == BackendStatus.UNSUPPORTED
        assert not result.invoked
        assert backend.executable is None


def test_resume_keeps_previous_attempt_logs(store, config, fake_codex, monkeypatch):
    config.backend.codex_command = fake_codex
    pooled(config)
    config.budget.max_iterations = 2
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "error")
    engine = Orchestrator(store)
    failed = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    first = next(store.run_dir(failed.id).glob("tasks/*/attempt-*/codex.events.jsonl"))
    contents = first.read_text()
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "ok")
    resumed = engine.resume(failed.id)
    assert resumed.iteration == 2
    assert resumed.state == State.PAUSED
    assert first.read_text() == contents
    assert len(list(store.run_dir(failed.id).glob("tasks/*/attempt-*/codex.events.jsonl"))) == 2


def test_backend_cannot_reuse_stale_answer(fake_codex, tmp_path):
    directory = tmp_path / "attempt"
    directory.mkdir()
    (directory / "answer.md").write_text("A stale answer")
    backend = native(fake_codex, tmp_path)
    result = backend.invoke_native("prompt", directory, tmp_path / "workspace", 20)
    assert result.status == BackendStatus.FAILED
    assert not result.invoked
    assert (directory / "answer.md").read_text() == "A stale answer"
    assert not (directory / "command.json").exists()


def test_checks_and_execution_use_workspace_account(
    store, config, fake_codex, monkeypatch,
):
    local_home = store.root / "local-codex"
    local_home.mkdir()
    sentinel = local_home / "auth.json"
    sentinel.write_text('{"fixture":"local credential must remain untouched"}')
    before = sentinel.read_bytes()
    log = store.root / "child-environments.jsonl"
    monkeypatch.setenv("CODEX_HOME", str(local_home))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(local_home / "db"))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-forward")
    monkeypatch.setenv("MATHARCS_FAKE_ENV_LOG", str(log))
    config.backend.mode = "codex"
    config.backend.codex_command = fake_codex
    pooled(config)
    config.budget.max_iterations = 1
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.iteration == 1
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    isolated_home = store.root / ".matharcs" / "codex-accounts" / AGENT
    assert len(entries) == 4  # version, login status, help, research
    assert all(entry["home"] == str(isolated_home) for entry in entries)
    assert all(not entry["api_key_present"] for entry in entries)
    assert all(entry["sqlite"] != str(local_home / "db") for entry in entries)
    assert ["login" in entry["args"] for entry in entries] == [False, True, False, False]
    assert ["app-server" in entry["args"] for entry in entries] == [False, False, True, False]
    assert ["exec" in entry["args"] for entry in entries] == [False, False, False, True]
    for entry in entries:
        if "login" in entry["args"] or "--output-last-message" in entry["args"]:
            assert 'cli_auth_credentials_store="file"' in entry["args"]
    assert list((isolated_home / "sessions").glob("*.jsonl")) and not (local_home / "sessions").exists()
    assert os.environ["CODEX_HOME"] == str(local_home)
    assert sentinel.read_bytes() == before
