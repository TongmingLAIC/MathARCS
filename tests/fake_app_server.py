"""An exec-to-app-server bridge for the scripted Codex stand-ins in these tests.

The stand-ins script turns the way `codex exec --json` runs them. MathARCS drives Codex through
`codex app-server`; a stand-in started that way hands over to `bridge()`, which answers the
JSON-RPC protocol and runs the stand-in again, as `exec`, for every turn. Its events become
app-server notifications (shaped like the recorded ones in fixtures/app_server_turn.jsonl), its
answer file becomes the final agent message, a steered message becomes a user message, and an
interrupt stops it.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

# Prepended to every stand-in script. `app-server --help` stays with the stand-in, which logs
# that probe like its others and lists --listen.
PREAMBLE = (
    "import os as _os, sys as _sys\n"
    "if 'app-server' in _sys.argv[1:] and '--help' not in _sys.argv[1:]:\n"
    "    _sys.path.insert(0, _os.environ['MATHARCS_TESTS_DIR'])\n"
    "    import fake_app_server\n"
    "    fake_app_server.bridge(_sys.argv)\n"
    "    raise SystemExit\n"
)
CAMEL = {"input_tokens": "inputTokens", "cached_input_tokens": "cachedInputTokens", "output_tokens": "outputTokens"}
LOCK = threading.Lock()


def send(message):
    with LOCK:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def notify(method, **params):
    send({"method": method, "params": params})


def item_v2(item):
    kind, identifier = item.get("type"), item.get("id") or f"item-{uuid.uuid4().hex[:12]}"
    status = {"in_progress": "inProgress"}.get(item.get("status"), item.get("status"))
    if kind == "agent_message":
        return {"type": "agentMessage", "id": identifier, "text": item.get("text") or ""}
    if kind == "reasoning":
        return {"type": "reasoning", "id": identifier, "summary": [item.get("text") or ""], "content": []}
    if kind == "command_execution":
        return {"type": "commandExecution", "id": identifier, "command": item.get("command"),
                "aggregatedOutput": item.get("aggregated_output"), "exitCode": item.get("exit_code"),
                "status": status or "completed"}
    if kind == "file_change":
        return {"type": "fileChange", "id": identifier, "status": status or "completed", "changes": [
            {"path": change.get("path"), "kind": {"type": change.get("kind")}} for change in item.get("changes") or []]}
    if kind == "web_search":
        return {"type": "webSearch", "id": identifier, "query": item.get("query"), "action": item.get("action"),
                "results": item.get("results"), **({"status": status} if status else {})}
    if kind == "mcp_tool_call":
        return {"type": "mcpToolCall", "id": identifier, "server": item.get("server"), "tool": item.get("tool"),
                "status": status, "error": item.get("error")}
    return {**item, "id": identifier}


def bridge(argv):
    """Serve app-server JSON-RPC on stdio; run this stand-in as `exec` for each turn."""
    script, split = argv[0], argv.index("app-server")
    prefix, settings = argv[1:split], [arg for arg in argv[split + 1:] if arg not in ("--listen", "stdio://")]
    behavior = os.environ.get("MATHARCS_NATIVE_FAKE") or os.environ.get("MATHARCS_FAKE_BEHAVIOR", "")
    threads, active, turns = {}, {}, []

    def run(thread, turn, prompt):
        state = threads[thread]
        notify("turn/started", threadId=thread, turn={"id": turn, "status": "inProgress"})
        for method in ("item/started", "item/completed"):
            notify(method, threadId=thread, turnId=turn, item={
                "type": "userMessage", "id": f"user-{turn}", "clientId": None, "content": [{"type": "text", "text": prompt}]})
        handle, answer = tempfile.mkstemp(prefix="answer-", suffix=".md")
        os.close(handle)
        args = [*prefix, "exec", "--cd", state["cwd"], *settings, "--json", "--output-last-message", answer]
        if state["resume"]:
            args += ["resume", thread]
        process = subprocess.Popen([script, *args, "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                   cwd=state["cwd"], env={**os.environ, "MATHARCS_FAKE_THREAD_ID": thread})
        active.update(turn=turn, thread=thread, process=process, interrupted=False)
        process.stdin.write(prompt)
        process.stdin.close()
        state["resume"], ended, last, reported = True, None, None, False
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind in ("item.started", "item.completed") and isinstance(event.get("item"), dict):
                item = item_v2(event["item"])
                if item["type"] == "agentMessage" and kind == "item.completed":
                    notify("item/agentMessage/delta", threadId=thread, turnId=turn, itemId=item["id"], delta=item["text"])
                    last = item["text"]
                notify("item/started" if kind == "item.started" else "item/completed", threadId=thread, turnId=turn, item=item)
            elif kind == "matharcs.token_usage":  # a stand-in's running total, mid-turn
                total = {CAMEL[key]: value for key, value in event["usage"].items() if key in CAMEL}
                notify("thread/tokenUsage/updated", threadId=thread, turnId=turn, tokenUsage={"total": total, "last": total})
            elif kind == "turn.completed":
                ended = {"status": "completed", "usage": event.get("usage")}
            elif kind in ("turn.failed", "error"):
                error = event.get("error") if kind == "turn.failed" else {"message": event.get("message")}
                if kind == "error" or not reported:
                    notify("error", threadId=thread, turnId=turn, willRetry=False, error=error)
                reported = True
                if kind == "turn.failed":
                    ended = {"status": "failed", "error": error}
        process.wait()
        text = Path(answer).read_text() if Path(answer).exists() else ""
        Path(answer).unlink(missing_ok=True)
        if active.get("interrupted"):
            ended = {"status": "interrupted"}
        elif ended is None:
            ended = {"status": "failed", "error": {"message": f"Codex exited with status {process.returncode}"}}
        if ended["status"] == "completed":
            if text and text != last:
                final = {"type": "agentMessage", "id": f"final-{turn}", "text": text}
                notify("item/started", threadId=thread, turnId=turn, item={**final, "text": ""})
                notify("item/completed", threadId=thread, turnId=turn, item=final)
            if ended["usage"]:
                total = {CAMEL[key]: value for key, value in ended["usage"].items() if key in CAMEL}
                notify("thread/tokenUsage/updated", threadId=thread, turnId=turn, tokenUsage={"total": total, "last": total})
        notify("turn/completed", threadId=thread, turn={"id": turn, "status": ended["status"], "error": ended.get("error")})
        active.clear()

    for line in sys.stdin:
        message = json.loads(line)
        identifier, method, params = message.get("id"), message.get("method"), message.get("params") or {}
        if method == "initialize":
            send({"id": identifier, "result": {"userAgent": "scripted-codex"}})
        elif method in ("thread/start", "thread/resume") and behavior == "refuse_thread":
            send({"id": identifier, "error": {"code": -32600, "message": "model is not supported"}})
        elif method in ("thread/start", "thread/resume"):
            thread = params.get("threadId") or str(uuid.uuid4())
            threads[thread] = {"cwd": params.get("cwd") or os.getcwd(), "resume": method == "thread/resume"}
            record = Path(os.environ["CODEX_HOME"]) / "sessions" / f"{thread}.jsonl"
            if method == "thread/start" and not record.exists():
                record.parent.mkdir(parents=True, exist_ok=True)
                record.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}}}}) + "\n")
            shown = thread
            if method == "thread/resume" and behavior in ("wrong_session", "search_wrong_session"):
                shown = str(uuid.uuid4())  # Codex answering with another conversation
            if behavior in ("missing_session", "search_missing_session"):
                shown = None
            send({"id": identifier, "result": {"thread": {"id": shown, "status": {"type": "idle"}},
                                               "sandbox": {"type": "workspaceWrite"}, "approvalPolicy": "never"}})
        elif method == "turn/start":
            turn = str(uuid.uuid4())
            send({"id": identifier, "result": {"turn": {"id": turn, "status": "inProgress"}}})
            prompt = "".join(part.get("text", "") for part in params.get("input") or [])
            runner = threading.Thread(target=run, args=(params["threadId"], turn, prompt), daemon=True)
            runner.start()
            turns.append(runner)
        elif method == "turn/steer":
            if active.get("turn") != params.get("expectedTurnId"):
                send({"id": identifier, "error": {"code": -32600, "message": "no active turn to steer"}})
                continue
            send({"id": identifier, "result": {"turnId": active["turn"]}})
            text = "".join(part.get("text", "") for part in params.get("input") or [])
            item = {"type": "userMessage", "id": f"steer-{uuid.uuid4().hex[:8]}",
                    "clientId": params.get("clientUserMessageId"), "content": [{"type": "text", "text": text}]}
            for method_name in ("item/started", "item/completed"):
                notify(method_name, threadId=active["thread"], turnId=active["turn"], item=item)
            if os.environ.get("MATHARCS_FAKE_STEER_LOG"):
                with open(os.environ["MATHARCS_FAKE_STEER_LOG"], "a") as log:
                    log.write(json.dumps({"turn": active["turn"], "text": text}) + "\n")
        elif method == "turn/interrupt":
            if active.get("process"):
                active["interrupted"] = True
                active["process"].kill()
            send({"id": identifier, "result": {}})
        elif identifier is not None and method:
            send({"id": identifier, "error": {"code": -32601, "message": f"unsupported: {method}"}})
    if active.get("process"):
        active["process"].kill()
    for runner in turns:  # as Codex does, report how each turn ended before exiting
        runner.join(timeout=5)
