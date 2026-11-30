"""One team seat's window: its turns, a live transcript and a read-only view of its workspace.

Everything here reads files the run already writes; nothing starts or changes research.
Agent output and workspace files are untrusted data: they are returned as text, never markup.
"""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from pathlib import Path, PurePosixPath

from matharcs.config import Config
from matharcs.models import Run
from matharcs.providers.codex import provider_error
from matharcs.providers.response_tools import person_message
from matharcs.solve import messages
from matharcs.solve.dispatch import seat_worker
from matharcs.storage.core import Store, safe_path

SUPERVISOR = "supervisor"
FILE_LIMIT = 1_000_000  # bytes of one file shown in the viewer
ENTRY_LIMIT = 2_000  # entries listed for one directory
TEXT_LIMIT = 20_000  # characters of one message or command output in the stream
PROMPT_LIMIT = 200_000  # characters of the controller's prompt for one turn
READ_LIMIT = 4_000_000  # bytes of an event log read per request


def clip(value, limit=TEXT_LIMIT) -> tuple[str, bool]:
    text = value if isinstance(value, str) else "" if value is None else str(value)
    return (text[:limit], True) if len(text) > limit else (text, False)


def text(value, limit=TEXT_LIMIT) -> str:
    return clip(value, limit)[0]


def counts(value) -> dict:
    return {k: v for k, v in (value or {}).items() if isinstance(v, int) and not isinstance(v, bool)} \
        if isinstance(value, dict) else {}


def shown_path(value, workspace: Path) -> str:
    """A path as the window links it: relative to the workspace when it lies inside."""
    if not isinstance(value, str):
        return ""
    path = PurePosixPath(value)
    if path.is_absolute():
        try:
            return str(path.relative_to(PurePosixPath(workspace)))
        except ValueError:
            return value
    return value


# ---------- Codex turns ----------

def codex_item(item: dict, workspace: Path) -> dict | None:
    kind, status = item.get("type"), item.get("status")
    status = status if isinstance(status, str) else None
    if kind == "agent_message":
        return {"type": "message", "text": text(item.get("text"))}
    if kind == "reasoning":
        return {"type": "reasoning", "text": text(item.get("text"))}
    if kind == "command_execution":
        command = item.get("command")
        command = " ".join(map(str, command)) if isinstance(command, list) else text(command, 4000)
        output, cut = clip(item.get("aggregated_output"))
        code = item.get("exit_code")
        return {"type": "command", "command": command[:4000], "output": output, "truncated": cut,
                "exit_code": code if isinstance(code, int) and not isinstance(code, bool) else None,
                "status": status}
    if kind == "file_change":
        changes = [{"path": shown_path(change.get("path"), workspace), "kind": text(change.get("kind"), 40)}
                   for change in item.get("changes") or [] if isinstance(change, dict)]
        return {"type": "file_change", "changes": changes[:200], "status": status}
    if kind == "web_search":
        return {"type": "search", "query": text(item.get("query"), 1000)}
    if kind == "mcp_tool_call":
        return {"type": "tool", "name": text(f"{item.get('server', '')}.{item.get('tool', '')}", 200),
                "status": status}
    if kind == "todo_list":
        items = [{"text": text(entry.get("text"), 500), "done": bool(entry.get("completed"))}
                 for entry in item.get("items") or [] if isinstance(entry, dict)]
        return {"type": "plan", "items": items[:100]}
    if kind == "error":
        return {"type": "error", "text": text(item.get("message"))}
    if kind == "user_message":
        # A person's message steered into the turn; the turn's own prompt is shown apart.
        return {"type": "user", "text": text(item.get("text"))} if item.get("client_id") else None
    if kind == "plan":
        return {"type": "plan_text", "text": text(item.get("text"))}
    return {"type": "other", "label": text(kind, 100)}


def codex_entries(event: dict, workspace: Path) -> list[dict]:
    kind = event.get("type")
    if kind == "turn.started":
        return [{"type": "turn", "status": "started"}]
    if kind == "turn.completed":
        return [{"type": "turn", "status": "completed", "usage": counts(event.get("usage"))}]
    if kind in {"turn.failed", "error"}:
        return [{"type": "error", "text": text(provider_error(event) or kind)}]
    if kind == "retry":
        return [{"type": "retry", "text": text(event.get("message"), 2000)}]
    item = event.get("item")
    if kind not in {"item.started", "item.updated", "item.completed"} or not isinstance(item, dict):
        return []
    entry = codex_item(item, workspace)
    if entry is None:
        return []
    entry["id"] = text(item.get("id"), 200)
    entry["phase"] = kind.split(".", 1)[1]
    return [entry]


def read_lines(path: Path, after: int) -> tuple[list[bytes], int, bool]:
    """Complete lines from a byte offset of a log that may still be growing."""
    if not path.is_file():
        return [], 0, True
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        after = after if 0 <= after <= size else 0
        stream.seek(after)
        data = stream.read(READ_LIMIT)
        end = data.rfind(b"\n")
        if end < 0 and len(data) == READ_LIMIT:
            # One event larger than a whole read: skip it rather than stall on it.
            while chunk := stream.read(1 << 20):
                index = chunk.find(b"\n")
                if index >= 0:
                    skipped = stream.tell() - len(chunk) + index + 1
                    return [b'{"type": "matharcs.skipped"}'], skipped, skipped >= size
            return [], size, True
    if end < 0:
        return [], after, after >= size
    following = after + end + 1
    return data[: end + 1].splitlines(), following, following >= size


# ---------- Responses API turns ----------

def response_item(item: dict, outputs: dict) -> list[dict]:
    kind, identifier = item.get("type"), text(item.get("id"), 200)
    if kind == "reasoning":
        parts = [part.get("text") for part in item.get("summary") or [] if isinstance(part, dict)]
        body = "\n\n".join(part for part in parts if isinstance(part, str))
        return [{"type": "reasoning", "id": identifier, "text": text(body)}] if body else []
    if kind == "message":
        parts = [part.get("text") for part in item.get("content") or [] if isinstance(part, dict)]
        body = "\n\n".join(part for part in parts if isinstance(part, str))
        return [{"type": "message", "id": identifier, "text": text(body)}]
    if kind == "function_call":
        output, cut = clip(outputs.get(item.get("call_id")))
        return [{"type": "tool", "id": identifier, "name": text(item.get("name"), 200),
                 "arguments": text(item.get("arguments"), 4000), "output": output, "truncated": cut}]
    if kind == "web_search_call":
        action = item.get("action") if isinstance(item.get("action"), dict) else {}
        return [{"type": "search", "id": identifier, "query": text(action.get("query"), 1000)}]
    if kind == "code_interpreter_call":
        logs = [part.get("logs") for part in item.get("outputs") or [] if isinstance(part, dict)]
        output, cut = clip("\n".join(log for log in logs if isinstance(log, str)))
        return [{"type": "command", "id": identifier, "command": text(item.get("code"), 4000),
                 "language": "python", "output": output, "truncated": cut,
                 "status": text(item.get("status"), 40) or None}]
    return [{"type": "other", "id": identifier, "label": text(kind, 100)}]


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


# A response is saved as created (queued, no output yet) and again as polled: keep the fuller copy.
PROGRESS = {"queued": 0, "in_progress": 1}


def fuller(candidate: dict, current: dict | None) -> bool:
    def rank(value):
        return PROGRESS.get(value.get("status"), 2), len(value.get("output") or [])
    return current is None or rank(candidate) >= rank(current)


def person_texts(request) -> list[str]:
    """A person's messages in a saved hosted request (with tool results, or replayed on resume)."""
    items = request.get("input") if isinstance(request, dict) else None
    return [item["content"][0]["text"] for item in items if person_message(item)] if isinstance(items, list) else []


def response_entries(directory: Path) -> list[dict]:
    """The hosted conversation of one turn, ordered as the provider created it."""
    responses = {}
    files = [*sorted((directory / "tool-responses").glob("*.json")),
             *sorted((directory / "tool-continuations").glob("*/response.json")), directory / "response.json"]
    for path in files:
        data = read_json(path) if path.is_file() else None
        if isinstance(data, dict) and isinstance(data.get("id"), str) and fuller(data, responses.get(data["id"])):
            responses[data["id"]] = data
    # Each person's message shows before the reply that first read it.
    told = {}
    for path in sorted((directory / "tool-continuations").glob("*/request.json")):
        child = read_json(path.parent / "response.json")
        if isinstance(child, dict) and isinstance(child.get("id"), str):
            told[child["id"]] = person_texts(read_json(path))
    outputs = {}
    for path in sorted((directory / "tool-continuations").glob("*/request.json")):
        data = read_json(path)
        for item in (data or {}).get("input") or [] if isinstance(data, dict) else []:
            if isinstance(item, dict) and item.get("type") == "function_call_output":
                outputs[item.get("call_id")] = item.get("output")
    # A resumed turn sends again what went with a cancelled reply.
    entries = [{"type": "user", "text": text(value), "replayed": True}
               for value in person_texts(read_json(directory / "request.json"))]
    ordered = sorted(responses.values(), key=lambda value: value.get("created_at") or 0)
    for response in ordered:
        entries.extend({"type": "user", "text": text(value)} for value in told.get(response["id"], []))
        for item in response.get("output") or []:
            if isinstance(item, dict):
                entries.extend(response_item(item, outputs))
        error = response.get("error")
        if isinstance(error, dict) and error.get("message"):
            entries.append({"type": "error", "text": text(error["message"])})
    return entries


# ---------- Workspace ----------

def entry_kind(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "link"
    return "other"


def browse(root: Path, relative: str) -> dict:
    """List a directory or read a file below root, never following a symbolic link.

    An agent can plant links in its workspace (to ~/.ssh, say); a link is shown with its
    target as text and is never opened.
    """
    path = PurePosixPath(relative or ".")
    if path.is_absolute() or any(part in {"..", ""} for part in path.parts) or "\x00" in relative:
        raise ValueError("Invalid workspace path")
    parts = [part for part in path.parts if part != "."]
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            following = os.open(part, flags | os.O_DIRECTORY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        shown = "/".join(parts)
        if parts:
            info = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                return {"type": "link", "path": shown, "target": text(os.readlink(parts[-1], dir_fd=descriptor), 4000)}
            if stat.S_ISREG(info.st_mode):
                return read_file(descriptor, parts[-1], shown)
            if not stat.S_ISDIR(info.st_mode):
                return {"type": "other", "path": shown, "size": info.st_size}
            following = os.open(parts[-1], flags | os.O_DIRECTORY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        entries = []
        with os.scandir(descriptor) as listing:
            for entry in listing:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append({"name": entry.name, "type": entry_kind(info.st_mode),
                                "size": info.st_size, "modified": info.st_mtime})
                if len(entries) > ENTRY_LIMIT:
                    break
        entries.sort(key=lambda item: (item["type"] != "dir", item["name"].lower()))
        return {"type": "dir", "path": shown, "entries": entries[:ENTRY_LIMIT],
                "truncated": len(entries) > ENTRY_LIMIT}
    except FileNotFoundError:
        return {"type": "missing", "path": "/".join(parts)}
    except NotADirectoryError:
        raise ValueError("A path component is not a directory") from None
    except OSError as error:
        if error.errno == getattr(os, "ELOOP", 40):
            raise ValueError("Symbolic links are not followed") from None
        raise
    finally:
        os.close(descriptor)


def read_file(directory: int, name: str, shown: str) -> dict:
    # O_NONBLOCK: a file swapped for a FIFO after the check must not block this thread.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(name, flags, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return {"type": "other", "path": shown, "size": info.st_size}
        data = stream.read(FILE_LIMIT + 1)
    binary = b"\x00" in data[:8192]
    return {"type": "file", "path": shown, "size": info.st_size, "modified": info.st_mtime,
            "binary": binary, "truncated": len(data) > FILE_LIMIT,
            "text": None if binary else data[:FILE_LIMIT].decode("utf-8", errors="replace")}


# ---------- Seats ----------

class AgentWindows:
    def __init__(self, store: Store, busy=lambda run_id: False):
        self.store, self.busy = store, busy
        self.cache: dict[str, tuple] = {}
        self.lock = threading.Lock()

    def _team(self, run_id: str):
        run = self.store.load(run_id)
        if not run.workflow.team:
            raise ValueError("Agent windows exist for Solve and Formalize runs")
        config = Config.model_validate(run.config)
        return run, config, config.team(run.workflow)

    @staticmethod
    def _seat(run: Run, config: Config, settings, seat: str) -> dict:
        slots = {slot.id: slot for slot in settings.agent_slots}
        if seat == SUPERVISOR:
            first = settings.agent_slots[0] if settings.agent_slots else None
            backend = settings.supervisor_backend or (first.backend if first else config.backend)
            agent = settings.supervisor if settings.supervisor_backend else (first.agent if first else None)
            label, state = None, "running" if any(
                a.get("role") == "supervision" for a in run.native.solve_team.active_attempts) else "idle"
        else:
            worker = run.native.solve_team.workers.get(seat)
            planned = {seat_worker(index, slot): slot for index, slot in enumerate(settings.agent_slots)}
            if worker is None and seat not in planned:
                raise ValueError("No such seat in this run")
            # A seat the supervisor has not used yet is idle; a message waits for its first prompt.
            slot = slots.get(worker.slot_id) if worker else planned[seat]
            backend = slot.backend if slot else config.backend
            agent, label = (slot.agent if slot else None), (slot.label if slot else None)
            state = worker.state if worker else "idle"
        return {
            "id": seat, "label": label or seat, "agent": agent, "role": "supervision" if seat == SUPERVISOR else "research",
            "kind": "responses" if backend.mode == "chat" else "codex", "model": backend.model,
            "reasoning_effort": backend.reasoning_effort, "state": state,
            "workspace": "workspace" if seat == "primary" else f"solve-workspaces/{seat}",
        }

    @staticmethod
    def _turns(run: Run, seat: str) -> list[dict]:
        turns, seen = [], set()
        for item in run.native.history:
            if item.get("worker_id") != seat or not item.get("answer"):
                continue
            directory = str(PurePosixPath(item["answer"]).parent)
            if directory in seen:
                continue
            seen.add(directory)
            turns.append({"id": directory, "mode": item.get("mode") or run.mode, "started_at": item.get("source_observed_at"),
                          "status": item.get("status"), "running": False, "usage": counts(item.get("usage")),
                          "seconds": item.get("invocation_seconds")})
        for attempt in run.native.solve_team.active_attempts:
            if attempt.get("worker_id") == seat and attempt["directory"] not in seen:
                seen.add(attempt["directory"])
                turns.append({"id": attempt["directory"], "mode": attempt.get("mode") or run.mode,
                              "started_at": attempt.get("started_at"), "status": "RUNNING", "running": True,
                              "usage": {}, "seconds": None})
        return turns

    def seats(self, run_id: str) -> dict:
        run, config, settings = self._team(run_id)
        planned = [seat_worker(index, slot) for index, slot in enumerate(settings.agent_slots)]
        ids = [*planned, *(w for w in run.native.solve_team.workers if w not in planned), SUPERVISOR]
        seats = []
        for seat in ids:
            info = self._seat(run, config, settings, seat)
            turns = self._turns(run, seat)
            seats.append({**info, "turns": len(turns), "running": any(turn["running"] for turn in turns)})
        return {"run_id": run.id, "workflow": run.workflow.value, "busy": self.busy(run.id), "seats": seats}

    def seat(self, run_id: str, seat: str) -> dict:
        run, config, settings = self._team(run_id)
        title = run.problem.title if run.problem else run.id
        return {**self._seat(run, config, settings, seat), "run_id": run.id, "workflow": run.workflow.value,
                "title": title, "run_state": run.state.value, "busy": self.busy(run.id),
                "turns": self._turns(run, seat), "messages": self._messages(run, seat), "now": time.time()}

    def events(self, run_id: str, seat: str, turn: str, after: int, live: int | None = None) -> dict:
        run, config, settings = self._team(run_id)
        info = self._seat(run, config, settings, seat)
        record = next((item for item in self._turns(run, seat) if item["id"] == turn), None)
        if record is None:
            raise ValueError("No such turn for this seat")
        run_dir = self.store.run_dir(run_id)
        directory = safe_path(run_dir, turn)
        # A cursor of 0 is a first read, which starts with the controller's prompt; after that
        # it counts what was already sent, plus one (log bytes, or hosted transcript entries).
        entries = []
        if after == 0:
            prompt, cut = clip(self._text(directory / "prompt.md"), PROMPT_LIMIT)
            entries.append({"type": "prompt", "text": prompt, "truncated": cut})
        sent = max(after - 1, 0)
        if record["mode"] == "chat":
            transcript = self._responses(directory)
            entries += transcript[sent:]
            sent, complete = len(transcript), True
        else:
            workspace = safe_path(run_dir, info["workspace"])
            lines, sent, complete = read_lines(directory / "codex.events.jsonl", sent)
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    if event.get("type") == "matharcs.skipped":
                        entries.append({"type": "error", "text": "An event larger than 4 MB was not shown"})
                    entries.extend(codex_entries(event, workspace))
        result = {"entries": entries, "next": sent + 1, "running": record["running"]}
        if live is not None and record["mode"] != "chat":
            lines, offset, _ = read_lines(directory / "codex.live.jsonl", live)
            deltas = []
            for line in lines:
                try:
                    delta = json.loads(line)
                except ValueError:
                    continue
                if isinstance(delta, dict) and isinstance(delta.get("text"), str):
                    deltas.append({"id": text(delta.get("id"), 200), "kind": text(delta.get("kind"), 20),
                                   "text": delta["text"]})
            result.update(deltas=deltas, live_next=offset)
        if complete and not record["running"]:
            receipt = read_json(directory / "receipt.json") or {}
            outcome = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
            result["end"] = {"status": record["status"], "usage": record["usage"],
                             "seconds": record["seconds"], "error": text(outcome.get("error"), 5000) or None}
        return result

    def send(self, run_id: str, seat: str, text_value: str) -> dict:
        run, config, settings = self._team(run_id)
        self._seat(run, config, settings, seat)
        entry = messages.append(self.store.run_dir(run_id), seat, text_value)
        return {**entry, "delivered": None}

    def _messages(self, run: Run, seat: str) -> list[dict]:
        run_dir = self.store.run_dir(run.id)
        recorded = {message["id"]: message.get("delivered") for message in run.native.solve_team.operator_messages}
        # Confirmed in the running turn, before the campaign applies that turn's receipt.
        live = {}
        for attempt in run.native.solve_team.active_attempts:
            path = safe_path(run_dir, attempt["directory"]) / "steer.jsonl"
            if attempt.get("worker_id") != seat or not path.is_file():
                continue
            for line in path.read_text().splitlines():
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    live[entry.get("id")] = {"how": "steer", "turn": attempt["directory"], "at": entry.get("at")}
        entries, _ = messages.read(run_dir)
        return [{"id": entry["id"], "text": entry["text"], "at": entry["at"],
                 "delivered": recorded.get(entry["id"]) or live.get(entry["id"])}
                for entry in entries if entry["seat"] == seat]

    def files(self, run_id: str, seat: str, path: str) -> dict:
        run, config, settings = self._team(run_id)
        info = self._seat(run, config, settings, seat)
        root = safe_path(self.store.run_dir(run_id), info["workspace"])
        if not root.is_dir():
            return {"type": "missing", "path": path, "now": time.time()}
        return {**browse(root, path), "now": time.time()}

    @staticmethod
    def _text(path: Path) -> str:
        try:
            with path.open("rb") as stream:
                return stream.read(PROMPT_LIMIT + 1).decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _responses(self, directory: Path) -> list[dict]:
        """Parsed once per change: a long hosted turn keeps many large response files."""
        files = [*(directory / "tool-responses").glob("*.json"), *(directory / "tool-continuations").glob("*/*.json"),
                 directory / "response.json"]
        signature = tuple(sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files if p.is_file()))
        key = str(directory)
        with self.lock:
            cached = self.cache.get(key)
            if cached and cached[0] == signature:
                return cached[1]
        entries = response_entries(directory)
        with self.lock:
            if len(self.cache) > 64:
                self.cache.clear()
            self.cache[key] = (signature, entries)
        return entries
