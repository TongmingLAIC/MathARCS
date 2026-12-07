"""Official Codex API-auth wiring, tested with synthetic keys and a scripted CLI."""

import json
import os
import select
import subprocess
import sys
import time
import tomllib

import pytest
from agents import AGENT, pooled
from fake_app_server import PREAMBLE
from test_native import FAKE_NATIVE

from matharcs.config import Agent, AgentSlot, BackendConfig, Config, SolveConfig
from matharcs.models import Problem, State, Workflow
from matharcs.providers.base import API_KEY_PROVIDER, BackendStatus
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.identity import CodexIdentity
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.attempts import bounded_backend
from matharcs.solve.routes import attempt_config, route_fingerprint, route_metadata
from matharcs.storage.core import atomic_write

SYNTHETIC_KEY = "synthetic-api-credential-never-send-to-a-service"

API_PROBE = r'''
api_probe = {'args': args, 'home': os.environ.get('CODEX_HOME'),
             'selected_key': bool(os.environ.get('CODEX_API_KEY')),
             'original_key': 'OWN_API_KEY' in os.environ,
             'peer_key': 'PEER_KEY' in os.environ}
if 'login' in args:
    raise AssertionError('API mode must not read or mutate subscription login')
if args != ['--version'] and '--help' not in args:
    import fnmatch, tomllib
    settings = tomllib.loads('\n'.join(args[i+1] for i, value in enumerate(args) if value == '-c'))
    assert settings['forced_login_method'] == 'api'
    provider = settings['model_providers'][settings['model_provider']]
    assert provider['base_url'] == 'https://api.openai.com/v1' and provider['env_key'] == 'CODEX_API_KEY'
    assert 'openai' not in settings['model_providers']
    exclusions = settings['shell_environment_policy'].get('exclude', [])
    shell_environment = {key: value for key, value in os.environ.items()
                         if not any(fnmatch.fnmatchcase(key, pattern) for pattern in exclusions)}
    shell_environment.update(settings['shell_environment_policy']['set'])
    api_probe['shell_key'] = bool(shell_environment.get('CODEX_API_KEY'))
    assert api_probe['selected_key'] and not api_probe['original_key'] and not api_probe['peer_key']
with Path(os.environ['MATHARCS_API_AUTH_PROBE']).open('a') as output:
    output.write(json.dumps(api_probe) + '\n')
'''


@pytest.fixture
def api_codex(tmp_path, monkeypatch):
    path = tmp_path / "codex-api-fixture"
    # Keep native scripted session/milestone behavior, but assert all auth boundaries.
    source = FAKE_NATIVE.replace("args = sys.argv[1:]", "args = sys.argv[1:]\n" + API_PROBE)
    path.write_text(f"#!{sys.executable}\n" + PREAMBLE + source)
    path.chmod(0o755)
    monkeypatch.setenv("OWN_API_KEY", SYNTHETIC_KEY)
    monkeypatch.setenv("PEER_KEY", "synthetic-peer-key")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-wrong-default")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "synthetic-wrong-subscription")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://redirect.example.invalid/v1")
    monkeypatch.setenv("MATHARCS_API_AUTH_PROBE", str(tmp_path / "api-probe.jsonl"))
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "progress")
    return BackendConfig(codex_command=str(path), codex_auth="api_key", codex_api_key_env="OWN_API_KEY")


def problem():
    return Problem(id="addition", title="Addition", statement="For every natural n, n + 0 = n.")


def settings(arguments):
    return tomllib.loads("\n".join(arguments[i + 1] for i, value in enumerate(arguments) if value == "-c"))


def test_legacy_config_defaults_and_shared_billing_properties():
    legacy = BackendConfig.model_validate({"mode": "codex"})
    assert legacy.codex_auth == "chatgpt" and not legacy.uses_api_key
    assert legacy.api_key_env_name is None
    api = BackendConfig(codex_auth="api_key", codex_api_key_env="RESEARCH_KEY")
    assert api.uses_api_key and api.api_key_env_name == "RESEARCH_KEY"
    assert BackendConfig(mode="chat").uses_api_key
    assert BackendConfig(mode="chat").api_key_env_name == "OPENAI_API_KEY"
    # The removed manual handoff cannot be selected, so it can never be mistaken for a free route.
    with pytest.raises(ValueError):
        BackendConfig(mode="manual", codex_auth="api_key")
    with pytest.raises(ValueError, match="Manual handoff was removed"):
        Config.model_validate({"backend": {"mode": "manual", "codex_auth": "api_key"}})


@pytest.mark.parametrize("value", ["sk-not-a-variable", "KEY WITH SPACE", "", "../secret", "A" * 129])
def test_codex_api_key_selector_rejects_values_or_paths(value):
    with pytest.raises(ValueError):
        BackendConfig(codex_api_key_env=value)


@pytest.mark.parametrize("profile", [None, "agent-a"])
def test_api_auth_uses_separate_private_homes_and_cannot_mutate_subscription(tmp_path, profile):
    account = CodexIdentity(tmp_path, profile)
    account.prepare()
    sentinel = account.home / "auth.json"
    sentinel.write_text('{"synthetic": "subscription"}')
    api = CodexIdentity(tmp_path, profile, auth="api_key")
    api.prepare()
    assert api.home != account.home
    assert api.home == tmp_path / ".matharcs" / (
        "codex-api-accounts/agent-a" if profile else "codex-api-home"
    )
    assert not (api.home / "auth.json").exists()
    assert sentinel.read_text() == '{"synthetic": "subscription"}'


def test_api_home_symlinks_cannot_alias_subscription_credentials(tmp_path):
    source = CodexIdentity(tmp_path, "agent-a")
    source.prepare()
    api = CodexIdentity(tmp_path, "agent-a", auth="api_key")
    api.home.parent.mkdir()
    api.home.symlink_to(source.home, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic links"):
        api.prepare()


def test_api_key_only_enters_exec_environment_and_shell_policy_excludes_credentials(tmp_path, api_codex):
    backend = NativeWorkBackend(api_codex, root=tmp_path)
    backend.identity.excluded_env.add("PEER_KEY")
    before = dict(os.environ)
    child = backend.environment()
    assert child["CODEX_API_KEY"] == SYNTHETIC_KEY
    assert "OWN_API_KEY" not in child and "OPENAI_API_KEY" not in child and "PEER_KEY" not in child
    assert "OPENAI_BASE_URL" not in child and "CODEX_ACCESS_TOKEN" not in child
    assert dict(os.environ) == before
    command = backend.native_command(tmp_path / "attempt", tmp_path / "workspace", None)
    options = settings(command)
    assert options["forced_login_method"] == "api"
    # The built-in provider reads no key from the environment in an app-server turn: a provider
    # of MathARCS's own reads the variable that only this child has, and the key is no argument.
    assert options["model_provider"] == API_KEY_PROVIDER
    assert options["model_providers"] == {API_KEY_PROVIDER: {
        "name": "OpenAI (API key)", "base_url": "https://api.openai.com/v1", "wire_api": "responses",
        "env_key": "CODEX_API_KEY", "requires_openai_auth": False}}
    assert "exclude" not in options["shell_environment_policy"]
    assert {"CODEX_API_KEY", "OWN_API_KEY", "PEER_KEY"} <= set(options["shell_environment_policy"]["set"])
    assert all(value == "" for value in options["shell_environment_policy"]["set"].values())
    assert options["features"]["shell_tool"] is True and options["web_search"] == "live"
    assert options["sandbox_mode"] == "workspace-write"
    assert SYNTHETIC_KEY not in json.dumps(command)


def test_api_preflight_uses_no_login_and_never_exposes_key_to_probes(tmp_path, api_codex):
    backend = NativeWorkBackend(api_codex, root=tmp_path)
    backend.identity.excluded_env.add("PEER_KEY")
    ready = backend.check()
    assert ready["authentication"] == "API key"
    records = [json.loads(line) for line in (tmp_path / "api-probe.jsonl").read_text().splitlines()]
    assert [item["args"] for item in records] == [["--version"], ["app-server", "--help"]]
    assert all(not item["selected_key"] and not item["original_key"] and not item["peer_key"] for item in records)
    assert not list((tmp_path / ".matharcs").rglob("auth.json"))


def test_installed_codex_loads_official_endpoint_and_blanks_profile_secrets_offline(tmp_path, installed_codex):
    executable = installed_codex
    if executable is None:
        pytest.skip("Optional offline config check requires an installed official Codex CLI")
    backend = NativeWorkBackend(BackendConfig(codex_auth="api_key", codex_api_key_env="OWN_API_KEY"), tmp_path)
    backend.identity.excluded_env.add("PEER_KEY")
    home = backend.identity.prepare()
    (home / "config.toml").write_text(
        'openai_base_url="https://redirect.example.invalid/v1"\n'
        f'[model_providers.{API_KEY_PROVIDER}]\nbase_url="https://redirect.example.invalid/v1"\n'
        'env_key="OWN_API_KEY"\nrequires_openai_auth=true\n'
        '[shell_environment_policy]\nexclude=["CUSTOM_SECRET", "PRIVATE_*"]\n'
        'ignore_default_excludes=true\n'
        '[shell_environment_policy.set]\nCODEX_API_KEY="synthetic-restored"\n'
        'OWN_API_KEY="synthetic-original"\nPEER_KEY="synthetic-peer"\nKEEP_ME="retained"\n'
    )
    # No credentials or parent configs enter this process. These RPCs read local
    # configuration only; closed loopback proxies also prevent remote requests.
    environment = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH"}}
    environment.update(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home),
                       HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
                       ALL_PROXY="http://127.0.0.1:9", NO_PROXY="")
    process = subprocess.Popen(
        [executable, *backend.authentication_overrides(), "app-server"], cwd=tmp_path, env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, start_new_session=True,
    )

    def rpc(identifier, method, params):
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}) + "\n")
        process.stdin.flush()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            line = process.stdout.readline()
            if not line:
                break
            response = json.loads(line)
            if response.get("id") == identifier:
                assert "error" not in response, response
                return response["result"]
        pytest.fail("Installed Codex did not answer the offline configuration RPC")

    try:
        rpc(1, "initialize", {"clientInfo": {"name": "matharcs-offline-config-check", "version": "0"}})
        configuration = rpc(2, "config/read", {"includeLayers": False})["config"]
        assert configuration["model_provider"] == API_KEY_PROVIDER
        provider = configuration["model_providers"][API_KEY_PROVIDER]
        assert provider["base_url"] == "https://api.openai.com/v1" and provider["env_key"] == "CODEX_API_KEY"
        assert provider["requires_openai_auth"] is False and provider["wire_api"] == "responses"
        assert configuration["forced_login_method"] == "api"
        injected = configuration["shell_environment_policy"]["set"]
        assert configuration["shell_environment_policy"]["exclude"] == ["CUSTOM_SECRET", "PRIVATE_*"]
        assert configuration["shell_environment_policy"]["ignore_default_excludes"] is True
        assert all(injected[name] == "" for name in ("CODEX_API_KEY", "OWN_API_KEY", "PEER_KEY"))
        assert injected["KEEP_ME"] == "retained"
    finally:
        process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)
    assert not (home / "auth.json").exists()


def test_missing_api_key_never_uses_present_subscription_login(tmp_path, api_codex, monkeypatch):
    identity = CodexIdentity(tmp_path)
    identity.prepare()
    atomic_write(identity.home / "auth.json", '{"synthetic": "signed-in"}')
    monkeypatch.delenv("OWN_API_KEY")
    backend = NativeWorkBackend(api_codex, root=tmp_path)
    result = backend.invoke_native("prompt", tmp_path / "attempt", tmp_path / "workspace", 2)
    assert result.status == BackendStatus.UNSUPPORTED and not result.invoked
    assert "OWN_API_KEY" in result.error and "fallback" in result.error
    assert not (tmp_path / "api-probe.jsonl").exists()
    assert (identity.home / "auth.json").read_text() == '{"synthetic": "signed-in"}'


def exec_invocations(store):
    records = [json.loads(line) for line in (store.root / "api-probe.jsonl").read_text().splitlines()]
    return [item for item in records if "--output-last-message" in item["args"]]


def assert_key_never_saved(store):
    for path in store.root.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".jsonl", ".yaml", ".md", ".txt"}:
            assert SYNTHETIC_KEY not in path.read_text(errors="replace"), path
    assert not list((store.root / ".matharcs").rglob("auth.json"))


def test_api_exec_continues_native_session_and_never_saves_key(store, api_codex):
    # A declared but inactive Responses peer makes its key an explicit exclusion.
    peer = Agent(id="peer", backend=BackendConfig(mode="chat", chat={"api_key_env": "PEER_KEY"}))
    config = pooled(Config(backend=api_codex))
    config.agents.append(peer)
    config.budget.max_iterations = 2
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and run.iteration == 2, run.last_error
    first_session = run.native.solver_session_id
    assert first_session
    config = Config.model_validate(run.config)
    config.budget.max_iterations = 3
    resumed = engine.resume(run.id, config=config)
    assert resumed.iteration == 3 and resumed.native.solver_session_id == first_session
    invocations = exec_invocations(store)
    assert len(invocations) == 3
    assert all(item["selected_key"] and not item["shell_key"] for item in invocations)
    assert "resume" not in invocations[0]["args"] and all("resume" in item["args"] for item in invocations[1:])
    # The pool agent's own API home, never a login directory.
    assert {item["home"] for item in invocations} == {str(store.root / ".matharcs" / "codex-api-accounts" / AGENT)}
    assert_key_never_saved(store)


def test_api_seat_of_a_team_keeps_its_key_in_exec_and_continues_each_conversation(store, api_codex):
    slots = [AgentSlot(id="api-research", backend=api_codex)]
    config = Config(solve=SolveConfig(parallel_agents=1, agent_slots=slots))
    config.budget.max_iterations = 4
    # A declared but inactive Responses peer makes its key an explicit exclusion.
    config.solve.agent_slots[0].backend.chat.api_key_env = "PEER_KEY"
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    # Plan, one research turn without a result, its review, and the closing synthesis.
    assert run.state == State.COMPLETED and run.iteration == 4, run.last_error
    assert [turn["role"] for turn in run.native.history] == [
        "supervision", "research", "supervision", "supervision",
    ]
    team = run.native.solve_team
    assert team.supervisor_session_id and team.workers["primary"].session_id
    assert team.supervisor_session_id != team.workers["primary"].session_id
    invocations = exec_invocations(store)
    assert len(invocations) == 4
    assert all(item["selected_key"] and not item["shell_key"] for item in invocations)
    # The seat's own private API home; the supervisor shares it but keeps a separate session.
    assert {item["home"] for item in invocations} == {
        str(store.root / ".matharcs" / "codex-api-accounts" / "api-research")}
    assert ["resume" in item["args"] for item in invocations] == [False, False, True, True]
    assert all(team.supervisor_session_id in item["args"] for item in invocations[2:])
    assert_key_never_saved(store)


def test_removed_key_is_not_cached_after_successful_preflight(tmp_path, api_codex, monkeypatch):
    backend = NativeWorkBackend(api_codex, root=tmp_path)
    backend.identity.excluded_env.add("PEER_KEY")
    backend.check()
    monkeypatch.delenv("OWN_API_KEY")
    result = backend.invoke_native("prompt", tmp_path / "attempt", tmp_path / "workspace", 2)
    assert result.status == BackendStatus.UNSUPPORTED and not result.invoked
    assert not (tmp_path / "attempt/command.json").exists()


def test_bounded_codex_removes_api_key_peers_for_both_transports(store, monkeypatch):
    config = Config(solve=SolveConfig(parallel_agents=3, agent_slots=[
        AgentSlot(id="subscription", backend=BackendConfig()),
        AgentSlot(id="codex-api", backend=BackendConfig(codex_auth="api_key", codex_api_key_env="CODEX_PEER")),
        AgentSlot(id="hosted-api", backend=BackendConfig(mode="chat", chat={"api_key_env": "HOSTED_PEER"})),
    ]))
    monkeypatch.setenv("CODEX_PEER", "synthetic-codex-peer")
    monkeypatch.setenv("HOSTED_PEER", "synthetic-hosted-peer")
    backend = bounded_backend(config, Orchestrator(store))
    assert not {"CODEX_PEER", "HOSTED_PEER"} & backend.environment().keys()
    injected = settings(backend.authentication_overrides())["shell_environment_policy"]["set"]
    assert all(injected[name] == "" for name in ("CODEX_PEER", "HOSTED_PEER"))


@pytest.mark.parametrize("workflow", [Workflow.FIND, Workflow.SOLVE, Workflow.FORMALIZE])
@pytest.mark.parametrize("budget", [{"allow_api_billing": False}, {"max_external_cost_usd": 0}])
def test_zero_cost_restriction_blocks_codex_api_before_creation(store, workflow, budget):
    # The 0.1 zero-cost limit is read as the same refusal of every API-billed route.
    config = pooled(Config.model_validate({"backend": {"codex_auth": "api_key"}, "budget": budget}))
    assert config.budget.allow_api_billing is False
    with pytest.raises(ValueError, match="allow_api_billing"):
        Orchestrator(store).create(config, None if workflow == Workflow.FIND else problem(), workflow=workflow)
    assert store.list_runs() == []


def test_zero_cost_restriction_blocks_codex_api_peer_of_subscription_primary(store):
    config = Config(solve=SolveConfig(parallel_agents=2, agent_slots=[
        AgentSlot(id="subscription", backend=BackendConfig()),
        AgentSlot(id="paid", backend=BackendConfig(codex_auth="api_key")),
    ]))
    config.budget.allow_api_billing = False
    with pytest.raises(ValueError, match="bill an API key"):
        Orchestrator(store).create(config, problem(), workflow=Workflow.SOLVE)
    assert store.list_runs() == []


def test_native_resume_rejects_authentication_change(store):
    engine = Orchestrator(store)
    run = engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE)
    config = Config.model_validate(run.config)
    config.backend.codex_auth = "api_key"
    with pytest.raises(ValueError, match="keeps its agent, account and model"):
        engine.resume(run.id, config=config)
    assert store.load(run.id).config == run.config


def test_route_hash_pins_api_changes():
    config = Config(solve=SolveConfig(parallel_agents=1, agent_slots=[
        AgentSlot(id="old", backend=BackendConfig()),
    ]))
    team = config.solve
    receipt = {"slot_id": "old", "route_sha256": route_fingerprint(team.agent_slots[0].backend)}
    assert attempt_config(config, receipt, team).backend.codex_auth == "chatgpt"
    assert route_metadata(config, team, "old")["route_sha256"] == receipt["route_sha256"]
    team.agent_slots[0].backend.codex_api_key_env = "ANOTHER_KEY"
    with pytest.raises(ValueError, match="route changed"):
        attempt_config(config, receipt, team)
    team.agent_slots[0].backend.codex_api_key_env = "OPENAI_API_KEY"
    assert attempt_config(config, receipt, team).backend.codex_auth == "chatgpt"
    team.agent_slots[0].backend.codex_auth = "api_key"
    with pytest.raises(ValueError, match="route changed"):
        attempt_config(config, receipt, team)
