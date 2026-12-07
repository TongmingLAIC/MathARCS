"""Public browser application façade composed of requests, queries and commands."""

from __future__ import annotations

from pathlib import Path

from matharcs.config import load_config
from matharcs.providers.pool import AgentPool
from matharcs.storage.core import Store
from matharcs.web.agent_window import AgentWindows
from matharcs.web.jobs import Jobs
from matharcs.web.operations import WorkflowOperations
from matharcs.web.queries import RunQueries
from matharcs.web.requests import Options, ResumeRequest, StartRequest
from matharcs.web.settings import workspace_key

__all__ = ["Options", "ResumeRequest", "StartRequest", "WebService", "workspace_key"]


class WebService:
    def __init__(self, root: Path, config_path: Path | None = None):
        self.store = Store(root)
        self.config_path = config_path
        self.jobs = Jobs(self.store)
        self.queries = RunQueries(self.store, self.jobs)
        self.windows = AgentWindows(self.store, busy=self.jobs.running)
        # Read current workspace defaults at command time, never at service startup.
        self.operations = WorkflowOperations(self.store, self.jobs, lambda: self.config())

    def config(self):
        return load_config(self.store.root, self.config_path)

    def summary(self, run):
        return self.queries.summary(run)

    def bootstrap(self):
        return self.queries.bootstrap(
            self.config, lambda config: AgentPool.load(self.store.root, config).public()
        )

    def start(self, request: StartRequest, *, ensure_ready=None):
        return self.summary(self.operations.start(request, ensure_ready=ensure_ready))

    def export_organized(self, run_id):
        return self.queries.organized(self.operations.export_organized(run_id))

    def resume(self, run_id, request: ResumeRequest, *, ensure_ready=None):
        return self.summary(self.operations.resume(run_id, request, ensure_ready=ensure_ready))

    def stop(self, run_id):
        return self.summary(self.operations.stop(run_id))

    def ensure_account_change_allowed(self, identity=None):
        return self.operations.ensure_account_change_allowed(identity)

    def text_artifact(self, run_id, relative, limit=200000):
        return self.queries.text_artifact(run_id, relative, limit)

    def activity_archive(self, run_id):
        return self.queries.activity_archive(run_id)

    def detail(self, run_id):
        return self.queries.detail(run_id)
