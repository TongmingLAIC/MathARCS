"""The app-server transport: recorded protocol messages, and steering a running turn."""

import json
import sys
import time
from pathlib import Path

from fake_app_server import PREAMBLE
from test_backends import FAKE

from matharcs.config import BackendConfig
from matharcs.providers.app_server import Translator
from matharcs.providers.base import BackendStatus
from matharcs.providers.codex import NativeWorkBackend, provider_error

# Messages a real `codex app-server` (0.165) sent during one steered turn, a patch and a failed
# turn, recorded against a local scripted model; paths shortened to /work.
RECORDED = Path(__file__).parent / "fixtures" / "app_server_turn.jsonl"


def test_recorded_app_server_messages_become_the_events_codex_exec_reports():
    translator, events, deltas = Translator(), [], []
    for line in RECORDED.read_text().splitlines():
        message = json.loads(line)
        if "method" not in message:
            continue  # responses to the client's own requests
        delta = translator.delta(message)
        if delta is not None:
            deltas.append(delta)
        elif (event := translator.event(message)) is not None:
            events.append(event)
    items = [(event["type"], event["item"]["type"]) for event in events if "item" in event]
    assert ("item.completed", "command_execution") in items and ("item.completed", "file_change") in items
    prompt, steered = [event["item"] for event in events
                       if event.get("item", {}).get("type") == "user_message" and event["type"] == "item.completed"]
    assert prompt["client_id"] is None and steered["client_id"] == "msg-steered"
    assert steered["text"].startswith("STEER-MARKER")
    command = next(event["item"] for event in events if event["type"] == "item.completed"
                   and event["item"]["type"] == "command_execution")
    assert (command["aggregated_output"], command["exit_code"], command["status"]) == ("finished\n", 0, "completed")
    change = next(event["item"] for event in events if event.get("item", {}).get("type") == "file_change")
    assert change["changes"][0]["kind"] == "add" and change["changes"][0]["path"].startswith("/work/")
    answer = [event["item"]["text"] for event in events if event.get("item", {}).get("type") == "agent_message"
              and event["type"] == "item.completed"]
    assert answer[-1] == "All done. steer-seen=yes"
    # The thread's running totals, in the names `codex exec` used.
    completed = next(event for event in events if event["type"] == "turn.completed")
    assert set(completed["usage"]) == {"input_tokens", "cached_input_tokens", "output_tokens"}
    assert completed["usage"]["input_tokens"] > 0
    failed = [event for event in events if event["type"] in ("error", "turn.failed")]
    assert [provider_error(event) for event in failed] == [
        "fake server: scripted failure for the error-notification check"] * 2
    assert {delta["kind"] for delta in deltas} == {"output", "message", "reasoning"}
    assert "".join(d["text"] for d in deltas if d["kind"] == "message") == "All done. steer-seen=yes"


def stand_in(tmp_path):
    path = tmp_path / "codex"
    script = FAKE.replace("    if behavior == 'slow':\n", "    if behavior == 'pause':\n        time.sleep(2)\n    if behavior == 'slow':\n")
    path.write_text(f"#!{sys.executable}\n" + PREAMBLE + script)
    path.chmod(0o755)
    return str(path)


def test_a_message_is_steered_into_the_running_turn_and_confirmed_once(tmp_path, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "pause")
    monkeypatch.setenv("MATHARCS_FAKE_STEER_LOG", str(tmp_path / "steered.jsonl"))
    backend = NativeWorkBackend(BackendConfig(codex_command=stand_in(tmp_path)), root=tmp_path)
    started = time.monotonic()
    waiting = [{"id": "msg-1", "text": "Try induction on n."}]
    result = backend.invoke_native(
        "Prove it.", tmp_path / "attempt", tmp_path / "workspace", 30,
        # Offered on every poll; a message must reach the turn once, not once per poll.
        steering=lambda: waiting if time.monotonic() - started > 0.5 else [])
    assert result.status == BackendStatus.COMPLETED, result.error
    sent = [json.loads(line) for line in (tmp_path / "steered.jsonl").read_text().splitlines()]
    assert [item["text"] for item in sent] == ["Try induction on n."]
    confirmed = [json.loads(line) for line in (tmp_path / "attempt" / "steer.jsonl").read_text().splitlines()]
    assert [item["id"] for item in confirmed] == ["msg-1"] and confirmed[0]["turn"]
    events = (tmp_path / "attempt" / "codex.events.jsonl").read_text()
    assert '"client_id": "msg-1"' in events
    assert json.loads((tmp_path / "attempt" / "thread.json").read_text())["method"] == "thread/start"


def test_a_message_offered_after_the_turn_ends_is_left_for_the_next_turn(tmp_path, monkeypatch):
    backend = NativeWorkBackend(BackendConfig(codex_command=stand_in(tmp_path)), root=tmp_path)
    finished = []
    result = backend.invoke_native(
        "Prove it.", tmp_path / "attempt", tmp_path / "workspace", 30,
        steering=lambda: [{"id": "msg-late", "text": "Too late"}] if finished else [],
        on_session=lambda value: None)
    finished.append(True)
    assert result.status == BackendStatus.COMPLETED
    assert not (tmp_path / "attempt" / "steer.jsonl").exists()


def test_an_interrupted_turn_keeps_the_usage_codex_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "spend_then_slow")
    backend = NativeWorkBackend(BackendConfig(codex_command=stand_in(tmp_path)), root=tmp_path)
    started, sessions = time.monotonic(), []
    first = backend.invoke_native("Prove it.", tmp_path / "first", tmp_path / "workspace", 30,
                                  cancelled=lambda: time.monotonic() - started > 2, on_session=sessions.append)
    assert first.status == BackendStatus.INTERRUPTED
    assert first.usage == {"input_tokens": 17, "output_tokens": 5, "cached_input_tokens": 3}
    assert first.runtime["usage_scope"] == "first_session_turn"
    # Resumed and cut short again: only this turn's share of the running total is charged.
    started = time.monotonic()
    again = backend.invoke_native("Go on.", tmp_path / "again", tmp_path / "workspace", 30,
                                  session_id=sessions[-1], cancelled=lambda: time.monotonic() - started > 2)
    assert again.status == BackendStatus.INTERRUPTED
    assert again.usage == {"input_tokens": 17, "output_tokens": 5, "cached_input_tokens": 3}
    assert again.runtime["usage_scope"] == "session_cumulative_delta"


def test_a_refusal_before_the_turn_starts_is_a_failure_in_codexs_words(tmp_path, monkeypatch):
    monkeypatch.setenv("MATHARCS_FAKE_BEHAVIOR", "refuse_thread")
    backend = NativeWorkBackend(BackendConfig(codex_command=stand_in(tmp_path)), root=tmp_path)
    result = backend.invoke_native("Prove it.", tmp_path / "attempt", tmp_path / "workspace", 30)
    # Nothing ran, so there is nothing to resume: a failure, not an interruption.
    assert result.status == BackendStatus.FAILED
    assert result.error == "Codex refused thread/start: model is not supported"
