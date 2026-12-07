"""Workspace-scoped UI status and shutdown, independent of research workers."""

from __future__ import annotations

import http.client
import json
import secrets
import time
from pathlib import Path

from matharcs.storage.core import atomic_write, json_text
from matharcs.web.settings import INSTANCE_PROTOCOL, workspace_key


def _read_record(path):
    try:
        with path.open() as stream:
            data = json.loads(stream.read(8193))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def register_server(server):
    service = server.service
    key = workspace_key(service.store.root, service.config_path)
    directory = service.store.root / ".matharcs" / "ui-servers"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{key}-{server.server_port}-{secrets.token_hex(8)}.json"
    # atomic_write uses a private (0600) temporary file and atomic replacement.
    atomic_write(path, json_text({
        "workspace_key": key, "port": server.server_port, "token": server.csrf_token,
    }))
    server.instance_record = path


def unregister_server(server):
    path = getattr(server, "instance_record", None)
    if path is not None and _read_record(path).get("token") == server.csrf_token:
        path.unlink(missing_ok=True)


def _ours(instance, key):
    """A UI server of this workspace and configuration, whichever version started it."""
    return (
        isinstance(instance, dict)
        and instance.get("application") == "MathARCS"
        and instance.get("workspace_key") == key
    )


def _matches(instance, key):
    return _ours(instance, key) and instance.get("protocol") == INSTANCE_PROTOCOL


def _request_shutdown(port, key, token):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("POST", "/api/shutdown", json.dumps({"workspace_key": key}), {
            "Content-Type": "application/json", "X-MathARCS-Token": token,
        })
        response = connection.getresponse()
        response.read(8193)
        if response.status != 202:
            raise ValueError(
                f"UI server on port {port} rejected shutdown (HTTP {response.status}); "
                "no process was signalled."
            )
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError(f"Could not confirm shutdown of the UI server on port {port}.") from exc
    finally:
        connection.close()


def _legacy_ports(port):
    if port is not None:
        yield port
        return
    from matharcs.web.network import windows_excluded_ports

    excluded = windows_excluded_ports()
    candidate, attempts = 8765, 0
    while candidate <= 65535 and attempts < 20:
        end = max((end for start, end in excluded if start <= candidate <= end), default=None)
        if end is not None:
            candidate = end + 1
            continue
        yield candidate
        attempts += 1
        candidate += 1


def status_servers(root, config_path=None, port=None):
    """Report live matching listeners using only read-only instance requests, and name any
    that another version of MathARCS started for this workspace."""
    from matharcs.web.startup import existing_instance

    root = Path(root).resolve()
    config_path = (config_path or root / "config.yaml").resolve()
    key = workspace_key(root, config_path)
    candidates = set(_legacy_ports(port))
    directory = root / ".matharcs" / "ui-servers"
    for path in directory.glob(f"{key}-*.json"):
        record = _read_record(path)
        actual_port = record.get("port")
        if (
            record.get("workspace_key") == key
            and type(actual_port) is int and 1 <= actual_port <= 65535
            and (port is None or port == actual_port)
        ):
            candidates.add(actual_port)
    instances = {candidate: existing_instance(candidate) for candidate in sorted(candidates)}
    running = [candidate for candidate, instance in instances.items() if _matches(instance, key)]
    # Started by another version: it still serves this version's page files, which then
    # refuse to send it any change.
    others = [candidate for candidate, instance in instances.items()
              if _ours(instance, key) and candidate not in running]
    print(f"Workspace: {root}\nConfig: {config_path}", flush=True)
    if running:
        print(f"Status: running ({len(running)} UI server(s))", flush=True)
        for actual_port in running:
            print(
                f"Port: {actual_port}\nLocal: http://127.0.0.1:{actual_port}\n"
                f"Browser: http://localhost:{actual_port}", flush=True,
            )
    else:
        print("Status: no reachable UI server", flush=True)
        print("No matching UI server responded for this workspace and configuration.", flush=True)
    for actual_port in others:
        print(
            f"Other version on port {actual_port}: a UI server that another version of MathARCS "
            "started for this workspace; its page makes no changes. Close it with matharcs serve "
            "--stop (or Ctrl+C in its terminal).", flush=True,
        )
    return running


def stop_servers(root, config_path=None, port=None):
    """Stop matching registered instances; an explicit port selects one listener."""
    from matharcs.web.startup import existing_instance

    root = Path(root).resolve()
    key = workspace_key(root, config_path)
    directory = root / ".matharcs" / "ui-servers"
    stopped, checked, errors = [], set(), {}
    for path in sorted(directory.glob(f"{key}-*.json")):
        record = _read_record(path)
        actual_port, token = record.get("port"), record.get("token")
        if (
            record.get("workspace_key") != key
            or type(actual_port) is not int or not 1 <= actual_port <= 65535
            or not isinstance(token, str) or not 16 <= len(token) <= 256
            or not token.isascii() or not all(c.isalnum() or c in "-_" for c in token)
            or (port is not None and port != actual_port)
        ):
            continue
        if actual_port in stopped:
            continue
        checked.add(actual_port)
        # The record it wrote, with its token, identifies this workspace's server whichever
        # version started it; the shutdown route is the same in every version that registers.
        if not _ours(existing_instance(actual_port), key):
            continue
        try:
            _request_shutdown(actual_port, key, token)
            deadline = time.monotonic() + 10
            while _read_record(path).get("token") == token:
                if time.monotonic() >= deadline:
                    raise ValueError(
                        f"Shutdown requested on port {actual_port}, but UI cleanup is still pending. "
                        "Check the server terminal before restarting."
                    )
                time.sleep(0.05)
            stopped.append(actual_port)
            errors.pop(actual_port, None)
            print(f"Stopped UI server on port {actual_port}. Research workers keep running.", flush=True)
        except ValueError as exc:
            errors[actual_port] = str(exc)

    # Older running processes have no registry or shutdown route. Explain the
    # one-time restart instead of mistaking them for missing or killing a PID.
    for candidate in _legacy_ports(port):
        if candidate not in checked and _ours(existing_instance(candidate), key):
            errors[candidate] = (
                f"UI server on port {candidate} has no usable shutdown record. "
                "Close it once with Ctrl+C in its original terminal (or stop its exact PID), "
                "then restart with the updated matharcs serve."
            )
    if errors:
        raise ValueError("\n".join(errors.values()))
    if not stopped:
        print("No reachable UI server found for this workspace and configuration.", flush=True)
    return stopped
