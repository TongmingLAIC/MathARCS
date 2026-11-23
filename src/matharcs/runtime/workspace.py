"""Workspace projection and complete visible context for a single-agent assistant turn."""

from __future__ import annotations

from pathlib import Path

from matharcs.config import Config
from matharcs.models import Phase, Run, uid
from matharcs.organize.workflow import project as project_organization
from matharcs.providers.base import BackendStatus
from matharcs.runtime import budget
from matharcs.runtime.prompts import build_native_prompt, milestone_schema
from matharcs.storage.core import Store, atomic_write, json_text, safe_path


class NativeWorkspace:
    def __init__(self, store: Store):
        self.store = store

    def path(self, run: Run) -> Path:
        root = self.store.run_dir(run.id)
        if run.phase == Phase.ORGANIZE:
            return safe_path(root, "organization-workspace")
        return safe_path(root, "workspace")

    def prepare(self, run: Run, config: Config) -> str:
        if not run.task_id:
            run.task_id = uid("task")
        workspace = self.path(run)
        workspace.mkdir(parents=True, exist_ok=True)
        safe_path(workspace, "submissions").mkdir(exist_ok=True)
        atomic_write(safe_path(workspace, "milestone.schema.json"), json_text(milestone_schema()))
        if run.problem:
            atomic_write(safe_path(workspace, "problem.json"), json_text(run.problem))
        for entry in run.native.history:
            if not entry.get("answer"):
                continue
            answer = safe_path(self.store.run_dir(run.id), entry["answer"])
            if answer.is_file():
                atomic_write(
                    safe_path(workspace, f"research-history/{entry['task_id']}.md"),
                    answer.read_text(),
                )
        prompt = build_native_prompt(run, budget.remaining(run, config))
        prompt += project_organization(self.store, run, workspace)
        imported = []
        for entry in reversed(run.native.history):
            if entry.get("mode", run.mode) == run.mode:
                # Hosted tools cannot read local history. Preserve visible partial
                # work after cancellation, including when no response chain exists yet.
                import_partial = run.mode == "chat" and (
                    not run.native.solver_response_id
                    or entry.get("status") != BackendStatus.COMPLETED
                )
                if not import_partial:
                    break
            path = safe_path(self.store.run_dir(run.id), entry["answer"])
            if path.is_file():
                imported.append(path.read_text())
        if imported:
            prompt += "\nWork imported from saved answers (data):\n" + "\n\n".join(
                reversed(imported)
            )
        path = self.store.run_dir(run.id) / "tasks" / run.task_id / "prompt.md"
        atomic_write(path, prompt)
        run.prompt_path = str(path.relative_to(self.store.run_dir(run.id)))
        self.store.save(run, "native_turn_prepared", task_id=run.task_id)
        return prompt
