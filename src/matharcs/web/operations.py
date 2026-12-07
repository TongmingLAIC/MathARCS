"""Browser workflow commands using the same orchestrator and job lifecycle as the CLI."""

from __future__ import annotations

from typing import Callable

from matharcs.config import Config
from matharcs.models import Run, Workflow
from matharcs.providers.identity import CodexIdentity
from matharcs.providers.pool import AgentPool, assign, busy_login, implicit_agent, implicit_errors
from matharcs.runtime.orchestrator import Orchestrator, problem_from_text
from matharcs.solve.lifecycle import finished
from matharcs.storage.core import Store
from matharcs.web.jobs import BusyError, Jobs
from matharcs.web.requests import ResumeRequest, StartRequest

Ready = Callable[[Config, str], object]


class WorkflowOperations:
    """Validate state transitions, persist checkpoints, then dispatch workers.

    Commands return domain runs. Browser formatting belongs to RunQueries, and
    account preflight stays with the HTTP boundary through ``ensure_ready``.
    """

    def __init__(self, store: Store, jobs: Jobs, config_loader: Callable[[], Config]):
        self.store = store
        self.jobs = jobs
        self._config = config_loader

    def start(self, request: StartRequest, *, ensure_ready: Ready | None = None) -> Run:
        flow = request.workflow
        config = request.options.apply(self._config(), flow)
        selection = dict(model=request.model, reasoning_effort=request.reasoning_effort)
        if Workflow(flow).team:
            if request.team is not None:
                # The form states the whole team: without a supervisor, seat 1 supervises,
                # whatever config.yaml would have chosen by default.
                config.team(flow).supervisor = None
                selection.update(agents=request.team.agents, supervisor=request.team.supervisor)
        else:
            selection["agent"] = request.agent
        if ensure_ready is not None:
            # Refuse an unready task before persisting inputs or launching a worker.
            pool = AgentPool.load(self.store.root, config)
            pinned = assign(config, flow, pool, **selection)
            implicit = implicit_agent(config, flow, pool, agents=selection.get("agents"),
                                      agent=selection.get("agent"))
            with implicit_errors(implicit, flow):
                ensure_ready(pinned, flow)
        engine = Orchestrator(self.store)
        if flow != "organize":
            selection["direction"] = request.instructions
        if flow == "find":
            run = engine.create(config, workflow=Workflow.FIND, source=request.source,
                                discovery_request=request.query, discovery_count=request.count,
                                **selection)
        elif flow == "organize":
            self.ensure_source_idle(request.from_run)
            run = engine.organize(config, request.from_run, language=request.language or "zh",
                                  instructions=request.instructions, **selection)
        elif flow == "formalize":
            if request.from_run:
                self.ensure_source_idle(request.from_run)
                run = engine.formalize(config, from_run=request.from_run,
                                       candidate_id=request.candidate_id, **selection)
            else:
                run = engine.formalize(config, problem=self._problem(request),
                                       proof=request.proof, **selection)
                self._keep(run, request)
        elif request.from_discovery:
            self.ensure_source_idle(request.from_discovery)
            run = engine.solve_discovered(config, request.from_discovery, request.problem_id,
                                          request.discovery_problem_sha256, **selection)
        else:
            run = engine.create(config, self._problem(request), workflow=Workflow.SOLVE, **selection)
            self._keep(run, request)
        self.jobs.launch(run.id, "drive")
        return self.store.load(run.id)

    def _problem(self, request: StartRequest):
        if request.problem_id:
            return self.store.load_problem(request.problem_id)
        return problem_from_text(request.statement, request.title)

    def _keep(self, run, request: StartRequest):
        """A typed statement joins the problem list only once its task was accepted."""
        if not request.problem_id:
            self.store.save_problem(run.problem)

    def ensure_source_idle(self, run_id, *, include_run_lock=True):
        if self.jobs.running(run_id, include_run_lock=include_run_lock):
            raise BusyError(
                "Stop the source task and wait for its worker to finish before building on its results"
            )

    def export_organized(self, run_id):
        self.ensure_source_idle(run_id)
        return Orchestrator(self.store).export_organized(run_id)

    def resume(self, run_id, request: ResumeRequest, *, ensure_ready: Ready | None = None) -> Run:
        run = self.store.load(run_id)
        if self.jobs.running(run_id):
            raise BusyError("Stop the active task before resuming with new instructions")
        # Resume keeps the saved agents; only limits and direction can change.
        config = request.apply(Config.model_validate(run.config), run.workflow.value)
        reason = finished(run, config, request.message)
        if reason:
            raise ValueError(reason)
        if ensure_ready is not None:
            ensure_ready(config, run.workflow.value)
        self.jobs.launch(
            run_id, "resume", config=config.model_dump(mode="json"), message=request.message
        )
        return self.store.load(run_id)

    def stop(self, run_id):
        self.store.load(run_id)
        self.jobs.request_stop(run_id)
        return Orchestrator(self.store).stop(run_id)

    def ensure_account_change_allowed(self, identity=None):
        """A login cannot change under a running task that signs in from the same directory."""
        home = CodexIdentity(self.store.root, identity).home
        if busy_login(self.store.list_runs(), home, self.store.root, self.jobs.running):
            raise BusyError(
                "Stop the active tasks that use this account before switching or signing out. "
                "Wait for their workers to finish stopping, then retry."
            )
