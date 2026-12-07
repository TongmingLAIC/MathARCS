"""Create, drive, resume and stop experiments. One checkpoint per run is authoritative."""

from __future__ import annotations

import importlib.metadata
import platform
from pathlib import Path

import yaml

from matharcs import __version__
from matharcs.config import Config
from matharcs.find import discovery
from matharcs.formalize import lean
from matharcs.formalize import source as formal_source
from matharcs.models import (
    Candidate,
    CandidateInput,
    DiscoveryContext,
    FormalizationSource,
    OrganizationContext,
    Phase,
    Problem,
    Run,
    State,
    Workflow,
    digest,
    now,
    uid,
)
from matharcs.organize import workflow as organization
from matharcs.providers.pool import AgentPool, assign, ensure_billing_allowed
from matharcs.providers.registry import isolate_credentials, research_backend
from matharcs.runtime import budget
from matharcs.runtime.resources import Coordinator, run_admission
from matharcs.runtime.workflows import ACTIVE, WORKFLOW_PHASE
from matharcs.solve.candidates import CandidateStore
from matharcs.solve.lifecycle import cut_short, reopen
from matharcs.storage.core import Store, atomic_write
from matharcs.telemetry.reporting import report


class Orchestrator:
    def __init__(self, store: Store, backend=None):
        self.store = store
        # Tests and offline tooling inject a transport; real runs resolve one per agent route.
        self.backend_override = backend
        self.candidates = CandidateStore(store)

    def backend(self, config: Config, settings=None):
        """Transport for one pinned route, with every known credential name excluded."""
        backend = self.backend_override or research_backend(
            settings or config.backend, self.store.root
        )
        return isolate_credentials(backend, config, self.store.root)

    def create(
        self,
        config: Config,
        problem: Problem | None = None,
        source: str | None = None,
        *,
        workflow: Workflow,
        discovery_request: str | None = None,
        discovery_count: int = 5,
        discovery_context: DiscoveryContext | None = None,
        discovery_files: dict[str, bytes] | None = None,
        formal: FormalizationSource | None = None,
        organization_context: OrganizationContext | None = None,
        organization_files: dict[str, bytes] | None = None,
        organization_candidates: list[Candidate] | None = None,
        agents: list[str] | None = None,
        supervisor: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        direction: str | None = None,
    ) -> Run:
        workflow = Workflow(workflow)
        direction = direction.strip() if direction and direction.strip() else None
        if direction and workflow == Workflow.ORGANIZE:
            raise ValueError("Organize takes editorial instructions, not a research direction")
        if workflow == Workflow.FIND and problem:
            raise ValueError("Find takes selection criteria, not a problem")
        if workflow in {Workflow.SOLVE, Workflow.FORMALIZE} and not problem:
            raise ValueError(f"{workflow.value.capitalize()} requires a precise problem statement")
        if workflow == Workflow.ORGANIZE and not (
            problem and organization_context and organization_files and organization_candidates
        ):
            raise ValueError("Organize requires a frozen source; use organize(config, source_run_id)")
        if workflow != Workflow.ORGANIZE and any(
            value is not None for value in (organization_context, organization_files, organization_candidates)
        ):
            raise ValueError("Organization context belongs only to an Organize task")
        if discovery_context is not None and (workflow != Workflow.SOLVE or discovery_files is None):
            raise ValueError("A Find dossier is only attached to the Solve task chosen from it")
        if formal is not None and workflow != Workflow.FORMALIZE:
            raise ValueError("A source proof belongs only to a Formalize task")
        config = self.pin(config, workflow, agents=agents, supervisor=supervisor, agent=agent,
                          model=model, reasoning_effort=reasoning_effort)
        run = Run(
            id=uid("run"),
            mode=config.backend.mode,
            workflow=workflow,
            phase=WORKFLOW_PHASE[workflow],
            discovery_request=discovery_request,
            discovery_count=discovery_count,
            problem=problem,
            discovery_context=discovery_context,
            formal_source=formal,
            organization_context=organization_context,
            source=source,
            config=config.model_dump(mode="json"),
            environment={
                "python": platform.python_version(),
                "platform": platform.platform(),
                "matharcs": __version__,
                "dependencies": {
                    name: importlib.metadata.version(name)
                    for name in ("pydantic", "typer", "httpx", "sympy")
                },
            },
        )
        # A direction given with the task stands until `resume --message` replaces it. The
        # problem statement itself is never changed by it.
        run.native.steering = direction
        root = self.store.run_dir(run.id)
        if discovery_context is not None:
            root.mkdir(parents=True, exist_ok=True)
            discovery.save(root, discovery_context, discovery_files)
        if organization_context is not None:
            root.mkdir(parents=True, exist_ok=True)
            run.candidates = [value.model_copy(deep=True) for value in organization_candidates]
            organization.save(root, organization_context, organization_files)
        self.store.save(run, "created")
        atomic_write(root / "config.yaml", yaml.safe_dump(run.config))
        report(self.store, run)
        return run

    def pin(self, config: Config, workflow: Workflow, **selection) -> Config:
        """A new task's configuration with every agent route pinned, and for Formalize its
        seats and the Lean check verified. Later pool edits never move a saved conversation."""
        workflow = Workflow(workflow)
        pinned = assign(Config.model_validate(config.model_dump(mode="json")), workflow,
                        AgentPool.load(self.store.root, config), **selection)
        if workflow == Workflow.FORMALIZE:
            self._formalize_preflight(pinned)
        return pinned

    def _formalize_preflight(self, config: Config):
        team = config.formalize
        if any(slot.backend.mode != "codex" for slot in team.agent_slots) or (
            not team.agent_slots and config.backend.mode != "codex"
        ):
            raise ValueError(
                "Formalize seats need a local workspace to write and compile Lean, so they must "
                "be Codex agents. A Responses API agent can still be the supervisor."
            )
        status = lean.preflight(team.lean, self.store.root)
        if team.lean.required and not status["available"]:
            raise ValueError(
                (status["reason"] or "The independent Lean check is unavailable")
                + " Set formalize.lean.required: false only to collect unchecked drafts."
            )

    def solve_discovered(self, config: Config, source_run_id: str, problem_id: str,
                         expected_sha256=None, **selection) -> Run:
        """A user choice starts an independent Solve task with an immutable Find dossier."""
        with self.store.lock(source_run_id):
            source = self.store.load(source_run_id)
            problem = discovery.choose(source, problem_id, expected_sha256)
            context, files = discovery.capture(self.store, source, problem, config)
        return self.create(config, problem, workflow=Workflow.SOLVE,
                           discovery_context=context, discovery_files=files, **selection)

    def formalize(self, config: Config, *, from_run: str | None = None,
                  candidate_id: str | None = None, problem: Problem | None = None,
                  proof: str | None = None, **selection) -> Run:
        """Formalize a Solve result, a supplied proof, or a bare statement."""
        if from_run and (problem or proof):
            raise ValueError("Formalize a saved Solve result or a problem you supply, not both")
        if from_run:
            with self.store.lock(from_run):
                source = self.store.load(from_run)
                frozen = formal_source.from_run(self.store, source, candidate_id)
                problem = source.problem.model_copy(deep=True)
        else:
            if not problem:
                raise ValueError("Formalize requires a Solve task or a problem statement")
            frozen = (
                formal_source.from_proof(CandidateInput(claim=problem.statement, proof=proof))
                if proof and proof.strip() else None
            )
        return self.create(config, problem, workflow=Workflow.FORMALIZE, formal=frozen, **selection)

    def organize(self, config: Config, source_run_id: str, language="zh", instructions=None,
                 **selection) -> Run:
        """Start a fresh editorial session from an immutable snapshot of saved research."""
        # The dossier limit depends on the transport of the assistant that will read it.
        pinned = assign(Config.model_validate(config.model_dump(mode="json")), Workflow.ORGANIZE,
                        AgentPool.load(self.store.root, config), **selection)
        with self.store.lock(source_run_id):
            source = self.store.load(source_run_id)
            context, files = organization.capture(self.store, source, pinned, language, instructions)
            problem = source.problem.model_copy(deep=True)
            candidates = [value.model_copy(deep=True) for value in source.candidates]
        return self.create(config, problem, workflow=Workflow.ORGANIZE,
                           organization_context=context, organization_files=files,
                           organization_candidates=candidates, **selection)

    def export_organized(self, run_id: str) -> Run:
        """Retry local exports without invoking a model."""
        with self.store.lock(run_id):
            run = self.store.load(run_id)
            if run.workflow != Workflow.ORGANIZE or run.organization_report is None:
                raise ValueError("This task has no organized manuscript to export")
            if run.active_since or run.native.active_attempt or run.native.pending_result:
                raise ValueError("Wait for the organization task to finish before exporting")
            organization.export(self.store, run)
            report(self.store, run)
            return run

    def _cancelled(self, run: Run, config: Config) -> bool:
        return self._stop_file(run).exists() or budget.remaining(run, config) <= 0

    def _stop_file(self, run: Run) -> Path:
        return self.store.run_dir(run.id) / "stop.requested"

    def _pause(self, run: Run, reason: str, state=State.PAUSED):
        budget.settle(run)
        run.state, run.stop_reason = state, reason
        self.store.save(run, "paused", reason=reason)
        report(self.store, run)
        return run

    def _finish(self, run: Run, reason: str):
        run.state, run.phase = State.REPORTING, Phase.REPORT
        run.stop_reason = run.outcome = reason
        budget.settle(run)
        self.store.save(run, "reporting")
        organization.export(self.store, run)
        run.state = State.COMPLETED
        self.store.save(run, "completed")
        report(self.store, run)

    @staticmethod
    def _account(run: Run, result):
        if not result.invoked:
            return
        values = result.usage
        if all(isinstance(values.get(key), int) for key in ("input_tokens", "output_tokens")):
            run.usage.measured_calls += 1
            for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                if key in values:
                    setattr(run.usage, key, (getattr(run.usage, key) or 0) + values[key])
        else:
            run.usage.unknown_calls += 1

    def _candidate(self, run: Run, content: CandidateInput, formal=None):
        return self.candidates.add(run, content, formal)

    def drive(self, run_id: str) -> Run:
        with self.store.lock(run_id):
            run = self.store.load(run_id)
            try:
                if run.state in (State.COMPLETED, State.CANCELLED):
                    return run
                config = Config.model_validate(run.config)
                ensure_billing_allowed(config, run.workflow)
                # Settle a crashed worker before waiting; queue time is not research time.
                if run.active_since:
                    resources = Coordinator(self.store).snapshot(run.id)
                    observed = budget.interrupted_elapsed(run, resources)
                    wall_elapsed = budget.elapsed(run)
                    if observed is None:
                        budget.settle(run)
                    else:
                        run.elapsed_seconds, run.active_since = observed, None
                    self.store.save(
                        run, "resource_recovery_settled",
                        timing_basis="last_resource_sample" if observed is not None else "wall_clock",
                        excluded_unobserved_seconds=max(0, wall_elapsed - run.elapsed_seconds),
                    )
                with run_admission(self.store, run, config) as admitted:
                    if not admitted:
                        return self._pause(run, "Resource wait cancelled; resume to continue")
                    from matharcs.runtime.native import NativeRunner

                    return NativeRunner(self).drive(run)
            except KeyboardInterrupt:
                return self._pause(run, "Interrupted; resume to continue")
            except Exception as error:
                run.last_error = f"{type(error).__name__}: {error}"
                return self._pause(run, "Execution error; state preserved", State.FAILED)

    def resume(self, run_id: str, config: Config | None = None, message: str | None = None) -> Run:
        """Continue a checkpoint. Budgets and limits may change; agent routes never do."""
        with self.store.lock(run_id):
            run = self.store.load(run_id)
            previous = Config.model_validate(run.config)
            if config is not None:
                from matharcs.solve.routes import validate_resume_routes

                config = Config.model_validate(config.model_dump(mode="json"))
                validate_resume_routes(previous, config, run.workflow)
                ensure_billing_allowed(config, run.workflow)
            # Work that a limit cut short continues once the limit is raised.
            extended = not message and cut_short(run, config or previous)
            if run.state == State.COMPLETED and not (message or extended):
                return run
            if extended:
                run.outcome, run.phase = None, WORKFLOW_PHASE[run.workflow]
                reopen(run, direction=False)
            if message:
                run.native.steering = message
                if not (run.native.active_attempt or run.native.pending_result):
                    run.task_id, run.prompt_path = None, None
                # A new direction reopens the work. Without one (or a raised limit, above), a
                # run that stopped while writing its record just finishes the record: no
                # model is called again.
                run.outcome = None
                if run.phase == Phase.REPORT:
                    run.phase = WORKFLOW_PHASE[run.workflow]
                if run.workflow.team:
                    reopen(run, direction=True)
            if config is not None:
                run.config = config.model_dump(mode="json")
                atomic_write(self.store.run_dir(run.id) / "config.yaml", yaml.safe_dump(run.config))
            self._stop_file(run).unlink(missing_ok=True)
            run.state = State.REPORTING if run.phase == Phase.REPORT else ACTIVE[run.phase]
            run.stop_reason = None
            run.last_error = None
            self.store.save(run, "resumed")
        return self.drive(run_id)

    def stop(self, run_id: str) -> Run:
        run = self.store.load(run_id)
        if run.state == State.COMPLETED:
            return run
        atomic_write(self._stop_file(run), now())
        try:
            with self.store.lock(run_id):
                run = self.store.load(run_id)
                # No local process holds the run (we got its lock), but a hosted Responses
                # call may still be running and billing. The stop marker makes recovery
                # cancel it instead of polling it to completion.
                if run.mode == "chat" and run.native.active_attempt:
                    from matharcs.runtime.native import NativeRunner

                    runner = NativeRunner(self)
                    runner.recover(run)
                    if run.native.pending_result:
                        runner.apply(run)
                    if run.state == State.COMPLETED:
                        return run
                elif run.workflow.team and any(
                    attempt.get("mode", run.mode) == "chat"
                    for attempt in run.native.solve_team.active_attempts
                ):
                    from matharcs.runtime.native import NativeRunner
                    from matharcs.solve.board import SolveBoard
                    from matharcs.solve.campaign import SolveCampaign

                    SolveCampaign(NativeRunner(self)).recover(
                        run, Config.model_validate(run.config), SolveBoard(self.store, run.id)
                    )
                self._pause(run, "Stopped by user", State.CANCELLED)
        except ValueError:
            pass  # The active process observes the marker and writes its own checkpoint.
        return self.store.load(run_id)


def problem_from_text(statement: str, title: str | None = None) -> Problem:
    """A user-typed problem, identified by its exact text."""
    if not statement or not statement.strip():
        raise ValueError("The problem statement cannot be empty")
    return Problem(id=f"prompt-{digest(statement)[:12]}",
                   title=(title or statement.strip().splitlines()[0][:100]).strip(),
                   statement=statement)
