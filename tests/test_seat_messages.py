"""A person's messages to one seat: delivered once, recorded with their turn, and disclosed."""

import json

import httpx
from agents import STATEMENT, AssistantBackend, TeamBackend, pooled
from test_solve_board_tools import backend_with_tools, response
from test_web import serving

from matharcs.config import load_config
from matharcs.models import Problem, Workflow
from matharcs.providers.base import BackendStatus
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve import messages
from matharcs.storage.core import Store
from matharcs.web.service import WebService

BOUNDARY, DIRECT = "Check the boundary case n = 0.", "Prefer a direct computation."


def test_waiting_messages_reach_their_seats_once_in_their_next_prompts_and_are_disclosed(tmp_path):
    store, config = Store(tmp_path), pooled(load_config(tmp_path))
    backend = TeamBackend()
    team = Orchestrator(store, backend)
    created = team.create(config, Problem(id="identity", title="Identity", statement=STATEMENT), workflow=Workflow.SOLVE)
    run_dir = store.run_dir(created.id)
    messages.append(run_dir, "supervisor", DIRECT)
    messages.append(run_dir, "primary", BOUNDARY)
    run = team.drive(created.id)
    prompts = {seat: [call["prompt"] for call in backend.calls if call["author"] == seat] for seat in ("supervisor", "primary")}
    # Each reaches its own seat, in exactly one prompt.
    assert sum(BOUNDARY in prompt for prompt in prompts["primary"]) == 1
    assert sum(DIRECT in prompt for prompt in prompts["supervisor"]) == 1
    assert not any(BOUNDARY in prompt for prompt in prompts["supervisor"])
    sent = run.native.solve_team.operator_messages
    assert [(item["seat"], item["delivered"]["how"]) for item in sent] == [("supervisor", "prompt"), ("primary", "prompt")]
    for item in sent:  # the recorded turn is the one whose prompt carried it
        assert item["text"] in (run_dir / item["delivered"]["turn"] / "prompt.md").read_text()
    assert messages.delivered(run) == 2
    report = (run_dir / "report.md").read_text()
    assert "## Human messages" in report and BOUNDARY in report and "not produced without human input" in report
    assert WebService(tmp_path).summary(run)["human_messages"] == 2
    # A write-up of these results carries the fact into its evidence statement.
    writer = Orchestrator(store, AssistantBackend({"kind": "organization", "summary": "done", "report_markdowns": {
        "zh": "# 标题\n\n正文。", "en": "# Title\n\nBody."}}))
    paper = writer.drive(writer.organize(config, run.id).id)
    documents = [paper.organization_report, *paper.organization_report.translations.values()]
    statements = "\n".join(document.markdown for document in documents)
    assert "2 human message(s) reached its agents" in statements and "2 条人工消息送达智能体" in statements


def test_a_steered_message_is_recorded_once_from_the_turn_that_showed_it(tmp_path):
    store, config = Store(tmp_path), pooled(load_config(tmp_path))
    team = Orchestrator(store, TeamBackend())
    run = team.drive(team.create(config, Problem(id="identity", title="Identity", statement=STATEMENT),
                                 workflow=Workflow.SOLVE).id)
    run_dir = store.run_dir(run.id)
    turn = next(item for item in run.native.history if item.get("worker_id") == "primary")
    receipt = {"directory": str(turn["answer"]).rsplit("/", 1)[0], "worker_id": "primary"}
    entry = messages.append(run_dir, "primary", "Use the recurrence.")
    stranger = messages.append(run_dir, "supervisor", "Not for the primary.")
    (run_dir / receipt["directory"] / "steer.jsonl").write_text(
        json.dumps({"id": entry["id"], "turn": "t", "at": "now"}) + "\n"
        + json.dumps({"id": stranger["id"], "turn": "t", "at": "now"}) + "\n")
    assert messages.confirm(run_dir, run, receipt) == 1
    assert messages.confirm(run_dir, run, receipt) == 0  # applying a receipt again changes nothing
    states = {item["id"]: item["delivered"] for item in run.native.solve_team.operator_messages}
    assert states[entry["id"]]["how"] == "steer" and states[stranger["id"]] is None
    # Steering reads only what arrived after the turn's prompt was made, for its own seat.
    later = messages.append(run_dir, "primary", "And the base case.")
    offset = messages.ingest(run_dir, run) - len(json.dumps(later, ensure_ascii=False).encode()) - 1
    assert [item["id"] for item in messages.arriving(run_dir, "primary", offset)()] == [later["id"]]


def test_a_hosted_seat_receives_a_message_with_its_next_tool_results(store, monkeypatch):
    backend, board, workspace, directory = backend_with_tools(store, monkeypatch)
    bodies = []

    def serve(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(200, json=response("resp_read", [{"type": "function_call", "name": "solve_board_read",
                                                                     "call_id": "call_read", "arguments": "{}"}]))
        return httpx.Response(200, json=response("resp_final", [{"type": "message", "content": [
            {"type": "output_text", "text": "Done."}]}]))

    monkeypatch.setattr(backend, "_client", lambda: httpx.Client(transport=httpx.MockTransport(serve), base_url="https://api.example/"))
    note = {"id": "msg-hosted", "text": "Read the newest lemma first."}
    result = backend.invoke_native("Research", directory, workspace, 5, steering=lambda: [note])
    assert result.status == BackendStatus.COMPLETED
    continuation = bodies[1]["input"]
    assert continuation[0]["type"] == "function_call_output"
    assert continuation[-1] == {"type": "message", "role": "user", "content": [{"type": "input_text", "text": note["text"]}]}
    assert note["text"] not in json.dumps(bodies[0])
    confirmed = [json.loads(line) for line in (directory / "steer.jsonl").read_text().splitlines()]
    assert [item["id"] for item in confirmed] == ["msg-hosted"]


def test_messages_are_sent_and_listed_through_the_seat_window(tmp_path):
    store, config = Store(tmp_path), pooled(load_config(tmp_path))
    team = Orchestrator(store, TeamBackend())
    run = team.drive(team.create(config, Problem(id="identity", title="Identity", statement=STATEMENT),
                                 workflow=Workflow.SOLVE).id)
    with serving(WebService(tmp_path)) as (client, server):
        token = {"X-MathARCS-Token": server.csrf_token}
        sent = client.post(f"/api/runs/{run.id}/seats/primary/messages", json={"text": "  Try n = 0.  "}, headers=token)
        assert sent.status_code == 202 and sent.json()["text"] == "Try n = 0." and sent.json()["delivered"] is None
        listed = client.get(f"/api/runs/{run.id}/seats/primary").json()["messages"]
        assert [(item["text"], item["delivered"]) for item in listed] == [("Try n = 0.", None)]
        assert client.get(f"/api/runs/{run.id}/seats/supervisor").json()["messages"] == []
        for body, path in [({"text": ""}, "primary"), ({"text": "x" * 8001}, "primary"), ({"text": "hi"}, "nobody"),
                           ({"text": "hi", "extra": 1}, "primary")]:
            assert client.post(f"/api/runs/{run.id}/seats/{path}/messages", json=body, headers=token).status_code == 400
        assert client.post(f"/api/runs/{run.id}/seats/primary/messages", json={"text": "hi"}).status_code == 403
        assert client.get(f"/api/runs/{run.id}/seats/primary/messages").status_code == 405
    # Sending changes no run state: only the campaign records a message, when it delivers it.
    assert store.load(run.id).native.solve_team.operator_messages == []
