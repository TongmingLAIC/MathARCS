"""Read-only frontend status, with isolated local listeners and temporary workspaces."""

import gc
import json
import re
import socket

import pytest
from test_web import serving
from test_web_stop import frontend
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.web import lifecycle, startup
from matharcs.web.service import WebService, workspace_key
from matharcs.web.settings import INSTANCE_PROTOCOL


@pytest.fixture(autouse=True)
def isolated_discovery(monkeypatch):
    # Never probe or alter a real UI while testing the lifecycle command.
    monkeypatch.setattr(lifecycle, "_legacy_ports", lambda port: (port,) if port else ())

    def forbidden(*args, **kwargs):
        pytest.fail("Status must not start or stop a frontend")

    monkeypatch.setattr("matharcs.web.server.serve", forbidden)
    monkeypatch.setattr(startup, "serve", forbidden)
    monkeypatch.setattr(lifecycle, "stop_servers", forbidden)


def status_cli(root=None, *, config_path=None, port=None):
    args = []
    if root is not None:
        args.extend(["--root", str(root)])
    if config_path is not None:
        args.extend(["--config", str(config_path)])
    args.extend(["serve", "--status"])
    if port is not None:
        args.extend(["--port", str(port)])
    return CliRunner().invoke(app, args)


def reported_ports(output):
    return [int(port) for port in re.findall(r"^Port: (\d+)$", output, re.MULTILINE)]


def workspace_files(root):
    # Finish fixture SQLite connection cleanup before comparing file contents.
    gc.collect()
    return {
        path.relative_to(root): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


def test_status_reports_registered_actual_port_without_mutation_or_secrets(tmp_path):
    with frontend(tmp_path) as (client, process, port):
        record_path, = (tmp_path / ".matharcs" / "ui-servers").glob("*.json")
        token = json.loads(record_path.read_text())["token"]
        before = workspace_files(tmp_path)

        result = status_cli(tmp_path)

        assert result.exit_code == 0, result.output
        assert f"Workspace: {tmp_path.resolve()}" in result.output
        assert f"Config: {tmp_path.resolve() / 'config.yaml'}" in result.output
        assert "Status: running (1 UI server(s))" in result.output
        assert reported_ports(result.output) == [port]
        assert f"Local: http://127.0.0.1:{port}" in result.output
        assert f"Browser: http://localhost:{port}" in result.output
        assert token not in result.output
        assert "token" not in result.output.lower()
        assert not re.search(r"\bpid\b", result.output, re.IGNORECASE)
        assert workspace_files(tmp_path) == before
        assert process.poll() is None
        assert client.get("/api/instance").status_code == 200


def test_status_isolates_workspace_config_and_exact_port(tmp_path):
    root = tmp_path / "selected"
    other_root = tmp_path / "unrelated"
    alternate_config = root / "alternate.yaml"
    with (
        frontend(root) as (first_client, first, first_port),
        frontend(root) as (second_client, second, second_port),
        frontend(root, config_path=alternate_config) as (alternate_client, alternate, alternate_port),
        frontend(other_root) as (other_client, other, other_port),
    ):
        result = status_cli(root)
        assert result.exit_code == 0, result.output
        assert "Status: running (2 UI server(s))" in result.output
        assert reported_ports(result.output) == sorted([first_port, second_port])
        assert lifecycle.status_servers(root) == sorted([first_port, second_port])

        result = status_cli(root, port=second_port)
        assert result.exit_code == 0, result.output
        assert reported_ports(result.output) == [second_port]

        result = status_cli(root, config_path=alternate_config)
        assert result.exit_code == 0, result.output
        assert f"Config: {alternate_config.resolve()}" in result.output
        assert reported_ports(result.output) == [alternate_port]

        for wrong_port in (alternate_port, other_port):
            result = status_cli(root, port=wrong_port)
            assert result.exit_code == 0, result.output
            assert "Status: no reachable UI server" in result.output
            assert reported_ports(result.output) == []

        for client, process in (
            (first_client, first), (second_client, second),
            (alternate_client, alternate), (other_client, other),
        ):
            assert process.poll() is None
            assert client.get("/api/instance").status_code == 200


@pytest.mark.parametrize("explicit_port", [False, True])
def test_status_discovers_unregistered_frontend_with_only_instance_get(
    tmp_path, monkeypatch, explicit_port,
):
    with serving(WebService(tmp_path)) as (client, server):
        requests = []
        original_request = lifecycle.http.client.HTTPConnection.request

        def request(connection, method, url, body=None, headers=None, **kwargs):
            requests.append((method, url, body, headers))
            assert method == "GET" and url == "/api/instance"
            return original_request(connection, method, url, body, headers or {}, **kwargs)

        monkeypatch.setattr(lifecycle.http.client.HTTPConnection, "request", request)
        monkeypatch.setattr(lifecycle, "_legacy_ports", lambda port: (server.server_port,))
        before = workspace_files(tmp_path)

        result = status_cli(tmp_path, port=server.server_port if explicit_port else None)

        assert result.exit_code == 0, result.output
        assert reported_ports(result.output) == [server.server_port]
        assert "Status: running (1 UI server(s))" in result.output
        assert requests and all(body is None and not headers for _, _, body, headers in requests)
        assert server.csrf_token not in result.output
        assert workspace_files(tmp_path) == before
        assert not (tmp_path / ".matharcs" / "ui-servers").exists()
        assert client.get("/api/instance").status_code == 200


def test_status_names_a_frontend_another_version_started_without_counting_it(tmp_path):
    with frontend(tmp_path, protocol=INSTANCE_PROTOCOL - 1) as (client, process, port):
        before = workspace_files(tmp_path)

        result = status_cli(tmp_path)

        assert result.exit_code == 0, result.output
        assert "Status: no reachable UI server" in result.output and reported_ports(result.output) == []
        assert f"Other version on port {port}:" in result.output
        assert "matharcs serve --stop" in result.output
        assert workspace_files(tmp_path) == before
        assert process.poll() is None
        assert client.get("/api/instance").status_code == 200


def test_status_does_not_count_stale_or_invalid_records_or_remove_them(tmp_path):
    key = workspace_key(tmp_path)
    directory = tmp_path / ".matharcs" / "ui-servers"
    directory.mkdir(parents=True)
    with socket.socket() as reserved:
        # A bound, non-listening socket gives an isolated unreachable port.
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        (directory / f"{key}-{port}-stale.json").write_text(json.dumps({
            "workspace_key": key, "port": port, "token": "stale-test-token-never-display",
        }))
        (directory / f"{key}-malformed.json").write_text("not json")
        (directory / f"{key}-invalid.json").write_text(json.dumps({
            "workspace_key": key, "port": "invalid-port", "token": "invalid-test-token",
        }))
        before = workspace_files(tmp_path)

        result = status_cli(tmp_path)

        assert result.exit_code == 0, result.output
        assert "Status: no reachable UI server" in result.output
        assert reported_ports(result.output) == []
        assert "stale-test-token" not in result.output
        assert "invalid-test-token" not in result.output
        assert workspace_files(tmp_path) == before


def test_stale_record_for_reused_port_does_not_report_another_workspace(tmp_path):
    root = tmp_path / "selected"
    with serving(WebService(tmp_path / "other")) as (client, server):
        key = workspace_key(root)
        directory = root / ".matharcs" / "ui-servers"
        directory.mkdir(parents=True)
        (directory / f"{key}-{server.server_port}-stale.json").write_text(json.dumps({
            "workspace_key": key, "port": server.server_port, "token": server.csrf_token,
        }))
        before = workspace_files(root)

        result = status_cli(root)

        assert result.exit_code == 0, result.output
        assert "Status: no reachable UI server" in result.output
        assert reported_ports(result.output) == []
        assert server.csrf_token not in result.output
        assert workspace_files(root) == before
        assert client.get("/api/instance").status_code == 200


def test_status_missing_workspace_does_not_initialize_storage(tmp_path):
    root = tmp_path / "not-created"
    for _ in range(2):
        result = status_cli(root)
        assert result.exit_code == 0, result.output
        assert f"Workspace: {root.resolve()}" in result.output
        assert "Status: no reachable UI server" in result.output
        assert not root.exists()


def test_status_does_not_parse_broken_configuration(tmp_path):
    config_path = tmp_path / "alternate.yaml"
    with frontend(tmp_path, config_path=config_path) as (client, process, port):
        config_path.write_text("backend: [malformed yaml")
        before = workspace_files(tmp_path)

        result = status_cli(tmp_path, config_path=config_path)

        assert result.exit_code == 0, result.output
        assert reported_ports(result.output) == [port]
        assert workspace_files(tmp_path) == before
        assert process.poll() is None
        assert client.get("/api/instance").status_code == 200


def test_status_preserves_editable_checkout_and_explicit_root_resolution(tmp_path, monkeypatch):
    checkout = tmp_path / "MathARCS"
    other = tmp_path / "unrelated"
    checkout.mkdir()
    other.mkdir()
    monkeypatch.setattr(startup, "installed_project", lambda: checkout)
    monkeypatch.chdir(other)

    result = status_cli()
    assert result.exit_code == 0, result.output
    assert f"Workspace: {checkout}" in result.output
    assert not (checkout / ".matharcs").exists()

    result = status_cli(".")
    assert result.exit_code == 0, result.output
    assert f"Workspace: {other}" in result.output
    assert not (other / ".matharcs").exists()


@pytest.mark.parametrize("flag", ["--stop", "--open", "--loopback-only", "--wsl-direct"])
def test_status_rejects_conflicting_flags_without_creating_workspace(tmp_path, flag):
    root = tmp_path / "not-created"
    result = CliRunner().invoke(app, ["--root", str(root), "serve", "--status", flag])
    assert result.exit_code != 0
    assert "--status" in result.output and flag in result.output
    assert not root.exists()
