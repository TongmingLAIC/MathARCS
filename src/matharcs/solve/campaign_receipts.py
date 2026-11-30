"""Exactly-once owner-thread accounting and supervisor/worker handshakes."""

from matharcs.formalize import lean
from matharcs.models import CandidateInput, FormalSubmission, Level, now
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime import budget
from matharcs.runtime.milestones import validate_milestone
from matharcs.runtime.workflows import claims_complete
from matharcs.solve import messages
from matharcs.solve.contracts import parse_supervision
from matharcs.solve.lifecycle import formalizing
from matharcs.solve.routes import team_of
from matharcs.storage.core import atomic_write, json_text

UNUSABLE = {"retracted", "needs_recheck", "supervisor_rejected"}


def formal_candidate(milestone, formal: FormalSubmission) -> CandidateInput:
    """Index a formalization like any candidate: the claim is the Lean statement itself."""
    value = milestone.formalization
    files = ", ".join(item.path for item in formal.files)
    return CandidateInput(
        claim=formal.statement,
        proof=(f"Lean 4 formalization. Declarations: {', '.join(formal.declarations)}. "
               f"Sources ({len(formal.files)}): {files}."
               + (f"\n\n{formal.notes}" if formal.notes else "")),
        scope=value.scope, remaining_obligations=value.remaining_obligations,
    )


class CampaignReceipts:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.engine, self.store = coordinator.engine, coordinator.store

    def kernel_required(self, run, config) -> bool:
        return formalizing(run) and config.formalize.lean.required

    def keep_researching(self, run, config) -> bool:
        """Only Solve can usefully continue after an accepted result."""
        return config.budget.solve_until_budget_exhausted and not formalizing(run)

    def usable(self, run, config, candidate) -> bool:
        """Can this exact version be accepted at all, whatever a reviewer says?"""
        if not formalizing(run):
            return candidate.formal is None
        if candidate.formal is None:
            return False
        return lean.kernel_checked(candidate.formal) or not config.formalize.lean.required

    def consume(self, run, receipt, config, board):
        team, state = run.native.solve_team, run.native.solve_team.campaign
        task_id = receipt["task_id"]
        if task_id in state.processed_tasks:
            team.active_attempts = [a for a in team.active_attempts if a["task_id"] != task_id]
            self.store.save(run, "solve_receipt_replayed", task_id=task_id)
            return None
        result = BackendResult(**receipt["result"])
        self.coordinator.attempts.remember(run, receipt)
        messages.confirm(self.store.run_dir(run.id), run, receipt)
        if result.pending:
            self.store.save(run, "solve_remote_pending", task_id=task_id)
            return result.error or "Remote outcome unresolved; resume the existing call"
        self.engine._account(run, result)
        if result.invoked:
            run.iteration += 1
        if receipt["role"] == "supervision":
            counter = run.model_copy(update={"usage": team.supervisor_usage})
            self.engine._account(counter, result)
        history = {
            **{key: receipt.get(key) for key in (
                "task_id", "worker_id", "group", "role", "mode", "model", "provider", "slot_id",
                "route_kind", "codex_auth",
                "invocation_seconds", "source_observed_at", "checkpoint_error",
                "dispatch_reason",
            )},
            "phase": run.phase.value, "status": result.status, "usage": result.usage,
            "runtime": result.runtime, "session_id": result.session_id,
            "answer": receipt["directory"] + "/answer.md",
            "events": receipt["directory"] + (
                "/response.json" if receipt.get("mode", run.mode) == "chat" else "/codex.events.jsonl"
            ),
        }
        error = None
        if receipt["role"] == "research":
            worker = team.workers[receipt["worker_id"]]
            worker.turns += int(result.invoked)
            worker.state = ("completed" if result.status == BackendStatus.COMPLETED
                            else "limited" if result.status == BackendStatus.RATE_LIMITED else "interrupted")
            board_key = self.coordinator.publish_result(run, receipt, board)
            signal = {
                "task_id": task_id, "worker_id": worker.id, "group": receipt["group"],
                "status": "unsolved", "summary": receipt.get("checkpoint_error") or result.error
                or "Attempt returned without a result.", "answer": history["answer"],
                "candidate_id": None,
                "board_key": board_key,
            }
            if result.status == BackendStatus.COMPLETED and receipt.get("milestone"):
                milestone = validate_milestone(
                    run.model_copy(update={"task_id": task_id}), receipt["milestone"]
                )
                history["milestone"] = milestone.model_dump(mode="json")
                signal["summary"] = milestone.summary
                if milestone.kind == "candidate":
                    candidate = self.engine._candidate(run, milestone.candidate)
                    signal["candidate_id"] = candidate.id
                    signal["status"] = "claimed_complete" if claims_complete(candidate) else "partial"
                elif milestone.kind == "formalization" and receipt.get("formal"):
                    formal = FormalSubmission.model_validate(receipt["formal"])
                    candidate = self.engine._candidate(run, formal_candidate(milestone, formal), formal)
                    if lean.kernel_checked(formal):
                        candidate.level = Level.KERNEL_CHECKED
                    signal["candidate_id"] = candidate.id
                    signal["mechanical_check"] = (formal.receipt or {}).get("status")
                    if not claims_complete(candidate):
                        signal["status"] = "partial"
                    elif self.usable(run, config, candidate):
                        signal["status"] = "claimed_complete"
                    else:
                        # A complete claim the kernel did not accept is simply not complete.
                        signal["status"] = "check_failed"
                    history["mechanical_check"] = signal["mechanical_check"]
            state.signals.append(signal)
            # Review is a separate checkpoint, even for a complete claim.
            state.review_requested = True
        elif result.status == BackendStatus.COMPLETED:
            state.supervision_overruns = 0
            try:
                decision = parse_supervision(result.text, run, receipt, config)
                self.apply_decision(run, receipt, decision, config, board)
                history["supervision"] = decision.model_dump(mode="json")
            except ValueError as exc:
                error = f"Supervision needs correction: {exc}"
                # Resume clears last_error; preserve actionable feedback with the failed turn.
                history["checkpoint_error"] = error
        else:
            state.review_requested = True
        if result.status != BackendStatus.COMPLETED and not receipt.get("recovered"):
            error = result.error or str(result.status)
            if receipt.get("overran_deadline"):
                # The next supervision prompt asks for the checkpoint this turn did not return,
                # or, if the provider never began it, simply asks for the review again.
                history["overran_deadline"] = True
                if result.runtime.get("never_started"):
                    history["never_started"] = True
                state.supervision_overruns += 1
                if state.supervision_overruns == 1:
                    # Its conversation holds what it worked out: ask once more instead of
                    # stopping the whole team. A second overrun in a row pauses the run.
                    error = None
            if self.coordinator.attempts.refused_length(run, receipt):
                # The provider refused a continued hosted conversation's length: this agent's
                # next call starts a new one (attempts.renew). A new one refused again pauses.
                history["conversation_refused"] = True
                error = None
            if receipt["role"] == "research" and result.status == BackendStatus.RATE_LIMITED:
                # This seat's account reached its limit: it sits out, its words go to the
                # supervisor as its signal, and the others go on. A supervisor's limit, or
                # every seat's, still pauses the run (campaign.py); no account is swapped in.
                history["sat_out"] = True
                error = None
        state.processed_tasks.append(task_id)
        team.active_attempts = [a for a in team.active_attempts if a["task_id"] != task_id]
        run.native.history.append(history)
        if result.status == BackendStatus.COMPLETED:
            self.coordinator.runner._record_tool_observations(run, result, receipt)
        run.last_error = error
        # The receipt, usage, signal, decision and active-attempt removal commit together.
        self.store.save(run, "solve_signal_recorded", task_id=task_id, role=receipt["role"], error=error)
        return error

    def apply_decision(self, run, attempt, decision, config, board):
        team, state = run.native.solve_team, run.native.solve_team.campaign
        settings = team_of(run, config)
        candidates = {c.id: c for c in run.candidates}
        submitted = {r.candidate_id: r for r in decision.solution_reviews}
        required = {
            s["candidate_id"] for s in state.signals
            if s["task_id"] in attempt["signal_ids"] and s["status"] == "claimed_complete"
        }
        if not required <= submitted.keys():
            raise ValueError("Review every complete result signal before assigning more work")
        if not set(attempt.get("board_review_keys", [])) <= {r.key for r in decision.board_reviews}:
            raise ValueError("Review each queued board theorem; use needs_work when evidence is insufficient")
        closing = attempt["purpose"] == "closing"
        # Validate all exact candidate versions before recording any acceptance.
        for review in decision.solution_reviews:
            candidate = candidates.get(review.candidate_id)
            if (candidate is None or candidate.sha256 != review.candidate_sha256
                    or attempt["candidate_hashes"].get(candidate.id) != candidate.sha256):
                raise ValueError("Result review references a different candidate version")
            if review.verdict == "accepted" and not claims_complete(candidate):
                raise ValueError("A partial or conditional result cannot be accepted as the full result")
            if review.verdict == "accepted" and not self.usable(run, config, candidate):
                raise ValueError(
                    "A formalization cannot be accepted unless the controller's Lean check of "
                    "those exact sources passed; use needs_work and cite the check result"
                    if formalizing(run) else
                    "Only an informal proof candidate can be accepted in Solve"
                )
        for review in decision.board_reviews:
            board.review(review, attempt["task_id"], snapshot_hashes=attempt["board_hashes"])
        messages = {m["key"]: m for m in board.messages()}
        new_reviews = []
        for review in decision.solution_reviews:
            if any(key not in messages for key in review.depends_on):
                raise ValueError("Result review references an unknown board prerequisite")
            if review.verdict == "accepted" and any(
                messages[key]["standing"] != "supervisor_accepted" for key in review.depends_on
            ):
                raise ValueError("Accept board prerequisites before accepting a dependent result")
            sources = [s["board_key"] for s in state.signals if s["candidate_id"] == review.candidate_id
                       and s.get("board_key")]
            if review.verdict == "accepted" and any(
                messages[key]["standing"] in UNUSABLE for key in sources
            ):
                raise ValueError("The submitted result was challenged; request a corrected version")
            new_reviews.append({
                **review.model_dump(mode="json"), "task_id": attempt["task_id"], "time": now(),
                "dependency_reviews": {
                    key: (messages[key].get("supervisor_review") or {}).get("id")
                    for key in review.depends_on
                },
                "source_keys": sources,
            })
        # A validated full result can close admissions before the time limit.
        # Check the proposed reviews before committing them: an empty plan
        # alone must never end unsolved research.
        acceptance_ends_research = bool(
            not self.keep_researching(run, config)
            and self.accepted(run, board, config, additional_reviews=new_reviews,
                              since=state.reopened_reviews)
        )
        if not closing and not decision.groups and not acceptance_ends_research:
            raise ValueError("Supply a bounded capacity plan with optional suggestions; only the scheduler ends admissions")
        from matharcs.solve.coordination_policy import decide as decide_policy

        policy_update = decide_policy(run, attempt, decision.coordination_update)
        curation_error = None
        try:
            board.curate(decision.board_curation, attempt["task_id"], snapshot_hashes=attempt["board_hashes"])
        except ValueError as exc:
            # Optional visibility maintenance must not abort good research when a
            # live publication/focus protects a node after the frozen snapshot.
            curation_error = str(exc)
        state.candidate_reviews.extend(new_reviews)
        for review in new_reviews:
            # A reviewer's opinion never overrides a kernel fact about a formalization.
            candidate = candidates[review["candidate_id"]]
            if candidate.formal is None:
                candidate.level = {"accepted": Level.TEAM_ACCEPTED, "rejected": Level.REJECTED}.get(
                    review["verdict"], Level.CLAIMED)
        state.acknowledged_signals = list(dict.fromkeys([
            *state.acknowledged_signals, *attempt["signal_ids"],
        ]))
        state.decisions.append({"task_id": attempt["task_id"], "purpose": attempt["purpose"],
                                "rationale": decision.rationale, "summary": decision.summary,
                                "board_curation": [a.model_dump(mode="json") for a in decision.board_curation],
                                "curation_error": curation_error,
                                "coordination_update": policy_update,
                                "coordination_observation": (attempt.get("coordination_snapshot") or {}).get("observation")})
        state.summary = decision.summary
        state.last_review_elapsed = budget.elapsed(run)
        state.review_requested = any(
            s["task_id"] not in state.acknowledged_signals for s in state.signals
        )
        team.decision, team.groups = decision.rationale, decision.groups or team.groups
        # When all workers have already returned, this successful review's
        # required synthesis is also the closing report; do not buy a redundant turn.
        state.closed = closing or bool(
            acceptance_ends_research
            and not state.review_requested
            and not any(a["task_id"] != attempt["task_id"] for a in team.active_attempts)
        )
        # Publish the synthesis itself; failed routes become accessible next-turn evidence.
        from matharcs.solve.board import Message

        workspace = self.coordinator.path(run, attempt["workspace"])
        board.publish("supervisor", "supervision", Message(
            id=attempt["task_id"], kind="result", title="Supervisor synthesis",
            body=decision.summary,
        ), workspace)
        state.dispatch = []
        if not state.closed and not acceptance_ends_research:
            # Do not mutate busy workers' assignments in the authoritative checkpoint.
            snapshot = run.model_copy(deep=True)
            for worker in self.coordinator.selected_workers(snapshot, config, settings.parallel_agents):
                existing = team.workers.get(worker.id)
                if existing is None or existing.state not in ("running", "limited"):
                    team.workers[worker.id] = worker
                    state.dispatch.append(worker.id)
            team.rounds += 1

    def accepted(self, run, board, config=None, *, additional_reviews=(), since=0):
        """The newest version whose acceptance still stands on its exact evidence.

        ``since`` counts only acceptances from that review onward: the ones that can end
        the work after the user gave a new direction.
        """
        from matharcs.config import Config

        config = config or Config.model_validate(run.config)
        state = run.native.solve_team.campaign
        latest = {r["candidate_id"]: (index, r) for index, r in
                  enumerate((*state.candidate_reviews, *additional_reviews))}
        messages = {m["key"]: m for m in board.messages()}
        for candidate in reversed(run.candidates):
            index, review = latest.get(candidate.id, (0, None))
            if not review or review["verdict"] != "accepted" or index < since:
                continue
            if candidate.sha256 != review["candidate_sha256"] or not self.usable(run, config, candidate):
                continue
            if any(messages[key]["standing"] in UNUSABLE for key in review.get("source_keys", [])):
                continue
            if all(
                messages[key]["standing"] == "supervisor_accepted"
                and (messages[key].get("supervisor_review") or {}).get("id") == version
                for key, version in review["dependency_reviews"].items()
            ):
                return candidate.id
        return None

    def outcome(self, run) -> str:
        """One honest sentence for the finished run. Never stronger than its evidence."""
        state = run.native.solve_team.campaign
        accepted = next((c for c in run.candidates if c.id == state.accepted_candidate_id), None)
        if formalizing(run):
            if accepted is not None and accepted.level == Level.KERNEL_CHECKED:
                return ("Formalization kernel-checked and its statement accepted by the supervisor; "
                        "a human should confirm the Lean statement matches the problem")
            if accepted is not None:
                return "Formalization draft accepted WITHOUT a kernel check; treat it as unverified"
            if any(c.level == Level.KERNEL_CHECKED for c in run.candidates):
                return "Partial formalization: some declarations are kernel-checked; the target is not"
            return "No kernel-checked formalization was produced in this run"
        if accepted is not None:
            return ("Solve concluded: the supervisor accepted a complete proof (a team review, "
                    "not a formal verification)")
        if run.candidates:
            return "Solve concluded with partial results; the problem is not accepted as solved"
        return "Solve concluded without a candidate proof"

    def summarize(self, run, board):
        state = run.native.solve_team.campaign
        state.accepted_candidate_id = self.accepted(run, board)
        state.summary_path = "solve/summary.md"
        formal = formalizing(run)
        text = f"# {'Formalization' if formal else 'Solve'} summary\n\n{self.outcome(run)}.\n\n"
        text += (
            "The Lean receipts below are the controller's own checks of exact source bytes. "
            "Whether a formal statement faithfully expresses the problem is a reviewer's opinion "
            "until a human confirms it.\n\n" if formal else
            "Supervisor opinions are team reviews by another model session, not formal "
            "verification. Send a result that matters on to Formalize.\n\n"
        )
        text += f"## Original problem\n\n{run.problem.statement}\n\n## Synthesis\n\n{state.summary}\n\n"
        if formal:
            text += "## Submitted formalizations\n\n" + "\n".join(
                f"- {c.id}: {((c.formal.receipt or {}).get('status') if c.formal else 'n/a')} · "
                f"{c.scope} · {', '.join(c.formal.declarations) if c.formal else ''}"
                for c in run.candidates
            ) + "\n\n"
        text += "## Attempts and remaining work\n\n" + "\n".join(
            f"- {s['worker_id']}: {s['status']} — {s['summary']} ({s['answer']})" for s in state.signals
        )
        text += "\n\n## Evidence\n\nSee workspace/bulletin/graph.json and the linked immutable messages/materials.\n"
        theorems = [m for m in board.messages() if m.get("theorem")]
        if theorems:
            text += "\nBoard theorem opinions (unreviewed entries remain untrusted):\n\n" + "\n".join(
                f"- {m['key']}: {m['standing']} — {m['title']}" for m in theorems
            ) + "\n"
        atomic_write(self.coordinator.path(run, state.summary_path), text)
        atomic_write(self.coordinator.path(run, "solve/supervision.json"), json_text(state))
