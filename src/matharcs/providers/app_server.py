"""Codex turns over the official app-server protocol: JSON-RPC on the process's stdin/stdout.

One process per turn, as with `codex exec`, but a person can steer a turn while it works and
every delta can be shown live. Notifications are recorded as the `codex exec --json` events the
rest of MathARCS reads (receipts, activity, the seat window); deltas go to a bounded live log.
"""

from __future__ import annotations

import json
import queue
import threading

MESSAGE_LIMIT = 64 * 1024 * 1024  # bytes of one protocol line; a longer line is dropped
DELTA_ITEM_LIMIT = 200_000  # characters of live text kept per item
LIVE_LIMIT = 16 * 1024 * 1024  # bytes of one turn's live log
DELTAS = {
    "item/agentMessage/delta": "message",
    "item/reasoning/summaryTextDelta": "reasoning",
    "item/reasoning/textDelta": "reasoning",
    "item/commandExecution/outputDelta": "output",
    "item/plan/delta": "plan",
}
# The counters `codex exec` reports for a turn: the thread's running totals.
USAGE = {"inputTokens": "input_tokens", "cachedInputTokens": "cached_input_tokens",
         "outputTokens": "output_tokens"}


class AppServerError(RuntimeError):
    """Codex answered a request with an error."""

    def __init__(self, method: str, error):
        self.method, self.error = method, error if isinstance(error, dict) else {}
        super().__init__(f"Codex refused {method}: {self.error.get('message') or 'no reason given'}")


def exec_item(item: dict) -> dict:
    """An app-server thread item in the shape `codex exec --json` reports it."""
    kind, identifier = item.get("type"), item.get("id")
    status = item.get("status")
    status = "in_progress" if status == "inProgress" else status
    if kind == "agentMessage":
        return {"id": identifier, "type": "agent_message", "text": item.get("text") or ""}
    if kind == "reasoning":
        parts = item.get("summary") or item.get("content") or []
        return {"id": identifier, "type": "reasoning",
                "text": "\n\n".join(part for part in parts if isinstance(part, str))}
    if kind == "commandExecution":
        return {"id": identifier, "type": "command_execution", "command": item.get("command"),
                "aggregated_output": item.get("aggregatedOutput") or "", "exit_code": item.get("exitCode"),
                "status": status}
    if kind == "fileChange":
        changes = []
        for change in item.get("changes") or []:
            if isinstance(change, dict):
                value = change.get("kind")
                changes.append({"path": change.get("path"),
                                "kind": value.get("type") if isinstance(value, dict) else value})
        return {"id": identifier, "type": "file_change", "changes": changes, "status": status}
    if kind == "webSearch":
        return {"id": identifier, "type": "web_search", "query": item.get("query"),
                "action": item.get("action"), "results": item.get("results"), "status": status}
    if kind == "mcpToolCall":
        return {"id": identifier, "type": "mcp_tool_call", "server": item.get("server"),
                "tool": item.get("tool"), "status": status, "error": item.get("error")}
    if kind == "userMessage":
        parts = [part.get("text") for part in item.get("content") or []
                 if isinstance(part, dict) and part.get("type") == "text"]
        return {"id": identifier, "type": "user_message", "client_id": item.get("clientId"),
                "text": "\n".join(part for part in parts if isinstance(part, str))}
    if kind == "plan":
        return {"id": identifier, "type": "plan", "text": item.get("text") or ""}
    return {"id": identifier, "type": kind if isinstance(kind, str) else "unknown"}


class Translator:
    """App-server notifications as `codex exec --json` events, and their live deltas."""

    def __init__(self):
        self.usage: dict = {}

    def event(self, message: dict) -> dict | None:
        method, params = message.get("method"), message.get("params")
        params = params if isinstance(params, dict) else {}
        if method == "thread/tokenUsage/updated":
            total = (params.get("tokenUsage") or {}).get("total")
            if isinstance(total, dict):
                self.usage = {new: total[old] for old, new in USAGE.items()
                              if isinstance(total.get(old), int) and not isinstance(total.get(old), bool)}
            return None
        if method == "turn/started":
            return {"type": "turn.started"}
        if method in ("item/started", "item/completed") and isinstance(params.get("item"), dict):
            return {"type": "item.started" if method == "item/started" else "item.completed",
                    "item": exec_item(params["item"])}
        if method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            # A turn cut short or failed still spent what Codex last reported for the thread.
            usage = {"usage": dict(self.usage)} if self.usage else {}
            if turn.get("status") == "completed":
                return {"type": "turn.completed", **usage}
            if turn.get("status") == "failed":
                return {"type": "turn.failed", "error": turn.get("error") or {"message": "Codex reported a failed turn"},
                        **usage}
            return {"type": "turn.interrupted", **usage}
        if method == "error":
            error = params.get("error") if isinstance(params.get("error"), dict) else {}
            # A retried stream error is progress, not the turn's failure.
            return {"type": "retry" if params.get("willRetry") else "error", "message": error.get("message"),
                    "codex_error_info": error.get("codexErrorInfo")}
        if method == "matharcs/skipped":
            return {"type": "error", "message": "A Codex message larger than 64 MB was dropped"}
        return None

    @staticmethod
    def delta(message: dict) -> dict | None:
        kind, params = DELTAS.get(message.get("method")), message.get("params")
        if kind and isinstance(params, dict) and isinstance(params.get("delta"), str):
            return {"id": params.get("itemId"), "kind": kind, "text": params["delta"]}
        return None


class AppServer:
    """A bounded JSON-RPC client over one `codex app-server` process's stdin and stdout."""

    def __init__(self, process, on_notification):
        self.process, self.on_notification = process, on_notification
        self.pending: dict[int, queue.Queue] = {}
        self.sequence, self.closed = 0, False
        self.lock, self.write_lock = threading.Lock(), threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True, name="codex-app-server")
        self.reader.start()

    def _read(self):
        stream = self.process.stdout
        try:
            while line := stream.readline(MESSAGE_LIMIT + 1):
                if len(line) > MESSAGE_LIMIT and not line.endswith(b"\n"):
                    while line and not line.endswith(b"\n"):
                        line = stream.readline(MESSAGE_LIMIT + 1)
                    self.on_notification({"method": "matharcs/skipped"})
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "method" in message and "id" in message:
                    # Approvals and questions: approval policy "never" asks for none. Answer any
                    # that still arrives, so a turn can never wait on a person who is not there.
                    self._send({"id": message["id"], "error": {
                        "code": -32601, "message": "MathARCS answers no interactive requests"}})
                elif "id" in message:
                    with self.lock:
                        waiter = self.pending.pop(message["id"], None)
                    if waiter is not None:
                        waiter.put(message)
                elif isinstance(message.get("method"), str):
                    self.on_notification(message)
        except (OSError, ValueError):
            pass
        finally:
            with self.lock:
                waiters, self.pending, self.closed = list(self.pending.values()), {}, True
            for waiter in waiters:
                waiter.put(None)

    def request(self, method: str, params: dict, timeout: float) -> dict:
        waiter: queue.Queue = queue.Queue(maxsize=1)
        with self.lock:
            if self.closed:
                raise ConnectionError(f"Codex app-server exited before {method}")
            self.sequence += 1
            identifier = self.sequence
            self.pending[identifier] = waiter
        self._send({"id": identifier, "method": method, "params": params})
        try:
            message = waiter.get(timeout=max(timeout, 0.01))
        except queue.Empty:
            with self.lock:
                self.pending.pop(identifier, None)
            raise TimeoutError(f"Codex did not answer {method} in time") from None
        if message is None:
            raise ConnectionError(f"Codex app-server exited during {method}")
        if "error" in message:
            raise AppServerError(method, message["error"])
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str):
        self._send({"method": method})

    def _send(self, message: dict):
        data = (json.dumps(message) + "\n").encode()
        with self.write_lock:
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def close(self):
        """Closing stdin ends the app-server, which stops the commands it started."""
        with self.write_lock:
            try:
                self.process.stdin.close()
            except OSError:
                pass
