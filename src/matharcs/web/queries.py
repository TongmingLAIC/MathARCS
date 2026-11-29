"""Read-only browser views and downloads derived from authoritative checkpoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from matharcs import __version__
from matharcs.config import Config
from matharcs.find.discovery import problem_fingerprint
from matharcs.find.risks import present_problem
from matharcs.formalize import lean
from matharcs.formalize import source as formal_source
from matharcs.formalize.artifacts import list_formal_artifacts
from matharcs.models import Run, Workflow, digest, validation_summary
from matharcs.organize.downloads import summary as organization_summary
from matharcs.organize.workflow import eligible as organizable
from matharcs.runtime import budget
from matharcs.runtime.resources import Coordinator
from matharcs.solve import messages
from matharcs.solve.coordination_policy import view as policy_view
from matharcs.solve.lifecycle import at_limit
from matharcs.storage.core import Store, safe_path
from matharcs.telemetry.activity import export_activity_archive, read_activity, read_run_activity
from matharcs.telemetry.metrics import candidate_authors, run_metrics
from matharcs.web.jobs import Jobs
from matharcs.web.outcomes import research_outcome
from matharcs.web.settings import run_settings, workspace_defaults


def candidate_view(candidate, author=None) -> dict:
    """A candidate for display: Lean sources are listed, and downloaded separately."""
    value = candidate.model_dump(mode="json", exclude={"formal"})
    value["author"] = author
    if candidate.formal is not None:
        formal = candidate.formal
        value["formal"] = {
            "statement": formal.statement, "module_root": formal.module_root,
            "declarations": formal.declarations, "notes": formal.notes,
            "alignment": [item.model_dump(mode="json") for item in formal.alignment],
            "files": [{"path": f.path, "size": f.size, "sha256": f.sha256} for f in formal.files],
            "receipt": formal.receipt,
        }
    else:
        value["formal"] = None
    return value


def attempt_directory(answer: str | None) -> str | None:
    """The attempt directory of a saved answer; None for one kept in the run directory itself."""
    parent = str(Path(answer).parent) if answer else "."
    return None if parent == "." else parent


class RunQueries:
    """Present saved runs without starting research or changing account state."""

    def __init__(self, store: Store, jobs: Jobs):
        self.store = store
        self.jobs = jobs

    def organized(self, run: Run):
        return organization_summary(self.store, run)

    def summary(self, run: Run):
        title = run.problem.title if run.problem else "Find problems"
        if run.workflow == Workflow.FIND:
            title = (run.discovery_request or "").strip().partition("\n")[0] or "Find problems"
            if len(title) > 120:
                title = title[:119].rstrip() + "…"
        resources = Coordinator(self.store).snapshot(run.id)
        worker = self.jobs.status(run.id)
        busy = self.jobs.running(run.id)
        observed = budget.interrupted_elapsed(run, resources) if not busy else None
        source = (run.discovery_context or run.formal_source or run.organization_context)
        pinned = Config.model_validate(run.config)
        return {
            **run.model_dump(
                mode="json",
                include={"id", "workflow", "mode", "state", "phase", "iteration", "created_at",
                         "updated_at", "stop_reason", "last_error", "usage"},
            ),
            "title": title,
            "problem_id": run.problem.id if run.problem and run.workflow != Workflow.FIND else None,
            # Group stages without conflating equal titles or revisions of a statement.
            "problem_key": digest(json.dumps([run.problem.id, run.problem.statement]))
            if run.problem and run.workflow != Workflow.FIND
            else None,
            "source_run_id": getattr(source, "source_run_id", None),
            "shortlist_count": len(run.shortlist),
            "candidate_count": len(run.candidates) if run.workflow != Workflow.ORGANIZE else 0,
            "outcome": research_outcome(run),
            "human_messages": messages.delivered(run),
            "organized": self.organized(run),
            # Which follow-up tasks this run can feed right now.
            "can_formalize": not busy and formal_source.blocker(run) is None,
            "can_organize": not busy and organizable(run),
            # A team run that stopped at its time or call limit continues once the limit is raised.
            "ended_at_limit": at_limit(run, pinned),
            "busy": busy,
            "resources": resources,
            "worker_state": resources["state"]
            if resources and resources["state"] in {"queued", "running"}
            else (worker or {}).get("state"),
            "elapsed_seconds": round(observed if observed is not None else budget.elapsed(run), 1),
            "elapsed_timing_basis": "last_resource_sample"
            if observed is not None
            else "wall_clock",
            "settings": run_settings(pinned, run.workflow),
        }

    def bootstrap(self, config_loader: Callable[[], Config], pool_loader: Callable[[Config], list]):
        defaults, pool, error, lean_status = None, [], None, None
        try:
            config = config_loader()
            defaults, pool = workspace_defaults(config), pool_loader(config)
            lean_status = lean.preflight(config.formalize.lean, self.store.root)
        except (ValueError, OSError) as exc:
            # Validation text quotes the rejected value, which can be a private endpoint or a
            # credential: say what is wrong and where, as the HTTP boundary does.
            reason = validation_summary(exc, "configuration") if isinstance(exc, ValidationError) else exc
            error = f"Local configuration is invalid or unreadable; check config.yaml. {reason}"[:600]
        return {
            "version": __version__,
            "defaults": defaults,
            "pool": pool,
            "lean": lean_status,
            "config_error": error,
            "runs": [self.summary(run) for run in self.store.list_runs()],
            "problems": [present_problem(p) for p in self.store.list_problems()],
            "legacy_runs": self.store.legacy_run_count(),
        }

    def text_artifact(self, run_id, relative, limit=200000):
        path = safe_path(self.store.run_dir(run_id), relative)
        if not path.is_file():
            return {"text": "", "truncated": False}
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        return {
            "text": data[:limit].decode("utf-8", errors="replace"),
            "truncated": len(data) > limit,
        }

    def _attempt_directories(self, run):
        directory = self.store.run_dir(run.id)
        attempts = [safe_path(directory, item["answer"]).parent
                    for item in run.native.history if item.get("answer")]
        for path in (run.native.active_attempt, (run.native.pending_result or {}).get("directory")):
            if path:
                attempts.append(safe_path(directory, path))
        attempts += [safe_path(directory, item["directory"])
                     for item in run.native.solve_team.active_attempts]
        return attempts

    def activity_archive(self, run_id):
        run = self.store.load(run_id)
        return export_activity_archive(self.store.run_dir(run_id), self._attempt_directories(run))

    def detail(self, run_id):
        run = self.store.load(run_id)
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT data FROM events WHERE run_id=? ORDER BY seq DESC LIMIT 100",
                (run_id,),
            ).fetchall()
        team_attempts = run.native.solve_team.active_attempts
        primary = next((a for a in team_attempts if a["worker_id"] == "primary"), None)
        pending = run.native.pending_result
        attempt = (
            run.native.active_attempt
            or (primary or (team_attempts[-1] if team_attempts else {})).get("directory")
            or (pending or {}).get("directory")
        )
        progress = {"text": "", "truncated": False}
        if attempt:
            progress = self.text_artifact(run_id, attempt + "/progress.md")
            if not progress["text"]:
                progress = self.text_artifact(run_id, attempt + "/answer.md")
        if not progress["text"] and run.native.history and run.native.history[-1].get("answer"):
            last = run.native.history[-1]["answer"]
            progress = self.text_artifact(run_id, last)
            attempt = attempt or attempt_directory(last)
        run_dir = self.store.run_dir(run_id)
        prior = [safe_path(run_dir, directory) for item in run.native.history[-20:]
                 if (directory := attempt_directory(item.get("answer")))]
        prior += [safe_path(run_dir, item["directory"]) for item in team_attempts]
        activity = read_run_activity(
            run_dir, safe_path(run_dir, attempt) if attempt else None,
            previous_attempt_directories=prior,
        )
        activity["attempt"] = attempt
        source, authors = run.formal_source, candidate_authors(run)
        return {
            **self.summary(run),
            "team": self.team_detail(run),
            "discovery_request": run.discovery_request,
            "problem": present_problem(run.problem) if run.problem else None,
            "shortlist": [present_problem(p) for p in run.shortlist],
            "shortlist_bindings": {p.id: problem_fingerprint(p) for p in run.shortlist},
            "discovery_context": run.discovery_context.model_dump(mode="json")
            if run.discovery_context
            else None,
            "formal_source": source.model_dump(mode="json", exclude={"summary"}) if source else None,
            "candidates": [candidate_view(c, authors.get(c.id)) for c in run.candidates]
            if run.workflow != Workflow.ORGANIZE else [],
            "events": [json.loads(row[0]) for row in rows],
            "metrics": run_metrics(run),
            "progress": progress,
            "report": self.text_artifact(run_id, "report.md", limit=1000000),
            "artifacts": list_formal_artifacts(run_dir),
            "worker": self.jobs.status(run_id),
            "activity": activity,
            "formal_resources": Coordinator(self.store).snapshot(run_id, "formal"),
            "stop_requested": (run_dir / "stop.requested").exists(),
        }

    def team_detail(self, run: Run):
        if not run.workflow.team:
            return None
        from matharcs.solve.board import SolveBoard

        team = run.native.solve_team
        board = SolveBoard(self.store, run.id)
        settings = Config.model_validate(run.config).team(run.workflow)
        attempts = {
            item["worker_id"]: str(Path(item["answer"]).parent)
            for item in run.native.history
            if item.get("worker_id") and item.get("answer")
        }
        attempts.update({item["worker_id"]: item["directory"] for item in team.active_attempts})
        seats = {slot.id: slot for slot in settings.agent_slots}
        workers = []
        for worker in team.workers.values():
            item = worker.model_dump(mode="json", exclude={"session_id", "response_id"})
            seat = seats.get(worker.slot_id)
            item["agent"] = seat.agent if seat else None
            item["label"] = (seat.label if seat else None) or worker.id
            item["model"] = seat.backend.model if seat else None
            attempt = attempts.get(worker.id)
            item["activity"] = (
                read_activity(safe_path(self.store.run_dir(run.id), attempt + "/activity.json"))
                if attempt
                else None
            )
            item["progress"] = (
                self.text_artifact(run.id, attempt + "/progress.md", limit=20000)
                if attempt
                else None
            )
            workers.append(item)
        # Public UI never receives transport sessions or raw invocation receipts.
        return {
            "seats": settings.parallel_agents,
            "max_groups": settings.max_groups,
            "effective_max_groups": settings.group_limit,
            "rounds": team.rounds,
            "decision": team.decision,
            "groups": [g.model_dump(mode="json") for g in team.groups],
            "workers": workers,
            "supervisor_usage": team.supervisor_usage.model_dump(mode="json"),
            "messages": board.cards(),
            "graph": board.graph(),
            "collaboration": board.collaboration(run),
            "curation_feedback": team.campaign.decisions[-1].get("curation_error") if team.campaign.decisions else None,
            "coordination_policy": policy_view(run, include_history=True),
            "campaign": team.campaign.model_dump(mode="json", include={
                "phase", "review_requested", "last_review_elapsed", "candidate_reviews",
                "summary", "summary_path", "accepted_candidate_id", "closed", "signals",
            }),
            "supervisor_running": any(a["role"] == "supervision" for a in team.active_attempts),
        }
