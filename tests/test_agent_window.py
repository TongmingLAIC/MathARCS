"""A seat's window reads what a team run already writes: turns, a live transcript and its files."""

import json
import os
from contextlib import contextmanager

import pytest
from agents import STATEMENT, TeamBackend
from test_web import serving

from matharcs.config import load_config
from matharcs.models import Problem, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import Store
from matharcs.web import agent_window
from matharcs.web.agent_window import AgentWindows, browse
from matharcs.web.service import WebService


@pytest.fixture
def solved(tmp_path):
    store, config = Store(tmp_path), load_config(tmp_path)
    team = Orchestrator(store, TeamBackend())
    problem = Problem(id="identity", title="Identity", statement=STATEMENT)
    run = team.drive(team.create(config, problem, workflow=Workflow.SOLVE, agents=["default", "default"]).id)
    return store, run


def line(event):
    return json.dumps(event) + "\n"


def test_every_worker_and_the_supervisor_has_a_window_without_transport_sessions(solved):
    store, run = solved
    windows = AgentWindows(store)
    seats = {seat["id"]: seat for seat in windows.seats(run.id)["seats"]}
    assert {"primary", "supervisor"} <= set(seats) and seats["primary"]["turns"] >= 1
    assert seats["supervisor"]["turns"] >= 1 and seats["supervisor"]["role"] == "supervision"
    primary = windows.seat(run.id, "primary")
    assert primary["workspace"] == "workspace" and primary["kind"] == "codex"
    assert all(turn["id"].startswith("tasks/") and not turn["running"] for turn in primary["turns"])
    assert "session-primary" not in json.dumps(primary)  # the scripted transport session id
    with pytest.raises(ValueError, match="No such seat"):
        windows.seat(run.id, "nobody")
    with pytest.raises(ValueError, match="No such turn"):
        windows.events(run.id, "primary", "tasks/other/attempt", 0)


def test_a_growing_codex_log_is_read_in_complete_lines_from_a_cursor(solved):
    store, run = solved
    windows = AgentWindows(store)
    turn = windows.seat(run.id, "primary")["turns"][-1]["id"]
    workspace = store.run_dir(run.id) / "workspace"
    log = store.run_dir(run.id) / turn / "codex.events.jsonl"
    command = {"id": "c1", "type": "command_execution", "command": "lake build", "status": "in_progress",
               "aggregated_output": ""}
    log.write_text(line({"type": "thread.started", "thread_id": "hidden"}) + line({"type": "item.started", "item": command})
                   + '{"type": "item.comp')
    first = windows.events(run.id, "primary", turn, 0)
    # A first read starts with the controller's prompt; the unfinished last line waits.
    assert first["entries"][0]["type"] == "prompt" and "Identity" in first["entries"][0]["text"]
    assert [(e["type"], e["phase"]) for e in first["entries"][1:]] == [("command", "started")]
    assert "end" not in first and "hidden" not in json.dumps(first)
    done = {**command, "status": "completed", "aggregated_output": "x" * 30000, "exit_code": 0}
    change = {"id": "f1", "type": "file_change", "status": "completed",
              "changes": [{"path": str(workspace / "notes" / "a.md"), "kind": "add"}, {"path": "/etc/hosts", "kind": "update"}]}
    with log.open("a") as stream:
        stream.write(line({"type": "item.completed", "item": done})[len('{"type": "item.comp'):])
        stream.write(line({"type": "item.completed", "item": change}))
        stream.write(line({"type": "turn.failed", "error": {"message": json.dumps({"error": {"message": "quota", "code": "x"}})}}))
    second = windows.events(run.id, "primary", turn, first["next"])
    finished, changed, failed = second["entries"]
    assert (finished["phase"], finished["exit_code"], finished["truncated"]) == ("completed", 0, True)
    assert len(finished["output"]) == agent_window.TEXT_LIMIT
    assert [c["path"] for c in changed["changes"]] == ["notes/a.md", "/etc/hosts"]
    assert failed == {"type": "error", "text": "quota (x)"}
    # The scripted turn is over, so the outcome follows once its log is read to the end.
    assert second["end"]["status"] == "COMPLETED"
    assert windows.events(run.id, "primary", turn, second["next"])["entries"] == []


def test_a_hosted_turn_is_rebuilt_from_its_saved_responses(tmp_path):
    directory = tmp_path / "attempt"
    (directory / "tool-responses").mkdir(parents=True)
    (directory / "tool-continuations" / "resp_1").mkdir(parents=True)
    (directory / "tool-responses" / "resp_1.json").write_text(json.dumps({"id": "resp_1", "created_at": 1, "output": [
        {"type": "reasoning", "id": "rs", "summary": [{"type": "summary_text", "text": "Plan the induction."}]},
        {"type": "function_call", "id": "fc", "call_id": "call_1", "name": "solve_board_read", "arguments": "{}"}]}))
    (directory / "tool-continuations" / "resp_1" / "request.json").write_text(json.dumps({"input": [
        {"type": "function_call_output", "call_id": "call_1", "output": "board text"}]}))
    (directory / "response.json").write_text(json.dumps({"id": "resp_2", "created_at": 2, "output": [
        {"type": "message", "id": "m", "content": [{"type": "output_text", "text": "Done."}]}]}))
    entries = agent_window.response_entries(directory)
    assert [(e["type"], e.get("output") or e.get("text")) for e in entries] == [
        ("reasoning", "Plan the induction."), ("tool", "board text"), ("message", "Done.")]


def test_the_workspace_is_browsed_without_following_links_or_leaving_it(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "a.md").write_text("# <b>title</b>")
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    (root / "key").symlink_to(secret)
    (root / "outside").symlink_to(tmp_path)
    os.mkfifo(root / "pipe")
    (root / "blob.bin").write_bytes(b"\x00\x01" * 10)
    (root / "big.txt").write_bytes(b"a" * (agent_window.FILE_LIMIT + 5))
    listing = browse(root, "")
    assert [(e["name"], e["type"]) for e in listing["entries"]] == [
        ("notes", "dir"), ("big.txt", "file"), ("blob.bin", "file"), ("key", "link"), ("outside", "link"), ("pipe", "other")]
    assert browse(root, "notes/a.md")["text"] == "# <b>title</b>"
    assert browse(root, "key") == {"type": "link", "path": "key", "target": str(secret)}
    assert browse(root, "pipe")["type"] == "other"  # never opened, so it cannot block
    assert browse(root, "blob.bin")["binary"] and browse(root, "blob.bin")["text"] is None
    big = browse(root, "big.txt")
    assert big["truncated"] and len(big["text"]) == agent_window.FILE_LIMIT
    for path in ("../secret.txt", "/etc/hosts", "outside/secret.txt", "notes/../../secret.txt", "key/x"):
        with pytest.raises(ValueError):
            browse(root, path)
    assert browse(root, "notes/gone.md")["type"] == "missing"
    monkeypatch.setattr(agent_window, "ENTRY_LIMIT", 2)
    assert browse(root, "")["truncated"] and len(browse(root, "")["entries"]) == 2


@contextmanager
def client_for(root):
    with serving(WebService(root)) as (client, _server):
        yield client


def test_window_requests_are_read_only_and_validated(solved):
    store, run = solved
    with client_for(store.root) as client:
        seats = client.get(f"/api/runs/{run.id}/seats")
        assert seats.status_code == 200 and seats.json()["workflow"] == "solve"
        turn = client.get(f"/api/runs/{run.id}/seats/primary").json()["turns"][0]["id"]
        assert client.get(f"/api/runs/{run.id}/seats/primary/events", params={"turn": turn}).status_code == 200
        for path, params in [
            ("seats/primary/events", {}), ("seats/primary/events", {"turn": turn, "after": "-1"}),
            ("seats/primary/files", {"path": "../config.yaml"}), ("seats/nobody", {}), ("seats", {"x": "1"}),
        ]:
            assert client.get(f"/api/runs/{run.id}/{path}", params=params).status_code == 400, path
        assert client.post(f"/api/runs/{run.id}/seats/primary", json={}).status_code == 403  # no request token
