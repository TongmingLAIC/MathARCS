"""Durable team invocations, sessions, and transport-level recovery.

Only invocation runs in backend threads. Preparing or remembering an attempt is
an owner-thread operation; backend callbacks write files, never Run state.
"""

from __future__ import annotations

import json
import time
from copy import copy
from dataclasses import asdict

from matharcs.config import Config
from matharcs.formalize import lean
from matharcs.formalize import submission as formal_submission
from matharcs.models import FormalizationInput, digest, now, uid
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.providers.codex import NativeWorkBackend
from matharcs.runtime.milestones import read_milestone
from matharcs.runtime.prompts import milestone_schema
from matharcs.runtime.resources import formal_admission
from matharcs.solve import messages
from matharcs.solve.board import Message
from matharcs.solve.bulletin.contracts import BoardEvent
from matharcs.solve.contracts import Supervision
from matharcs.solve.routes import attempt_config, route_fingerprint, route_metadata, team_of
from matharcs.storage.core import atomic_write, json_text, safe_path

# A hosted (Responses API) conversation has no compaction: every reply rereads all of it. Once
# one reply read this many input tokens, or the provider refused the conversation's length, the
# agent's next call starts a new conversation. Solve prompts carry what it needs: each
# supervision prompt is a full snapshot, and a seat's new conversation imports its saved answers.
# The limit sits well below where a provider refused (about 850k) yet lets a conversation run
# several calls: a fresh supervision call already reads 100-170k, and continuing is mostly cached.
CONVERSATION_TOKENS = 500_000


def conversation_end(path) -> str | None:
    """Why the hosted conversation that a saved response belongs to should not go on, if so."""
    try:
        response = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(response, dict):
        return None
    error = response.get("error") if isinstance(response.get("error"), dict) else {}
    if error.get("code") == "context_length_exceeded":
        return "refused"
    tokens = (response.get("usage") or {}).get("input_tokens") if isinstance(response.get("usage"), dict) else None
    if type(tokens) is int and tokens >= CONVERSATION_TOKENS:
        return "large"
    return None


def bounded_backend(config, engine):
    """Native shell/search/memory survive; nested spawning cannot evade the seat count."""
    settings = config.backend.model_copy(deep=True)
    settings.native_multi_agent = False
    return engine.backend(config, settings)


class SolveAttempts:
    def __init__(self, engine, abort):
        self.engine, self.store, self.abort = engine, engine.store, abort

    def path(self, run, relative):
        return safe_path(self.store.run_dir(run.id), relative)

    def cancelled(self, run, config=None):
        # The research deadline closes admissions, never an in-flight turn.
        return self.abort.is_set() or self.engine._stop_file(run).exists()

    def prepare(self, run, worker=None):
        task_id = uid("task")
        identifier = worker.id if worker else "supervisor"
        workspace = "workspace" if identifier == "primary" else f"solve-workspaces/{identifier}"
        attempt = {
            "task_id": task_id,
            "worker_id": identifier,
            "group": worker.group if worker else "supervision",
            "workspace": workspace,
            "directory": f"tasks/{task_id}/{uid('attempt')}",
            "role": "research" if worker else "supervision",
            "started_at": now(),
        }
        config = Config.model_validate(run.config)
        team = team_of(run, config)
        slot_id = worker.slot_id if worker else (
            team.agent_slots[0].id if team.agent_slots else None
        )
        if worker is None and team.supervisor_backend is not None:
            backend = team.supervisor_backend
            attempt.update(
                route_kind="supervisor", slot_id=None, mode=backend.mode, model=backend.model,
                provider=backend.provider or backend.mode,
                codex_auth=backend.codex_auth if backend.mode == "codex" else None,
                route_sha256=route_fingerprint(backend),
            )
        elif team.agent_slots:
            attempt.update(route_metadata(config, team, slot_id))
        else:
            attempt.update(mode=run.mode, model=config.backend.model,
                           provider=config.backend.provider or run.mode)
        root = self.path(run, workspace)
        root.mkdir(parents=True, exist_ok=True)
        safe_path(root, "outbox").mkdir(exist_ok=True)
        safe_path(root, "outbox-events").mkdir(exist_ok=True)
        safe_path(root, "submissions").mkdir(exist_ok=True)
        atomic_write(safe_path(root, "problem.json"), json_text(run.problem))
        atomic_write(safe_path(root, "milestone.schema.json"), json_text(milestone_schema()))
        atomic_write(
            safe_path(root, "board-message.schema.json"), json_text(Message.model_json_schema())
        )
        atomic_write(safe_path(root, "board-event.schema.json"), json_text(BoardEvent.model_json_schema()))
        atomic_write(
            safe_path(root, "supervision.schema.json"), json_text(Supervision.model_json_schema())
        )
        run.native.solve_team.active_attempts.append(attempt)
        if worker:
            worker.state = "running"
        self.store.save(run, "solve_agent_started", **attempt)
        return attempt

    def _session(self, run, attempt):
        team = run.native.solve_team
        suffix = "response_id" if attempt.get("mode", run.mode) == "chat" else "session_id"
        if attempt["role"] == "supervision":
            return getattr(team, f"supervisor_{suffix}")
        return getattr(team.workers[attempt["worker_id"]], suffix)

    def renew(self, run, role, worker_id=None) -> bool:
        """Before a call is prepared: start a new hosted conversation if the last one is spent."""
        team = run.native.solve_team
        owner, field = (team, "supervisor_response_id") if role == "supervision" else (
            team.workers[worker_id], "response_id")
        if not getattr(owner, field):
            return False
        last = next((h for h in reversed(run.native.history) if h.get("role") == role
                     and (role == "supervision" or h.get("worker_id") == worker_id)), None)
        if last is None or last.get("mode", run.mode) != "chat" or not last.get("events"):
            return False
        reason = conversation_end(self.path(run, last["events"]))
        # After a deadline overrun the prompt asks for the checkpoint from this very conversation.
        if reason is None or (reason == "large" and last.get("overran_deadline")):
            return False
        setattr(owner, field, None)
        self.store.save(run, "solve_conversation_renewed", role=role, worker_id=worker_id,
                        reason="the provider refused its length" if reason == "refused"
                        else f"a reply read at least {CONVERSATION_TOKENS} input tokens",
                        previous_task_id=last.get("task_id"))
        return True

    def refused_length(self, run, receipt) -> bool:
        """A hosted call that continued a conversation the provider found too long."""
        if receipt.get("mode", run.mode) != "chat":
            return False
        directory = self.path(run, receipt["directory"])
        try:
            continued = json.loads((directory / "request.json").read_text()).get("previous_response_id")
        except (OSError, ValueError, AttributeError):
            return False
        return bool(continued) and conversation_end(directory / "response.json") == "refused"

    def remember(self, run, attempt):
        path = self.path(run, attempt["directory"] + "/session.json")
        if not path.exists():
            return False
        value = json.loads(path.read_text())["id"]
        team = run.native.solve_team
        suffix = "response_id" if attempt.get("mode", run.mode) == "chat" else "session_id"
        if attempt["role"] == "supervision":
            field, owner = f"supervisor_{suffix}", team
        else:
            field, owner = suffix, team.workers[attempt["worker_id"]]
        changed = getattr(owner, field) != value
        setattr(owner, field, value)
        return changed

    def check_formalization(self, run, config, workspace, directory, payload) -> dict:
        """Freeze the listed Lean files and run the controller's own check on those bytes."""
        submission = formal_submission.capture(workspace, FormalizationInput.model_validate(payload))
        formal_submission.write_snapshot(directory / "formal-snapshot", submission)
        with formal_admission(self.store, run, config, lambda: self.cancelled(run)) as admitted:
            submission.receipt = lean.check_submission(
                self.store, run.id, config.formalize.lean, submission,
                problem_sha256=digest(run.problem.statement),
                cancelled=lambda: self.cancelled(run),
            ) if admitted else {
                "status": "CANCELLED", "checked_at": now(),
                "submission_sha256": lean.submission_hash(submission),
                "reason": "The Lean check was cancelled while waiting for resources",
                "statement_alignment": "NOT_CERTIFIED",
            }
        return submission.model_dump(mode="json")

    def invoke(self, run, attempt, prompt, config, *, recover=False):
        """No Run mutation here: this method also executes in worker threads."""
        directory = self.path(run, attempt["directory"])
        workspace = self.path(run, attempt["workspace"])
        atomic_write(directory / "prompt.md", prompt)
        atomic_write(directory / "turn.json", json_text(attempt))
        team = team_of(run, config)
        selected_config = attempt_config(config, attempt, team)
        backend = bounded_backend(selected_config, self.engine)
        if hasattr(backend, "local_tools"):
            from matharcs.solve.board import SolveBoard
            from matharcs.solve.board_tools import BoardTools

            # Even an injected/shared transport gets attempt-local capabilities;
            # concurrent workers must not overwrite each other's board identity.
            backend = copy(backend)
            backend.local_tools = BoardTools(
                SolveBoard(self.store, run.id), attempt["worker_id"], attempt["group"], workspace,
                task_id=attempt["task_id"],
            )
        timeout = float("inf")
        if attempt["role"] == "supervision":
            if team.supervisor_timeout_seconds is not None:
                timeout = team.supervisor_timeout_seconds
        elif selected_config.backend.native_turn_timeout_seconds is not None:
            timeout = selected_config.backend.native_turn_timeout_seconds
        started = time.monotonic()
        kwargs = {
            "cancelled": lambda: self.cancelled(run),
            "on_session": lambda value: atomic_write(
                directory / "session.json", json_text({"id": value})
            ),
        }
        if getattr(backend, "capabilities", dict)().get("steering"):
            kwargs["steering"] = messages.arriving(
                self.store.run_dir(run.id), attempt["worker_id"], attempt.get("inbox_offset", 0))
        try:
            if recover:
                kwargs.pop("steering", None)
                result = backend.recover_native(directory, timeout, **kwargs)
            else:
                result = backend.invoke_native(
                    prompt,
                    directory,
                    workspace,
                    timeout,
                    session_id=self._session(run, attempt),
                    **kwargs,
                )
        except Exception as exc:
            result = BackendResult(
                BackendStatus.FAILED,
                invoked=True,
                error=f"Agent transport error: {type(exc).__name__}: {exc}",
            )
        milestone, error, formal = None, None, None
        if result.status == BackendStatus.COMPLETED and attempt["role"] == "research":
            try:
                snapshot = run.model_copy(update={
                    "task_id": attempt["task_id"], "mode": selected_config.backend.mode,
                })
                milestone = read_milestone(snapshot, workspace, result.text)
                if milestone and milestone["kind"] == "formalization":
                    formal = self.check_formalization(
                        run, config, workspace, directory, milestone["formalization"]
                    )
            except (ValueError, OSError) as exc:
                # The answer and files are kept; the worker corrects the milestone next turn.
                milestone, error = None, str(exc)
        receipt = {
            **attempt,
            "result": asdict(result),
            "milestone": milestone,
            "formal": formal,
            "checkpoint_error": error,
            "steering": run.native.steering,
            "source_observed_at": attempt["started_at"],
            "invocation_seconds": round(time.monotonic() - started, 3),
            "team_worker": True,
        }
        # Ended by its own deadline rather than by a stop: the conversation is intact.
        # A call read back on resume gets a fresh deadline and is treated the same way.
        receipt["overran_deadline"] = bool(
            attempt["role"] == "supervision" and timeout != float("inf")
            and result.status == BackendStatus.INTERRUPTED
            and time.monotonic() - started >= timeout and not self.cancelled(run))
        if recover and result.runtime.get("creation_status") == "not_submitted":
            # An older receipt conservatively marked a pre-connection failure as
            # pending. Resolve it once; explicit resume may schedule new research.
            receipt["recovered"] = True
        atomic_write(directory / "answer.md", result.text)
        atomic_write(directory / "receipt.json", json_text(receipt))
        return receipt

    def recover(self, run, attempt, config):
        """Recover the durable receipt, polling an existing hosted call if needed."""
        directory = self.path(run, attempt["directory"])
        file = directory / "receipt.json"
        receipt = json.loads(file.read_text()) if file.exists() else None
        # Validate the saved route even for a durable receipt.
        attempt_config(config, attempt, team_of(run, config))
        if attempt.get("mode", run.mode) == "chat" and (not receipt or receipt["result"].get("pending")):
            prompt_path = directory / "prompt.md"
            return self.invoke(
                run,
                attempt,
                prompt_path.read_text() if prompt_path.exists() else "",
                config,
                recover=True,
            )
        NativeWorkBackend.stop_orphan(directory)
        if receipt is None:
            receipt = {
                **attempt,
                "result": asdict(
                    BackendResult(
                        BackendStatus.INTERRUPTED,
                        invoked=True,
                        error="Recovered an interrupted team attempt; usage unknown",
                    )
                ),
                "milestone": None,
                "checkpoint_error": None,
                "team_worker": True,
                "recovered": True,
            }
            atomic_write(
                directory / "answer.md", "Interrupted; resume the saved conversation and files."
            )
            atomic_write(file, json_text(receipt))
        return receipt
