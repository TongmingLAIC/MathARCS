"""Run lifecycles: a thin single-assistant loop, and dispatch to the team campaign."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from matharcs.config import Config
from matharcs.find.literature import collect_sources
from matharcs.models import Phase, Run, State, Workflow, now
from matharcs.organize import workflow as organization
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime import budget
from matharcs.runtime.attempts import NativeAttempts
from matharcs.runtime.milestones import validate_milestone
from matharcs.runtime.workflows import ACTIVE, WORKFLOW_PHASE, record_selection
from matharcs.runtime.workspace import NativeWorkspace
from matharcs.solve.coordinator import SolveCoordinator
from matharcs.storage.core import atomic_write, safe_path
from matharcs.telemetry.reporting import report

if TYPE_CHECKING:
    from matharcs.runtime.orchestrator import Orchestrator


class NativeRunner:
    def __init__(self, engine: Orchestrator):
        self.engine, self.store = engine, engine.store
        self.workspaces = NativeWorkspace(self.store)
        self.attempts = NativeAttempts(engine, self.workspaces)
        self.team = SolveCoordinator(self)

    def workspace(self, run: Run) -> Path:
        return self.workspaces.path(run)

    def prepare(self, run: Run, config: Config) -> str:
        return self.workspaces.prepare(run, config)

    def queue(self, run: Run, receipt: dict):
        self.attempts.queue(run, receipt)

    def recover(self, run: Run):
        self.attempts.recover(run, self.queue)

    def apply(self, run: Run) -> bool:
        """Consume a durable receipt exactly once; return whether drive should stop."""
        receipt = run.native.pending_result
        result = BackendResult(**receipt["result"])
        transport = receipt.get("mode", run.mode)
        directory = safe_path(self.store.run_dir(run.id), receipt["directory"])
        answer = directory / "answer.md"
        if not answer.exists():
            atomic_write(answer, result.text)
        milestone = None
        if result.status == BackendStatus.COMPLETED and receipt.get("milestone"):
            milestone = validate_milestone(run, receipt["milestone"])
            # Long independent checks precede receipt consumption/history mutation.
            # An interrupt retains the queued model result and must not repeat a model call.
            if milestone.kind == "selection":
                collect_sources(self.store, run, [c for p in milestone.shortlist for c in p.citations])
        run.native.history.append(
            {
                "task_id": run.task_id,
                "role": run.workflow.value,
                "phase": run.phase.value,
                "mode": transport,
                "model": receipt.get("model"),
                "provider": receipt.get("provider"),
                "status": result.status,
                "session_id": result.session_id,
                "answer": str(answer.relative_to(self.store.run_dir(run.id))),
                "events": str(
                    (
                        directory
                        / ("response.json" if transport == "chat" else "codex.events.jsonl")
                    ).relative_to(self.store.run_dir(run.id))
                ),
                "runtime": result.runtime,
                "usage": result.usage,
                "invocation_seconds": receipt.get("invocation_seconds"),
                "checkpoint_error": receipt.get("checkpoint_error"),
                "source_observed_at": receipt.get("source_observed_at"),
            }
        )
        run.native.pending_result = None
        # A timed-out turn can contain completed, useful searches. Preserve only
        # transport-confirmed observations for this exact session.
        if result.status == BackendStatus.COMPLETED or (
            result.runtime.get("tool_observations_confirmed") is True
            and result.session_id
            and result.session_id == getattr(run.native, self.attempts.session_field(run))
        ):
            self._record_tool_observations(run, result, receipt)
        if result.status != BackendStatus.COMPLETED:
            if result.pending:
                run.native.active_attempt = receipt["directory"]
            state = {
                BackendStatus.INTERRUPTED: State.PAUSED,
                BackendStatus.RATE_LIMITED: State.RATE_LIMITED,
            }.get(result.status, State.FAILED)
            reason, current_error = result.error or str(result.status), result.error
            # The transport cannot distinguish the two causes of cancelled().
            if result.status == BackendStatus.INTERRUPTED:
                if self.engine._stop_file(run).exists():
                    state, reason, current_error = State.CANCELLED, "Stopped by user", None
                elif budget.remaining(run, Config.model_validate(run.config)) <= 0:
                    reason, current_error = "Active wall-time budget reached", None
            run.last_error = current_error
            self.store.save(run, "native_attempt_interrupted", error=result.error, reason=reason)
            if receipt.get("recovered"):
                # The interruption is now historical, not a failure of the new invocation.
                run.last_error = None
                self.store.save(run, "native_recovery_ready")
                return False
            self.engine._pause(run, reason, state)
            return True
        run.native.checkpoint_error = receipt.get("checkpoint_error")
        if receipt.get("steering") == run.native.steering:
            run.native.steering = None
        run.last_error = run.native.checkpoint_error
        finish = None
        if milestone:
            if milestone.kind == "selection":
                record_selection(self.store, run, milestone, prepared=True)
                finish = "Discovery complete; choose a problem from the shortlist to solve"
            elif milestone.kind == "organization":
                organization.accept(run, milestone.report_markdowns)
                organization.collect_manuscript(self.store, run, self.workspace(run))
                finish = "Manuscript organized; the evidence level of each result is unchanged"
            elif milestone.kind == "stop":
                finish = milestone.summary or "The assistant ended the task without a result"
            run.native.history[-1]["milestone"] = milestone.model_dump(mode="json")
        run.task_id, run.prompt_path = None, None
        if finish and run.native.steering:
            # A new direction can arrive when resuming an older, unapplied receipt.
            finish = None
        if finish:
            # Persist intent to report with the consumed receipt before generating projections.
            run.phase, run.stop_reason, run.outcome = Phase.REPORT, finish, finish
        self.store.save(
            run, "native_turn_applied", kind=milestone.kind if milestone else "progress"
        )
        if finish:
            self.engine._finish(run, finish)
            return True
        report(self.store, run)
        return False

    def _record_tool_observations(self, run: Run, result: BackendResult, receipt: dict) -> None:
        artifact = run.native.history[-1]["events"]
        observed_at = receipt.get("source_observed_at")
        for url in result.runtime.get("source_urls", []):
            run.observations.append({
                "phase": run.phase.value, "iteration": run.iteration, "tool": "native_source",
                "artifact": artifact,
                "result": {"status": "OK", "url": url, "retrieved_at": observed_at,
                           "scope": "Backend-reported URL, not independently fetched source text"},
            })
        if result.runtime.get("search_queries"):
            run.observations.append({
                "phase": run.phase.value, "iteration": run.iteration, "tool": "native_search",
                "artifact": artifact,
                "result": {"status": "OK", "queries": result.runtime["search_queries"], "retrieved_at": observed_at},
            })

    def drive(self, run: Run) -> Run:
        config = Config.model_validate(run.config)
        budget.settle(run)
        run.active_since = now()
        if run.phase == Phase.REPORT:
            # Only a crash between the final checkpoint and the report leaves this phase.
            self.engine._finish(run, run.outcome or "Recovered report generation")
            return run
        if run.workflow.team:
            from matharcs.solve.campaign import SolveCampaign

            return SolveCampaign(self).drive(run, config)
        self.recover(run)
        backend = self.engine.backend(config)
        while True:
            if run.native.pending_result and self.apply(run):
                return run
            if self.engine._stop_file(run).exists():
                return self.engine._pause(run, "Stopped by user", State.CANCELLED)
            reason = budget.exhausted(run, config)
            if reason:
                return self.engine._pause(run, reason)
            run.state = ACTIVE[run.phase]
            prompt = self.prepare(run, config)
            self.queue(run, self.attempts.invoke(run, backend, prompt, config))

    @staticmethod
    def resume_phase(run: Run) -> Phase:
        return WORKFLOW_PHASE[Workflow(run.workflow)]
