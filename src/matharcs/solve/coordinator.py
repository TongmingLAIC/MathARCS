"""Owner-thread team coordination shared by Solve and Formalize.

Prompts, durable transport calls and board storage are separate components.
Backend threads only return receipts; the owner thread applies checkpoint
mutations, accounting and board publication.
"""

from __future__ import annotations

import threading

from matharcs.models import digest
from matharcs.providers.base import BackendResult
from matharcs.solve.attempts import SolveAttempts
from matharcs.solve.board import Message
from matharcs.solve.bulletin.projection import write as project_write
from matharcs.solve.dispatch import selected_workers
from matharcs.solve.prompts import SolvePrompts
from matharcs.storage.core import atomic_write, json_text, safe_path


class SolveCoordinator:
    def __init__(self, runner):
        self.runner, self.engine, self.store = runner, runner.engine, runner.store
        self.abort = threading.Event()
        self.attempts = SolveAttempts(self.engine, self.abort)
        self.prompts = SolvePrompts(self.store)

    def path(self, run, relative):
        return self.attempts.path(run, relative)

    def prepare_attempt(self, run, worker=None):
        return self.attempts.prepare(run, worker)

    def selected_workers(self, run, config, slots):
        return selected_workers(run, config, slots)

    def researcher_prompt(self, run, worker, attempt, config, board):
        return self.prompts.researcher(run, worker, attempt, config, board)

    def poll(self, run, attempts, board):
        changed = False
        stamp = (str(run.state), tuple((a["task_id"], a["worker_id"]) for a in run.native.solve_team.active_attempts))
        if getattr(self, "_board_registry_stamp", None) != stamp:
            self._board_registry_stamp = stamp
            changed = True
        for attempt in attempts:
            changed = self.attempts.remember(run, attempt) or changed
            workspace = self.path(run, attempt["workspace"])
            if attempt["role"] == "research":
                published, errors = board.ingest(attempt["worker_id"], attempt["group"], workspace)
                changed = published or changed
                feedback_changed = project_write(safe_path(workspace, "bulletin/publication-errors.json"), json_text(errors))
                changed = feedback_changed or changed
            published, errors = board.ingest_events(attempt["worker_id"], attempt["group"], workspace,
                                                    task_id=attempt["task_id"])
            changed = published or changed
            feedback_changed = project_write(safe_path(workspace, "bulletin/event-errors.json"), json_text(errors))
            changed = feedback_changed or changed
        if changed:
            for attempt in attempts:
                board.project(self.path(run, attempt["workspace"]))
            self.store.save(run, "solve_board_updated")

    def publish_result(self, run, receipt, board):
        result = BackendResult(**receipt["result"])
        if not result.text.strip():
            return
        worker = run.native.solve_team.workers[receipt["worker_id"]]
        milestone = receipt.get("milestone") or {}
        workspace = self.path(run, receipt["workspace"])
        version = digest(result.text + str(result.status) + json_text(milestone))[:12]
        publication_id = f"{receipt['task_id']}-{version}"
        artifact = f"shared-checkpoints/{publication_id}.md"
        atomic_write(safe_path(workspace, artifact), result.text)
        board.publish(
            worker.id,
            worker.group,
            Message(
                id=publication_id,
                kind="result",
                title=milestone.get("summary", "")[:300] or "Research checkpoint",
                body=(milestone.get("summary") or "Full saved research answer attached.")[:30000],
                artifacts=[artifact] if len(result.text.encode()) <= 2_000_000 else [],
            ),
            workspace,
        )
        # Each worker's earlier answers stay in its own workspace, with its own conversation.
        atomic_write(safe_path(workspace, f"research-history/{receipt['task_id']}.md"), result.text)
        return f"{worker.id}:{publication_id}"
