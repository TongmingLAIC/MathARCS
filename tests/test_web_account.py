"""Official account protocol exercised with isolated subprocesses, never real logins."""

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError

import pytest
import yaml
from agents import AGENT
from test_web import serving

from matharcs.models import Problem, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.account import (
    AccountRPC,
    AccountTimeoutError,
    CodexAccount,
    public_account,
    public_usage,
)
from matharcs.web.service import WebService

SCRIPT = r'''
import json, os, sys
if '--version' in sys.argv:
    print('codex test')
    raise SystemExit
state_path = os.path.join(os.environ['CODEX_HOME'], 'auth.json')
with open(os.environ['ACCOUNT_TEST_LOG'] + '.process', 'w') as saved:
    json.dump({'argv': sys.argv, 'environment': {
        key: os.environ.get(key) for key in (
            'CODEX_HOME', 'CODEX_SQLITE_HOME', 'OPENAI_API_KEY', 'CODEX_API_KEY',
            'CODEX_AUTH_TOKEN', 'OPENAI_BASE_URL',
            'HTTPS_PROXY', 'https_proxy', 'NO_PROXY',
        )}}, saved)
if os.path.exists(state_path):
    with open(state_path) as saved:
        authenticated = json.load(saved)
else:
    authenticated = os.environ.get('ACCOUNT_TEST_SIGNED_IN') == '1'
pending = False
def emit(message):
    print(json.dumps(message), flush=True)
def save_account():
    with open(state_path, 'w') as saved:
        json.dump(authenticated, saved)
for line in sys.stdin:
    message = json.loads(line)
    if 'id' not in message:
        continue
    method = message['method']
    result = {}
    with open(os.environ['ACCOUNT_TEST_LOG'], 'a') as log:
        log.write(method + '\n')
    if method == 'account/read':
        if pending and os.environ.get('ACCOUNT_TEST_COMPLETE'):
            success = os.environ['ACCOUNT_TEST_COMPLETE'] == 'success'
            emit({'method': 'account/login/completed', 'params': {
                'loginId': 'sample-login', 'success': success, 'error': 'private-server-error'}})
            authenticated, pending = success, False
            save_account()
        result = {'account': {'type': 'chatgpt', 'email': 'sample@example.com',
                  'planType': 'pro', 'access_token': 'test-secret-token'} if authenticated else None}
    elif method == 'account/login/start':
        if os.environ.get('ACCOUNT_TEST_ERROR'):
            emit({'id': message['id'], 'error': {'message': 'test-secret-token'}})
            continue
        pending = True
        result = {'type': 'chatgptDeviceCode', 'loginId': 'sample-login',
                  'verificationUrl': os.environ.get('ACCOUNT_TEST_URL', 'https://auth.openai.com/codex/device'),
                  'userCode': 'TEST-CODE', 'access_token': 'test-secret-token'}
    elif method == 'account/login/cancel':
        pending = False
    elif method == 'account/rateLimits/read':
        with open(os.environ['ACCOUNT_TEST_LOG'] + '.usage', 'a') as saved:
            saved.write(json.dumps(message.get('params')) + '\n')
        if os.environ.get('ACCOUNT_TEST_USAGE_HANG'):
            continue
        if os.environ.get('ACCOUNT_TEST_USAGE_ERROR'):
            emit({'id': message['id'], 'error': {
                'code': int(os.environ['ACCOUNT_TEST_USAGE_ERROR']), 'message': 'test-secret-token'}})
            continue
        result = json.loads(os.environ.get('ACCOUNT_TEST_USAGE', '{}'))
    elif method == 'account/logout':
        if os.environ.get('ACCOUNT_TEST_LOGOUT_ERROR'):
            emit({'id': message['id'], 'error': {'message': 'private-logout-token'}})
            continue
        authenticated = False
        save_account()
    emit({'id': message['id'], 'result': result})
'''


@pytest.fixture
def account(tmp_path, monkeypatch):
    executable = tmp_path / "codex-test"
    executable.write_text(f"#!{sys.executable}\n" + SCRIPT)
    executable.chmod(0o755)
    monkeypatch.setenv("ACCOUNT_TEST_LOG", str(tmp_path / "methods.log"))
    manager = CodexAccount(lambda: str(executable), root=tmp_path)
    yield manager
    manager.close()


def calls(tmp_path):
    return (tmp_path / "methods.log").read_text().splitlines()


def test_pending_login_idempotence_and_cancel(account, tmp_path):
    assert not account.status()["authenticated"]
    first = account.start()
    assert first["login"]["user_code"] == "TEST-CODE"
    assert account.start()["login"] == first["login"]
    assert calls(tmp_path).count("account/login/start") == 1
    cancelled = account.cancel()
    assert cancelled["login"] is None and not cancelled["authenticated"]
    assert "account/login/cancel" in calls(tmp_path)
    assert "test-secret-token" not in json.dumps(first)
    assert "sample-login" not in json.dumps(first)


def test_existing_account_not_replaced_and_only_public_fields_returned(account, monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    state = account.start()
    assert state["authenticated"] and state["login"] is None
    assert state["account"] == {"type": "chatgpt", "email": "sample@example.com", "plan_type": "pro"}
    assert "account/login/start" not in calls(tmp_path)
    assert "account/logout" not in calls(tmp_path)
    assert "test-secret-token" not in json.dumps(state)


@pytest.mark.parametrize(("email", "shown"), [
    ("someone@example.com", "someone@example.com"),
    ("not an address", None),
    ("x" * 250 + "@example.com", None),
    (None, None),
])
def test_the_pool_page_shows_the_accounts_own_address_in_full(email, shown):
    # The page answers only this computer; tokens and identifiers still never leave Codex.
    account = {"type": "chatgpt", "email": email, "planType": "plus",
               "accessToken": "secret", "accountId": "acct-1"}
    assert public_account(account) == {"type": "chatgpt", "email": shown, "plan_type": "plus"}


@pytest.mark.parametrize("pending", [False, True])
def test_existing_api_key_account_is_preserved_including_external_sign_in(account, monkeypatch, tmp_path, pending):
    account.start() if pending else account.status()
    rpc_call = account.rpc.call

    def api_key_account(method, params=None, **kwargs):
        if method == "account/read":
            return {"account": {"type": "apiKey", "apiKey": "test-secret-token"}}
        return rpc_call(method, params, **kwargs)

    monkeypatch.setattr(account.rpc, "call", api_key_account)
    state = account.start()
    assert state["available"] and not state["authenticated"]
    assert state["account"]["type"] == "apiKey" and state["login"] is None
    assert calls(tmp_path).count("account/login/start") == int(pending)
    assert calls(tmp_path).count("account/login/cancel") == int(pending)
    assert "account/logout" not in calls(tmp_path)
    assert "test-secret-token" not in json.dumps(state)


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_notifications_clear_code_and_hide_provider_error(account, monkeypatch, outcome):
    monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", outcome)
    assert account.start()["login"]
    state = account.status()
    assert state["login"] is None
    assert state["authenticated"] is (outcome == "success")
    assert bool(state["error"]) is (outcome == "failure")
    assert "private-server-error" not in json.dumps(state)


@pytest.mark.parametrize("url", [
    "http://auth.openai.com/codex/device", "https://auth.openai.com.evil.example/",
    "https://sample:password@auth.openai.com/", "https://chatgpt.com:9999/",
])
def test_rejects_bad_login_url_and_cancels_pending(account, monkeypatch, tmp_path, url):
    monkeypatch.setenv("ACCOUNT_TEST_URL", url)
    state = account.start()
    assert not state["available"] and state["login"] is None
    assert "account/login/cancel" in calls(tmp_path)
    assert account.rpc is None
    assert url not in json.dumps(state)


def test_provider_errors_never_exposed(account, monkeypatch):
    monkeypatch.setenv("ACCOUNT_TEST_ERROR", "1")
    result = account.start()
    assert result["error"]
    assert "test-secret-token" not in json.dumps(result)


def test_expired_login_and_server_shutdown_cancel(account, tmp_path):
    account.start()
    account.pending["deadline"] = time.monotonic() - 1
    assert "expired" in account.status()["error"]
    assert account.pending is None
    account.start()
    process = account.rpc.process
    account.close()
    assert calls(tmp_path).count("account/login/cancel") == 2
    assert process.poll() is not None


def use_account(server, account):
    """Serve every pool agent's login from the scripted RPC fixture."""
    created = []

    def factory(command, *, root, profile, excluded_env=()):
        created.append((profile, root))
        return account

    server.agents.account_factory = factory
    return created


def one_agent(root, *agents):
    """A workspace whose pool is config.yaml's `agent` (its own login), plus any agents given."""
    pool = [{"id": AGENT, "backend": {"mode": "codex"}}, *agents]
    (root / "config.yaml").write_text(yaml.safe_dump({"agents": pool}))


def test_http_account_routes_require_local_origin_and_csrf(tmp_path, account):
    one_agent(tmp_path)
    with serving(WebService(tmp_path)) as (client, server):
        created = use_account(server, account)
        path = f"/api/agents/{AGENT}/account"
        assert client.get(path).json()["available"]
        # A pool agent signs in under its own login namespace.
        assert created == [(AGENT, tmp_path)]
        # `default` is no agent: it names the workspace's original login, which an agent adopts.
        former = client.get("/api/agents/default/account")
        assert former.status_code == 400 and "--account default" in former.json()["error"]
        assert client.post(path + "/login", json={}).status_code == 403
        headers = {"X-MathARCS-Token": server.csrf_token}
        assert client.post(path + "/login", json={}, headers={
            **headers, "Origin": "https://example.com",
        }).status_code == 403
        assert client.post(path + "/login", json={"password": "dummy"}, headers=headers).status_code == 400
        result = client.post(path + "/login", json={}, headers=headers)
        assert result.status_code == 200 and result.json()["login"]
        assert "test-secret-token" not in result.text
        assert result.headers["cache-control"] == "no-store"
        assert client.post(path + "/cancel", json={}, headers=headers).json()["login"] is None
        assert client.post(path + "/logout", json={}, headers=headers).status_code == 400
        # Reads never change an account, and the retired workspace-wide routes are gone.
        assert client.get(path + "/login").status_code == 405
        assert client.post(path, json={}, headers=headers).status_code == 405
        assert client.get("/api/account").status_code == 404
        assert client.post("/api/account/login", json={}, headers=headers).status_code == 404
        assert client.get("/api/agents/unlisted/account").status_code == 400
        assert calls(tmp_path).count("account/login/start") == 1
        assert "account/logout" not in calls(tmp_path)
        assert server.service.store.list_runs() == []
        assert set(created) == {(AGENT, tmp_path)}  # no other login was opened


def test_missing_cli_returns_safe_status(tmp_path):
    account = CodexAccount(lambda: "not-a-codex-executable", root=tmp_path)
    status = account.status()
    assert not status["available"]
    assert status["error_code"] == "CLI_NOT_FOUND"
    assert "device-code" not in status["error"]
    account.close()


@pytest.mark.parametrize("platform_missing", [False, True])
def test_broken_cli_diagnostic_is_safe_and_preserves_credentials(tmp_path, platform_missing):
    executable = tmp_path / "broken-codex"
    message = "private-machine-path private-token-value"
    if platform_missing:
        message += " Missing optional dependency @openai/codex-linux-x64"
    executable.write_text(f"#!{sys.executable}\nimport sys\n"
                          f"sys.stderr.write({message!r})\nsys.exit(1)\n")
    executable.chmod(0o755)
    home = tmp_path / ".matharcs" / "codex-home"
    home.mkdir(parents=True)
    auth = home / "auth.json"
    auth.write_text('{"fixture":"preserve-existing-login"}')
    before = auth.read_bytes()
    account = CodexAccount(lambda: str(executable), root=tmp_path)
    try:
        status = account.status()
        assert not status["available"] and status["login"] is None
        assert status["error_code"] == (
            "CLI_PLATFORM_DEPENDENCY_MISSING" if platform_missing else "CLI_UNAVAILABLE"
        )
        assert "private-" not in json.dumps(status)
        assert str(tmp_path) not in json.dumps(status)
        assert "device-code" not in status["error"]
        assert auth.read_bytes() == before
    finally:
        account.close()


def test_rpc_handles_dead_process_and_strips_api_environment(tmp_path, account, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-unused-key")
    account.status()
    process = account.rpc.process
    process.terminate()
    process.wait(timeout=2)
    assert not account.status()["available"]
    assert account.rpc is None


def test_rpc_timeout_is_bounded(tmp_path, monkeypatch):
    executable = tmp_path / "slow-codex"
    executable.write_text(f"#!{sys.executable}\n" + SCRIPT.replace(
        "method = message['method']", "method = message['method']\n    if method == 'never': continue",
    ))
    executable.chmod(0o755)
    monkeypatch.setenv("ACCOUNT_TEST_LOG", str(tmp_path / "methods.log"))
    rpc = AccountRPC(str(executable), root=tmp_path)
    try:
        with pytest.raises(ValueError, match="timed out"):
            rpc.call("never", timeout=0.05)
    finally:
        rpc.close()


@pytest.mark.parametrize("timeout", [
    AccountTimeoutError(), subprocess.TimeoutExpired("private-program", 1, output="private-token"),
])
def test_account_timeout_explains_service_environment_without_leaking_details(account, monkeypatch, timeout):
    account.status()

    def timed_out(*args, **kwargs):
        raise timeout

    monkeypatch.setattr(account.rpc, "call", timed_out)
    status = account.status()
    assert not status["available"]
    assert status["error_code"] == "ACCOUNT_TIMEOUT"
    assert "network/proxy" in status["error"]
    assert "private-" not in json.dumps(status)
    assert account.rpc is None


def test_saved_proxy_reaches_account_service_without_replacing_login(account, tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    folder = tmp_path / ".matharcs"
    folder.mkdir()
    proxy = "http://proxy.example.invalid:8080"
    (folder / "network.json").write_text(json.dumps({"HTTPS_PROXY": proxy}))
    status = account.status()
    assert status["available"] and status["authenticated"]
    recorded = json.loads((tmp_path / "methods.log.process").read_text())
    assert recorded["environment"]["HTTPS_PROXY"] == proxy
    assert recorded["environment"]["https_proxy"] == proxy
    assert "HTTPS_PROXY" not in os.environ and "https_proxy" not in os.environ
    assert not {"account/logout", "account/login/start"}.intersection(calls(tmp_path))
    assert proxy not in json.dumps(status)


def test_invalid_network_file_has_distinct_safe_account_error(account, tmp_path):
    folder = tmp_path / ".matharcs"
    folder.mkdir()
    (folder / "network.json").write_text('{"OPENAI_API_KEY":"private-secret"}')
    status = account.status()
    assert status["error_code"] == "NETWORK_CONFIG_INVALID"
    assert not status["available"] and account.rpc is None
    assert "private-secret" not in json.dumps(status)
    assert not (tmp_path / "methods.log").exists()


def test_external_cli_sign_in_cancels_our_pending_code(account, tmp_path, monkeypatch):
    assert account.start()["login"]
    rpc_call = account.rpc.call

    def external_account(method, params=None, **kwargs):
        if method == "account/read":
            return {"account": {"type": "chatgpt", "email": "other@example.com", "planType": "plus"}}
        return rpc_call(method, params, **kwargs)

    monkeypatch.setattr(account.rpc, "call", external_account)
    state = account.status()
    assert state["authenticated"] and state["login"] is None
    assert state["account"]["email"] == "other@example.com"
    assert calls(tmp_path).count("account/login/cancel") == 1
    # Refreshing or clicking sign-in again must preserve the externally connected account.
    assert account.start()["authenticated"]
    assert calls(tmp_path).count("account/login/start") == 1
    assert "account/logout" not in calls(tmp_path)


def test_malformed_notification_does_not_break_pending_login(account, tmp_path):
    executable = tmp_path / "codex-test"
    executable.write_text(executable.read_text().replace(
        "if method == 'account/read':",
        "if method == 'account/read':\n        emit({'method': 'account/login/completed', "
        "'params': ['private-malformed-event']})",
    ))
    pending = account.start()["login"]
    state = account.status()
    assert state["available"] and state["login"] == pending
    assert "private-malformed-event" not in json.dumps(state)


def test_cleanup_failure_is_redacted_and_allows_reconnect(account, monkeypatch):
    account.status()
    rpc = account.rpc
    real_close = rpc.close

    def failed_call(*args, **kwargs):
        raise OSError("private-request-details")

    def failed_close():
        real_close()
        raise OSError("private-cleanup-details")

    monkeypatch.setattr(rpc, "call", failed_call)
    monkeypatch.setattr(rpc, "close", failed_close)
    state = account.status()
    assert not state["available"]
    assert "private-" not in json.dumps(state)
    assert account.rpc is None and account.pending is None
    assert rpc.process.poll() is not None
    assert account.status()["available"]


def test_concurrent_tabs_share_one_pending_login(account, tmp_path):
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = list(pool.map(lambda _: account.start(), range(4)))
    assert all(state["login"] == states[0]["login"] for state in states)
    assert states[0]["login"]
    assert calls(tmp_path).count("account/login/start") == 1


def test_switch_logs_out_before_starting_device_login_and_is_idempotent(account, tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    assert account.status()["authenticated"]
    state = account.switch()
    assert not state["authenticated"] and state["account"] is None
    assert state["login"]["user_code"] == "TEST-CODE"
    assert calls(tmp_path).index("account/logout") < calls(tmp_path).index("account/login/start")
    with ThreadPoolExecutor(max_workers=4) as pool:
        states = list(pool.map(lambda _: account.switch(), range(4)))
    assert all(other["login"] == state["login"] for other in states)
    assert calls(tmp_path).count("account/logout") == 1
    assert calls(tmp_path).count("account/login/start") == 1
    assert "test-secret-token" not in json.dumps(states)
    # Cancelling replacement does not silently restore the account that was logged out.
    cancelled = account.cancel()
    assert not cancelled["authenticated"] and cancelled["account"] is None
    assert cancelled["login"] is None


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_switch_completion_removes_device_code(account, monkeypatch, outcome):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", outcome)
    assert account.switch()["login"]
    state = account.status()
    assert state["authenticated"] is (outcome == "success")
    assert bool(state["error"]) is (outcome == "failure")
    assert state["login"] is None
    assert "private-server-error" not in json.dumps(state)


def test_switch_failure_after_logout_does_not_claim_old_account_survives(account, monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_ERROR", "1")
    state = account.switch()
    assert state["error"] and not state["authenticated"]
    assert state["account"] is None and state["login"] is None
    assert calls(tmp_path).index("account/logout") < calls(tmp_path).index("account/login/start")
    assert "test-secret-token" not in json.dumps(state)
    # RPC reconnection must read this workspace's store, never a cached old account.
    assert not account.status()["authenticated"]


def test_logout_failure_does_not_start_replacement_login(account, monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_LOGOUT_ERROR", "1")
    state = account.switch()
    assert state["error"] and state["login"] is None
    assert "account/logout" in calls(tmp_path)
    assert "account/login/start" not in calls(tmp_path)
    assert "private-logout-token" not in json.dumps(state)
    # A rejected logout does not prove the account is gone; a fresh read is authoritative.
    assert account.status()["authenticated"]


def test_logout_cancels_pending_before_clearing_account(account, tmp_path):
    assert account.start()["login"]
    state = account.logout()
    assert state["available"] and not state["authenticated"]
    assert state["account"] is None and state["login"] is None
    assert calls(tmp_path).index("account/login/cancel") < calls(tmp_path).index("account/logout")
    # Repeating logout while signed out is harmless and never starts a sign-in.
    assert not account.logout()["authenticated"]
    assert calls(tmp_path).count("account/login/start") == 1
    assert calls(tmp_path).count("account/login/cancel") == 1


def test_logout_clears_signed_in_account(account, monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    assert account.status()["authenticated"]
    state = account.logout()
    assert state["available"] and not state["authenticated"]
    assert state["account"] is None and state["login"] is None
    assert not account.status()["authenticated"]
    assert "account/logout" in calls(tmp_path)
    assert "account/login/start" not in calls(tmp_path)


@pytest.mark.parametrize("action", ["switch", "logout"])
def test_http_account_changes_require_explicit_strict_confirmation(tmp_path, account, action):
    one_agent(tmp_path)
    with serving(WebService(tmp_path)) as (client, server):
        use_account(server, account)
        path = f"/api/agents/{AGENT}/account/{action}"
        confirmed = {"confirm_account_change": True}
        headers = {"X-MathARCS-Token": server.csrf_token}
        assert client.post(path, json=confirmed).status_code == 403
        assert client.post(path, json=confirmed, headers={
            **headers, "Origin": "https://example.com",
        }).status_code == 403
        for payload in (
            {}, {"confirm_account_change": False}, {"confirm_account_change": "true"},
            {"confirm_account_change": 1}, {"confirm_account_change": None},
            {"confirm_shared_account": True},
            {**confirmed, "password": "must-never-reach-provider"},
        ):
            response = client.post(path, json=payload, headers=headers)
            assert response.status_code == 400, (payload, response.text)
        assert not (tmp_path / "methods.log").exists()
        response = client.post(path, json=confirmed, headers=headers)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "account/logout" in calls(tmp_path)
        assert bool(response.json()["login"]) is (action == "switch")


@pytest.mark.parametrize("action", ["switch", "logout"])
@pytest.mark.parametrize("mode", ["codex", "chat"])
@pytest.mark.parametrize("workflow", [Workflow.FIND, Workflow.SOLVE])
def test_active_codex_workers_block_changes_to_the_login_they_use(tmp_path, account, monkeypatch, action, mode, workflow):
    """The workspace's original login, as the former built-in agent used it: runs pin it with no
    namespace, and an agent that adopts it (codex_identity: default) cannot change it under them."""
    one_agent(tmp_path, {"id": "main", "backend": {"mode": "codex", "codex_identity": "default"}},
              {"id": "api", "backend": {"mode": "chat"}})
    service = WebService(tmp_path)
    seat = "main" if mode == "codex" else "api"
    problem = Problem(id="active", title="Active", statement="A statement") if workflow.team else None
    selection = {"agents": [seat]} if workflow.team else {"agent": seat}
    run = Orchestrator(service.store).create(service.config(), problem, workflow=workflow, **selection)
    assert (run.mode, run.config["backend"]["codex_identity"]) == (mode, None)
    monkeypatch.setattr(service.jobs, "running", lambda run_id: run_id == run.id)
    with serving(service) as (client, server):
        created = use_account(server, account)
        path = "/api/agents/main/account/"
        headers = {"X-MathARCS-Token": server.csrf_token}
        response = client.post(path + action, json={"confirm_account_change": True}, headers=headers)
        if mode == "codex":
            assert response.status_code == 409
            assert not (tmp_path / "methods.log").exists()
            # Signing in or cancelling a pending code never replaces the login a worker uses.
            assert client.post(path + "login", json={}, headers=headers).status_code == 200
            assert "account/logout" not in calls(tmp_path)
            # An agent without a ChatGPT login is told so, never that its login is in use.
            keyed = client.post(f"/api/agents/api/account/{action}", json={"confirm_account_change": True},
                                headers=headers)
            assert keyed.status_code == 400 and "no ChatGPT login" in keyed.json()["error"]
        else:
            assert response.status_code == 200
        # The adopting agent manages the original login itself (.matharcs/codex-home), not a namespace.
        assert created == [(None, tmp_path)]


@pytest.mark.parametrize("task_action", ["start", "resume"])
def test_account_switch_and_task_start_are_serialized(tmp_path, account, monkeypatch, task_action):
    service = WebService(tmp_path)
    switching, release_switch, task_started = threading.Event(), threading.Event(), threading.Event()

    def switch():
        switching.set()
        assert release_switch.wait(timeout=5)
        return {"authenticated": False, "login": None}

    def task(*args, **kwargs):
        task_started.set()
        return {"id": "run-000000000001"}

    monkeypatch.setattr(account, "switch", switch)
    monkeypatch.setattr(service, task_action, task)
    one_agent(tmp_path)
    with serving(service) as (client, server), ThreadPoolExecutor(max_workers=2) as pool:
        use_account(server, account)
        headers = {"X-MathARCS-Token": server.csrf_token}
        request = pool.submit(client.post, f"/api/agents/{AGENT}/account/switch",
                              json={"confirm_account_change": True}, headers=headers)
        try:
            assert switching.wait(timeout=2)
            path = "/api/runs" if task_action == "start" else "/api/runs/run-000000000001/resume"
            payload = {"workflow": "find"} if task_action == "start" else {}
            task_request = pool.submit(client.post, path, json=payload, headers=headers)
            with pytest.raises(TimeoutError):
                task_request.result(timeout=0.15)
            assert not task_started.is_set()
        finally:
            release_switch.set()
        assert request.result(timeout=2).status_code == 200
        assert task_request.result(timeout=2).status_code == 202
        assert task_started.is_set()


def test_account_authentication_is_private_and_survives_restart(account, tmp_path, monkeypatch):
    """The same user may log into the workspace without importing their CLI login."""
    personal = tmp_path / "personal-codex"
    personal.mkdir()
    (personal / "auth.json").write_text('{"tokens": "synthetic-personal-login"}')
    (personal / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    before = {path.name: path.read_bytes() for path in personal.iterdir()}
    monkeypatch.setenv("CODEX_HOME", str(personal))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(personal))
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")
    monkeypatch.setenv("CODEX_API_KEY", "synthetic-codex-key")
    monkeypatch.setenv("CODEX_AUTH_TOKEN", "synthetic-codex-token")
    parent_environment = dict(os.environ)
    monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", "success")

    assert not account.status()["authenticated"]
    assert account.start()["login"]
    assert account.status()["authenticated"]
    isolated_auth = tmp_path / ".matharcs" / "codex-home" / "auth.json"
    assert json.loads(isolated_auth.read_text()) is True
    metadata = json.loads((tmp_path / "methods.log.process").read_text())
    assert metadata["environment"]["CODEX_HOME"] == str(isolated_auth.parent)
    assert metadata["environment"]["CODEX_SQLITE_HOME"].startswith(str(isolated_auth.parent))
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_AUTH_TOKEN"):
        assert metadata["environment"][key] is None
    assert 'cli_auth_credentials_store="file"' in metadata["argv"]

    account.close()
    assert account.status()["authenticated"]
    assert account.switch()["login"]
    assert account.status()["authenticated"]
    assert not account.logout()["authenticated"]
    account.close()
    assert not account.status()["authenticated"]
    assert {path.name: path.read_bytes() for path in personal.iterdir()} == before
    for key in ("CODEX_HOME", "CODEX_SQLITE_HOME", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_AUTH_TOKEN"):
        assert os.environ[key] == parent_environment[key]


def test_separate_workspaces_can_use_same_account_without_sharing_login(account, tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", "success")
    other_root = tmp_path / "other-workspace"
    other = CodexAccount(lambda: str(tmp_path / "codex-test"), root=other_root)
    try:
        assert account.start()["login"]
        first = account.status()
        assert first["authenticated"]
        assert not other.status()["authenticated"]
        assert other.start()["login"]
        second = other.status()
        assert second["authenticated"] and second["account"] == first["account"]
        assert not other.logout()["authenticated"]
        # Reconnect to make sure a fresh subprocess still sees the first workspace's login.
        account.close()
        assert account.status()["authenticated"]
        assert not other.status()["authenticated"]
    finally:
        other.close()


def test_deferred_workspace_is_used_when_first_connecting(tmp_path, monkeypatch):
    root = None
    seen = []

    class FakeRPC:
        notifications = []

        def __init__(self, command, root=None):
            seen.append((command, root))

        def call(self, method, *args, **kwargs):
            return {"account": None}

        def close(self):
            pass

    manager = CodexAccount(lambda: "fake-codex", root=lambda: root, rpc_factory=FakeRPC)
    assert not seen
    root = tmp_path
    try:
        assert manager.status()["available"]
        assert seen == [("fake-codex", tmp_path)]
    finally:
        manager.close()


# The shape of a real `account/rateLimits/read` answer for a Pro login whose weekly window is
# used up (identifiers and the provider's banner replaced by markers that must never be shown).
EXHAUSTED = {"limitId": "codex", "limitName": None, "normalModelSlug": None, "planType": "pro",
             "primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1765400000},
             "secondary": None, "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
             "individualLimit": None, "spendControlReached": False, "rateLimitReachedType": "rate_limit_reached"}
USAGE = {"ordinaryUsageAllowed": False, "rateLimits": EXHAUSTED, "rateLimitsByLimitId": {"codex": EXHAUSTED},
         "rateLimitResetCredits": {"availableCount": 1, "credits": None}, "accountId": "acct-private-id",
         "rateLimitUpsell": {"title": "test-secret-token"}}


def test_usage_is_read_from_a_signed_in_login_and_only_display_fields_return(account, monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_USAGE", json.dumps(USAGE))
    result = account.usage()
    assert result["authenticated"] is True and result["error"] is None
    assert result["account"]["email"] == "sample@example.com"  # the account it was read for
    usage = result["usage"]
    assert (usage["allowed"], usage["resets_available"]) == (False, 1) and isinstance(usage["read_at"], int)
    assert usage["limits"] == [{"id": "codex", "name": None, "model": None, "reached": "rate_limit_reached",
                                "credits": None, "windows": [{"used_percent": 100.0, "minutes": 10080,
                                                              "resets_at": 1765400000}]}]
    assert "acct-private-id" not in json.dumps(result) and "test-secret-token" not in json.dumps(result)
    # The sign-in is checked first; the read skips the separate reset-credit lookup.
    assert calls(tmp_path)[-2:] == ["account/read", "account/rateLimits/read"]
    assert json.loads((tmp_path / "methods.log.usage").read_text()) == {"excludeResetCreditDetails": True}


def test_a_signed_out_login_has_no_usage_to_read(account, tmp_path):
    assert account.usage() == {"authenticated": False, "usage": None, "error": None, "error_code": None}
    assert "account/rateLimits/read" not in calls(tmp_path)


@pytest.mark.parametrize("code, kind", [(-32601, "USAGE_UNSUPPORTED"), (-32603, "USAGE_FAILED")])
def test_usage_errors_say_what_failed_without_the_providers_text(account, monkeypatch, code, kind):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_USAGE_ERROR", str(code))
    result = account.usage()
    assert result["usage"] is None and result["error_code"] == kind and result["error"]
    assert "test-secret-token" not in json.dumps(result)
    assert account.rpc is None  # closed; the next request starts a fresh connection
    monkeypatch.delenv("ACCOUNT_TEST_USAGE_ERROR")
    monkeypatch.setenv("ACCOUNT_TEST_USAGE", json.dumps(USAGE))
    assert account.usage()["usage"]["allowed"] is False


def test_a_usage_read_that_never_answers_is_bounded(account, monkeypatch):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_USAGE_HANG", "1")
    monkeypatch.setattr("matharcs.web.account.USAGE_TIMEOUT", 0.5)
    started = time.monotonic()
    process = (account._connect(), account.rpc.process)[1]
    result = account.usage()
    assert result["error_code"] == "USAGE_TIMEOUT" and result["usage"] is None
    assert time.monotonic() - started < 10
    # The connection that never answered is closed, not left running.
    assert account.rpc is None and process.wait(timeout=5) is not None


def test_a_missing_cli_says_so_when_usage_is_read(tmp_path):
    result = CodexAccount(lambda: "not-a-codex-executable", root=tmp_path).usage()
    assert result["usage"] is None and result["error_code"] == "CLI_NOT_FOUND"


def test_a_usage_read_leaves_a_pending_sign_in_for_the_status_poll_to_finish(account, monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNT_TEST_COMPLETE", "failure")  # the next read of the account ends it
    assert account.start()["login"]
    assert account.usage() == {"authenticated": False, "usage": None, "error": None, "error_code": None}
    assert "account/rateLimits/read" not in calls(tmp_path)
    # The card still learns why the sign-in ended.
    assert account.status()["error"] == "Sign-in was not completed. You can try again."


def test_usage_view_keeps_each_window_and_drops_what_it_cannot_trust():
    free = {"ordinaryUsageAllowed": True, "rateLimitsByLimitId": None, "rateLimits": {
        "limitId": "codex", "primary": {"usedPercent": 0, "windowDurationMins": 43200, "resetsAt": 1767600000},
        "secondary": None, "credits": {"hasCredits": False, "unlimited": False, "balance": None},
        "rateLimitReachedType": None}, "rateLimitResetCredits": {"availableCount": 1, "credits": None}}
    assert public_usage(free) == {"allowed": True, "resets_available": 1, "limits": [{
        "id": "codex", "name": None, "model": None, "reached": None, "credits": None,
        "windows": [{"used_percent": 0.0, "minutes": 43200, "resets_at": 1767600000}]}]}
    # Out-of-range or malformed values are clamped or dropped, never shown as given.
    odd = {"ordinaryUsageAllowed": "yes", "rateLimitResetCredits": {"availableCount": -2}, "rateLimitsByLimitId": {
        "codex": {"limitId": "codex", "limitName": "x" * 101, "normalModelSlug": "gpt\u202e",
                  "primary": {"usedPercent": 140, "windowDurationMins": 10080, "resetsAt": -5},
                  "secondary": {"usedPercent": -3, "windowDurationMins": 300, "resetsAt": 1765000000.7},
                  "credits": {"hasCredits": True, "balance": "12.5"}, "rateLimitReachedType": 7},
        "other": {"primary": {"usedPercent": True}, "secondary": {"usedPercent": float("nan")}},
        "bad": "not a snapshot", **{f"extra-{index}": {"limitId": f"extra-{index}"} for index in range(10)}}}
    view = public_usage(odd)
    assert view["allowed"] is None and view["resets_available"] is None
    first = view["limits"][0]
    assert (first["name"], first["model"], first["reached"], first["credits"]) == (None, None, None, "12.5")
    # Shortest window first: a five-hour window reads before the weekly one.
    assert first["windows"] == [{"used_percent": 0.0, "minutes": 300, "resets_at": 1765000000},
                                {"used_percent": 100.0, "minutes": 10080, "resets_at": None}]
    assert view["limits"][1]["windows"] == [] and len(view["limits"]) == 8  # at most eight, all snapshots
    # Numbers no platform can show as a time or a count are dropped, not passed on or fatal.
    now = time.time()
    huge = {"rateLimitResetCredits": {"availableCount": 10**6}, "rateLimitsByLimitId": {"codex": {
        "primary": {"usedPercent": 10**400, "windowDurationMins": 10080, "resetsAt": 2**63},
        "secondary": {"usedPercent": 5, "windowDurationMins": 10**9, "resetsAt": now + 10 * 365 * 86400}}}}
    view = public_usage(huge)
    assert view["resets_available"] is None and view["limits"][0]["id"] == "codex"  # named by its key
    assert view["limits"][0]["windows"] == [{"used_percent": 5.0, "minutes": None, "resets_at": None}]
    # A map with no snapshot in it leaves the single-bucket view in charge.
    single = {"rateLimitsByLimitId": {"codex": None}, "rateLimits": {
        "limitId": "codex", "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": now + 3600}}}
    assert [window["used_percent"] for window in public_usage(single)["limits"][0]["windows"]] == [40.0]


def test_http_usage_route_reads_only_on_post_with_the_request_token(tmp_path, account, monkeypatch):
    monkeypatch.setenv("ACCOUNT_TEST_SIGNED_IN", "1")
    monkeypatch.setenv("ACCOUNT_TEST_USAGE", json.dumps(USAGE))
    one_agent(tmp_path, {"id": "api", "backend": {"mode": "chat"}})
    with serving(WebService(tmp_path)) as (client, server):
        use_account(server, account)
        path = f"/api/agents/{AGENT}/usage"
        assert client.get(path).status_code == 405  # a read of the page never asks OpenAI
        assert client.post(path, json={}).status_code == 403
        headers = {"X-MathARCS-Token": server.csrf_token}
        assert client.post(path, json={"refresh": True}, headers=headers).status_code == 400
        answer = client.post(path, json={}, headers=headers)
        assert answer.status_code == 200 and answer.json()["usage"]["allowed"] is False
        assert "acct-private-id" not in answer.text and "test-secret-token" not in answer.text
        refused = client.post("/api/agents/api/usage", json={}, headers=headers)
        assert refused.status_code == 400 and "signed in with ChatGPT" in refused.json()["error"]
        assert client.post("/api/agents/nobody/usage", json={}, headers=headers).status_code == 400
        assert calls(tmp_path).count("account/rateLimits/read") == 1


def test_a_slow_usage_read_holds_no_lock_a_task_start_needs(tmp_path, monkeypatch):
    one_agent(tmp_path)
    with serving(WebService(tmp_path)) as (client, server):
        entered, release = threading.Event(), threading.Event()

        def usage(identifier):
            entered.set()
            release.wait(timeout=10)
            return {"authenticated": False, "usage": None, "error": None, "error_code": None}

        monkeypatch.setattr(server.agents, "usage", usage)
        headers = {"X-MathARCS-Token": server.csrf_token}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.post, f"/api/agents/{AGENT}/usage", json={}, headers=headers)
            assert entered.wait(timeout=10)
            # While OpenAI is being asked, a pool save or a task start can still take the lock.
            assert server.mutation_lock.acquire(timeout=1)
            server.mutation_lock.release()
            release.set()
            assert pending.result(timeout=10).status_code == 200
