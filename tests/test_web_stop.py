"""Frontend shutdown contracts, with local subprocesses and scripted research only."""

import json
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from test_web import SIGNED_IN, primary_session, serving, wait_for
from test_web import web as web
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.web import lifecycle
from matharcs.web.service import WebService, workspace_key
from matharcs.web.settings import INSTANCE_PROTOCOL

FRONTEND = """
import json
import sys
from pathlib import Path

import matharcs.web.server
from matharcs.web.account import CodexAccount
from matharcs.web.startup import serve

# This fixture must never inspect a real login or start account RPC.
CodexAccount.status = lambda self: json.loads(sys.argv[4])
if len(sys.argv) > 5:  # A server that another version of MathARCS started.
    matharcs.web.server.INSTANCE_PROTOCOL = int(sys.argv[5])
serve(Path(sys.argv[1]), Path(sys.argv[2]) if sys.argv[2] else None, port=int(sys.argv[3]))
"""


@pytest.fixture(autouse=True)
def isolated_discovery(monkeypatch):
    # These tests discover only their own registry or an explicitly supplied port.
    monkeypatch.setattr(lifecycle, "_legacy_ports", lambda port: (port,) if port else ())


@contextmanager
def frontend(root, *, config_path=None, port=0, protocol=None):
    """Use the production serving loop and keep a precise process handle for cleanup."""
    with tempfile.NamedTemporaryFile(mode="w+", suffix=".log") as log:
        process = subprocess.Popen(
            [sys.executable, "-c", FRONTEND, str(root), str(config_path or ""), str(port),
             json.dumps(SIGNED_IN), *([str(protocol)] if protocol is not None else [])],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            def ready():
                output = Path(log.name).read_text()
                if process.poll() is not None:
                    raise AssertionError(f"Frontend exited during startup: {output}")
                match = re.search(r"^Port: (\d+)$", output, re.MULTILINE)
                return int(match[1]) if match else None

            actual_port = wait_for(ready)
            with httpx.Client(
                base_url=f"http://127.0.0.1:{actual_port}", trust_env=False, timeout=2,
            ) as client:
                assert client.get("/api/instance").status_code == 200
                yield client, process, actual_port
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def stop_cli(root, *, config_path=None, port=None):
    args = ["--root", str(root)]
    if config_path is not None:
        args.extend(["--config", str(config_path)])
    args.extend(["serve", "--stop"])
    if port is not None:
        args.extend(["--port", str(port)])
    return CliRunner().invoke(app, args)


def test_cli_stop_preserves_live_worker_and_saved_session(web, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "visible_then_slow")
    with frontend(web.store.root) as (client, process, port):
        bootstrap = client.get("/api/bootstrap").json()
        token = bootstrap["csrf_token"]
        response = client.post(
            "/api/runs", json={"workflow": "solve", "statement": "A scripted question"},
            headers={"X-MathARCS-Token": token}, timeout=60,  # Durable writes on a busy disk.
        )
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        # The supervisor has planned and the first researcher's conversation is under way.
        session = wait_for(lambda: primary_session(web, run_id))
        supervisor = web.store.load(run_id).native.solve_team.supervisor_session_id
        assert supervisor and supervisor != session
        assert web.jobs.running(run_id)

        result = stop_cli(web.store.root, port=port)
        assert result.exit_code == 0, result.output
        assert process.wait(timeout=5) == 0
        assert token not in result.output
        assert "test-secret-never-sent-to-browser" not in result.output
        assert web.jobs.running(run_id)
        assert primary_session(web, run_id) == session
        assert web.store.load(run_id).native.solve_team.supervisor_session_id == supervisor
        assert web.store.load(run_id).state == "SOLVING"
        assert not (web.jobs.directory(run_id) / "stop.requested").exists()
        assert not (web.store.run_dir(run_id) / "stop.requested").exists()


def test_cli_stop_discovers_custom_ports_and_isolates_workspace_config(tmp_path):
    root = tmp_path / "selected"
    other_root = tmp_path / "unrelated"
    alternate_config = root / "alternate.yaml"
    with (
        frontend(root) as (_, selected, _),
        frontend(root) as (_, additional, _),
        frontend(root, config_path=alternate_config) as (alternate_client, alternate, _),
        frontend(other_root) as (other_client, other, _),
    ):
        result = stop_cli(root)
        assert result.exit_code == 0, result.output
        assert selected.wait(timeout=5) == 0
        assert additional.wait(timeout=5) == 0
        assert alternate.poll() is None and other.poll() is None
        assert alternate_client.get("/api/instance").status_code == 200
        assert other_client.get("/api/instance").status_code == 200


def test_cli_explicit_port_stops_only_that_frontend(tmp_path):
    with frontend(tmp_path) as (_, selected, port), frontend(tmp_path) as (client, other, _):
        result = stop_cli(tmp_path, port=port)
        assert result.exit_code == 0, result.output
        assert selected.wait(timeout=5) == 0
        assert other.poll() is None
        assert client.get("/api/instance").status_code == 200


def test_cli_stop_discovers_fallback_and_preserves_occupied_listener(tmp_path):
    with serving(WebService(tmp_path / "other")) as (client, occupied):
        root = tmp_path / "selected"
        with frontend(root, port=occupied.server_port) as (_, selected, actual_port):
            assert actual_port > occupied.server_port
            result = stop_cli(root)
            assert result.exit_code == 0, result.output
            assert selected.wait(timeout=5) == 0
            assert client.get("/api/instance").status_code == 200


def test_stop_missing_workspace_is_idempotent_without_initializing_storage(tmp_path):
    root = tmp_path / "not-created"
    for _ in range(2):
        result = stop_cli(root)
        assert result.exit_code == 0, result.output
        assert not root.exists()


@pytest.mark.parametrize("wrong", ["token", "workspace", "origin", "host"])
def test_shutdown_rejects_untrusted_request_without_closing_frontend(tmp_path, wrong):
    with serving(WebService(tmp_path)) as (client, server):
        headers = {"X-MathARCS-Token": server.csrf_token}
        data = {"workspace_key": workspace_key(tmp_path)}
        if wrong == "token":
            headers["X-MathARCS-Token"] = "invalid-token"
        elif wrong == "workspace":
            data["workspace_key"] = workspace_key(tmp_path / "another")
        elif wrong == "origin":
            headers["Origin"] = "https://example.invalid"
        else:
            headers["Host"] = "example.invalid"
        response = client.post("/api/shutdown", json=data, headers=headers)
        assert 400 <= response.status_code < 500
        assert server.csrf_token not in response.text
        assert client.get("/api/instance").status_code == 200


def test_stop_does_not_parse_broken_current_config(tmp_path):
    with frontend(tmp_path) as (_, process, _):
        (tmp_path / "config.yaml").write_text("backend: [malformed yaml")
        result = stop_cli(tmp_path)
        assert result.exit_code == 0, result.output
        assert process.wait(timeout=5) == 0


def test_stale_record_cannot_stop_another_workspace_at_reused_port(tmp_path):
    root = tmp_path / "selected"
    with frontend(tmp_path / "other") as (client, process, port):
        token = client.get("/api/bootstrap").json()["csrf_token"]
        key = workspace_key(root)
        directory = root / ".matharcs" / "ui-servers"
        directory.mkdir(parents=True)
        (directory / f"{key}-{port}-stale.json").write_text(json.dumps({
            "workspace_key": key, "port": port, "token": token,
        }))
        result = stop_cli(root)
        assert result.exit_code == 0, result.output
        assert token not in result.output
        assert process.poll() is None
        assert client.get("/api/instance").status_code == 200


def test_stale_token_cannot_stop_a_replacement_frontend(tmp_path):
    with frontend(tmp_path) as (client, process, _):
        record_path, = (tmp_path / ".matharcs" / "ui-servers").glob("*.json")
        original = record_path.read_text()
        record = json.loads(original)
        token = record["token"]
        assert record_path.stat().st_mode & 0o077 == 0
        record["token"] = "stale-token-from-previous-server-instance"
        record_path.write_text(json.dumps(record))
        try:
            result = stop_cli(tmp_path)
            assert result.exit_code != 0
            assert token not in result.output and record["token"] not in result.output
            assert process.poll() is None
            assert client.get("/api/instance").status_code == 200
        finally:
            record_path.write_text(original)
        result = stop_cli(tmp_path)
        assert result.exit_code == 0, result.output
        assert process.wait(timeout=5) == 0


def test_stale_record_before_current_record_does_not_block_shutdown(tmp_path):
    with frontend(tmp_path) as (_, process, port):
        directory = tmp_path / ".matharcs" / "ui-servers"
        current_path, = directory.glob("*.json")
        record = json.loads(current_path.read_text())
        record["token"] = "stale-token-from-previous-server-instance"
        stale_path = directory / f"{record['workspace_key']}-000-stale.json"
        stale_path.write_text(json.dumps(record))
        assert sorted(directory.glob("*.json"))[0] == stale_path
        result = stop_cli(tmp_path, port=port)
        assert result.exit_code == 0, result.output
        assert process.wait(timeout=5) == 0
        assert not current_path.exists()
        assert record["token"] not in result.output


def test_cli_stop_closes_a_frontend_another_version_started(tmp_path):
    # It serves this version's page files, which send it no change; it must still be closable.
    with frontend(tmp_path, protocol=INSTANCE_PROTOCOL - 1) as (client, process, port):
        assert client.get("/api/instance").json()["protocol"] == INSTANCE_PROTOCOL - 1
        result = stop_cli(tmp_path)
        assert result.exit_code == 0, result.output
        assert f"Stopped UI server on port {port}" in result.output
        assert process.wait(timeout=5) == 0


@pytest.mark.parametrize("version", ["this", "another"])
def test_unregistered_older_frontend_requires_restart_without_being_stopped(tmp_path, monkeypatch, version):
    if version == "another":
        monkeypatch.setattr("matharcs.web.server.INSTANCE_PROTOCOL", INSTANCE_PROTOCOL - 1)
    with serving(WebService(tmp_path)) as (client, server):
        result = stop_cli(tmp_path, port=server.server_port)
        assert result.exit_code != 0
        assert "Ctrl+C" in result.output
        assert "restart" in result.output
        assert client.get("/api/instance").status_code == 200


@pytest.mark.parametrize("flag", ["--open", "--loopback-only", "--wsl-direct"])
def test_stop_rejects_startup_only_flags_without_creating_workspace(tmp_path, flag):
    root = tmp_path / "not-created"
    result = CliRunner().invoke(app, ["--root", str(root), "serve", "--stop", flag])
    assert result.exit_code != 0
    assert not root.exists()

