"""Messages a person sends one seat of a team, from that seat's window.

The browser appends each message to the run's inbox file; only the campaign's owner thread
records messages in the run. A message reaches its seat once: steered into the turn that is
running (confirmed when Codex shows it in the conversation), or placed in the seat's next
prompt. Every delivery is recorded with its turn, and a run that had any says so beside its
outcome: its results were not produced without human input.
"""

from __future__ import annotations

import fcntl
import json
from pathlib import Path

from matharcs.models import Run, now, uid
from matharcs.storage.core import safe_path

INBOX = "operator-messages.jsonl"
TEXT_LIMIT = 8000


def append(run_dir: Path, seat: str, text: str) -> dict:
    """Queue a message for a seat (any process; it changes no run state)."""
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        raise ValueError("Write a message first")
    if len(text) > TEXT_LIMIT:
        raise ValueError(f"A message holds at most {TEXT_LIMIT} characters")
    entry = {"id": uid("msg"), "seat": seat, "text": text, "at": now()}
    with (run_dir / INBOX).open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        stream.flush()
    return entry


def read(run_dir: Path, offset: int = 0) -> tuple[list[dict], int]:
    """Complete inbox entries from a byte offset, and the offset after them."""
    path = run_dir / INBOX
    if not path.is_file():
        return [], offset
    with path.open("rb") as stream:
        stream.seek(offset)
        data = stream.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    entries = []
    for line in data[: end + 1].splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and all(isinstance(entry.get(key), str) for key in ("id", "seat", "text", "at")):
            entries.append(entry)
    return entries, offset + end + 1


def arriving(run_dir: Path, seat: str, offset: int):
    """What the transport steers into a running turn: messages after the turn's prompt was made.

    Read-only, so it is safe on a worker thread; checks the inbox size before reading it."""
    path, seen = run_dir / INBOX, {"size": offset}

    def steering() -> list[dict]:
        try:
            size = path.stat().st_size
        except OSError:
            return []
        if size == seen["size"]:
            return []
        entries, _ = read(run_dir, offset)
        seen["size"] = size
        return [{"id": entry["id"], "text": entry["text"]} for entry in entries if entry["seat"] == seat]

    return steering


def ingest(run_dir: Path, run: Run) -> int:
    """Record new inbox messages in the run (owner thread); returns the offset read to."""
    team = run.native.solve_team
    known = {message["id"] for message in team.operator_messages}
    entries, offset = read(run_dir)
    for entry in entries:
        if entry["id"] not in known:
            team.operator_messages.append({**{key: entry[key] for key in ("id", "seat", "text", "at")},
                                           "delivered": None})
            known.add(entry["id"])
    return offset


def for_prompt(run_dir: Path, run: Run, attempt: dict) -> str:
    """Place a seat's waiting messages in the prompt of its next turn (owner thread)."""
    attempt["inbox_offset"] = ingest(run_dir, run)
    waiting = [message for message in run.native.solve_team.operator_messages
               if message["seat"] == attempt["worker_id"] and not message["delivered"]]
    for message in waiting:
        message["delivered"] = {"how": "prompt", "turn": attempt["directory"], "at": now()}
    if not waiting:
        return ""
    lines = "\n".join(f"- ({message['at']}) {message['text']}" for message in waiting)
    return ("\nMessages from the person running this experiment, sent to you while you worked "
            "(oldest first). Take them as their direction for your work:\n" + lines + "\n")


def confirm(run_dir: Path, run: Run, receipt: dict) -> int:
    """Record the messages Codex showed in a finished turn (owner thread)."""
    path = safe_path(run_dir, receipt["directory"]) / "steer.jsonl"
    if not path.is_file():
        return 0
    ingest(run_dir, run)
    known = {message["id"]: message for message in run.native.solve_team.operator_messages}
    count = 0
    for line in path.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = known.get(entry.get("id")) if isinstance(entry, dict) else None
        if message is not None and not message["delivered"] and message["seat"] == receipt["worker_id"]:
            message["delivered"] = {"how": "steer", "turn": receipt["directory"], "at": entry.get("at") or now()}
            count += 1
    return count


def delivered(run: Run) -> int:
    """How many human messages reached the team's agents."""
    return sum(bool(message.get("delivered")) for message in run.native.solve_team.operator_messages)
