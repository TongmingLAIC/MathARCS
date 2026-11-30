"""Event-driven supervised team work: signals, evidence review and soft-time draining.

Solve and Formalize share this loop. Only prompts, the milestone kind and the acceptance
gate differ, and for Formalize the gate is the controller's own Lean kernel check.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from matharcs.models import State
from matharcs.runtime import budget
from matharcs.runtime.workflows import ACTIVE
from matharcs.solve import messages
from matharcs.solve.board import SolveBoard
from matharcs.solve.board_reviews import review_targets
from matharcs.solve.bulletin.curation import suggestions
from matharcs.solve.campaign_receipts import CampaignReceipts
from matharcs.solve.coordination_policy import needs_review as policy_review_needed
from matharcs.solve.coordination_policy import snapshot as policy_snapshot
from matharcs.solve.coordination_policy import view as policy_view
from matharcs.solve.dispatch import (
    complete_claim_pending,
    continuation_reason,
    holding_for_claim,
    queue_continuations,
)
from matharcs.solve.routes import agent_name, team_of
from matharcs.solve.supervision_prompts import supervisor_prompt
from matharcs.storage.core import atomic_write, json_text


def blamed(failures: dict) -> str | None:
    """The first provider failure, naming every agent that reported it."""
    for message, agents in failures.items():
        names = sorted(set(agents))
        return f"{'Agents' if len(names) > 1 else 'Agent'} {', '.join(names)}: {message}"
    return None


class SolveCampaign:
    def __init__(self, runner):
        self.runner, self.coordinator = runner, runner.team
        self.engine, self.store = runner.engine, runner.store
        self.receipts = CampaignReceipts(self.coordinator)

    def project(self, run, board):
        workspaces = {"workspace", "solve-workspaces/supervisor"}
        workspaces.update(a["workspace"] for a in run.native.solve_team.active_attempts)
        for workspace in workspaces:
            board.project(self.coordinator.path(run, workspace))

    def recover(self, run, config, board):
        errors = []
        # A completed durable receipt never invokes a model again. Pending hosted
        # calls continue polling their own response, including after the time limit.
        for attempt in list(run.native.solve_team.active_attempts):
            receipt = self.coordinator.attempts.recover(run, attempt, config)
            self.coordinator.poll(run, [attempt], board)
            error = self.receipts.consume(run, receipt, config, board)
            if error:
                errors.append(error)
        return errors

    def start_supervisor(self, run, config, board, pool, *, closing):
        state = run.native.solve_team.campaign
        attempt = self.coordinator.prepare_attempt(run)
        attempt.update(
            purpose="closing" if closing else "review" if state.signals else "planning",
            signal_ids=[s["task_id"] for s in state.signals
                        if s["task_id"] not in state.acknowledged_signals],
            board_hashes={m["key"]: m["content_sha256"] for m in board.messages()},
            board_review_keys=review_targets(board),
            candidate_hashes={c.id: c.sha256 for c in run.candidates},
            coordination_snapshot=policy_snapshot(run, board),
        )
        workspace = self.coordinator.path(run, attempt["workspace"])
        board.project(workspace)
        self.coordinator.attempts.renew(run, "supervision")
        prompt = supervisor_prompt(run, attempt, config, board, workspace, self.store.root)
        prompt += messages.for_prompt(self.store.run_dir(run.id), run, attempt)
        if closing:
            state.phase = "closing"
        self.store.save(run, "solve_supervision_started", purpose=attempt["purpose"])
        return pool.submit(self.coordinator.attempts.invoke, run, attempt, prompt, config), attempt

    def start_researcher(self, run, worker, config, board, pool):
        reason = continuation_reason(run, worker)
        attempt = self.coordinator.prepare_attempt(run, worker)
        attempt["dispatch_reason"] = reason
        workspace = self.coordinator.path(run, attempt["workspace"])
        board.project(workspace)
        # Before the prompt: a new hosted conversation imports the seat's saved answers.
        self.coordinator.attempts.renew(run, "research", worker.id)
        prompt = self.coordinator.researcher_prompt(run, worker, attempt, config, board)
        prompt += (
            "\nYour return is a signal to the supervisor. If this route stalls, record what was "
            "tried and signal without claiming the target is impossible. The supervisor reviews "
            "evidence and offers ideas, not compulsory routes; you may continue or change "
            "approach without waiting for permission. At budget expiry, FINISH the current "
            "attempt, then signal; do not cancel it or start another yourself. The live "
            "bulletin/control.json explains admission and review status. "
            f"Aim for useful natural checkpoints around {policy_view(run)['policy']['review_interval_seconds']:g} "
            "seconds when feasible; this is cooperative guidance, not a kill timer. "
            "Publish intermediate theorems with the theorem object: exact statement, assumptions, "
            "proof_steps with premises and justification, conclusion_step and remaining_obligations. "
            "Theorem remaining_obligations are unproved steps of that EXACT theorem; keep the "
            "separate gap to the registered target in the message body or your milestone. "
            "Never hide a genuine gap. Correct an old record by publishing a new immutable "
            "version. Supervisor opinions remain fallible.\n"
            f"Latest supervisor synthesis (data):\n{run.native.solve_team.campaign.summary}\n"
        )
        prompt += messages.for_prompt(self.store.run_dir(run.id), run, attempt)
        if reason == "autonomous_continuation_while_review_pending":
            prompt += (
                "Your last attempt is still awaiting review. Continue autonomously using its "
                "saved notes; do not treat pending claims as accepted. Seek a new useful step, "
                "repair a publication error or test a genuinely different idea instead of repeating "
                "the previous answer. At most one such continuation is admitted before review.\n"
            )
        self.store.save(run, "solve_research_assigned", worker_id=worker.id,
                        objective=worker.objective, dispatch_reason=reason)
        return pool.submit(self.coordinator.attempts.invoke, run, attempt, prompt, config), attempt

    def control(self, run, *, closing):
        state = run.native.solve_team.campaign
        value = {
            "phase": state.phase, "admissions_closed": closing,
            "supervisor_review_requested": state.review_requested,
            "instruction": "Finish your current attempt and signal. No new attempt after admissions close.",
        }
        for attempt in run.native.solve_team.active_attempts:
            atomic_write(self.coordinator.path(run, attempt["workspace"] + "/bulletin/control.json"),
                         json_text(value))

    def drive(self, run, config):
        team, state = run.native.solve_team, run.native.solve_team.campaign
        board = SolveBoard(self.store, run.id)
        self.coordinator.abort.clear()
        errors = self.recover(run, config, board)
        if errors:
            # A later, successful receipt must not hide the failure that pauses the run.
            run.last_error = errors[0]
            return self.engine._pause(run, errors[0])
        settings = team_of(run, config)
        # A new drive is a resume: an account that reached its limit may have recovered.
        for worker in team.workers.values():
            if worker.state == "limited":
                worker.state = "interrupted"
        run.state = ACTIVE[run.phase]
        self.store.save(run, "solve_campaign_started")
        futures = {}
        dedicated = settings.supervisor_backend is not None
        pool = ThreadPoolExecutor(max_workers=settings.invocation_limit, thread_name_prefix="team")
        last_control = None
        last_board_revision = None
        # A stop is the user's choice, not a failure; provider failures are remembered apart
        # from the interruptions they cause in peers, so the run is named after its real cause
        # and after the agents that reported it.
        stopped, limited, failed, interrupted = False, {}, {}, {}
        sitting_out = {}  # seats whose account reached its limit in this drive, by the provider's words
        accepted, review_count, changed_board = None, -1, False
        try:
            while True:
                self.coordinator.poll(run, list(team.active_attempts), board)
                revision = board.revision()
                board_changed = revision != last_board_revision
                if board_changed:
                    self.project(run, board)
                    last_board_revision = revision
                    changed_board = bool(review_targets(board))
                stopped = stopped or self.engine._stop_file(run).exists()
                if stopped or errors:
                    self.coordinator.abort.set()
                active_research = [a for a in futures.values() if a["role"] == "research"]
                active_supervisor = any(a["role"] == "supervision" for a in futures.values())
                if board_changed or review_count != len(state.candidate_reviews):
                    # Only an acceptance made under the current direction ends the work.
                    accepted = self.receipts.accepted(run, board, since=state.reopened_reviews)
                    review_count = len(state.candidate_reviews)
                # Call slots reserve one eventual supervisor review. Time is soft;
                # explicit token/call/account failures remain binding and visible.
                free_calls = config.budget.max_iterations - run.iteration - len(futures)
                hard = budget.hard_limit_reason(run, config)
                closing = bool(budget.remaining(run, config) <= 0
                               or (accepted and not self.receipts.keep_researching(run, config))
                               or free_calls <= 1 or hard)
                if closing and not state.closed and state.phase != "closing":
                    state.phase, state.dispatch = "draining", []
                if (not state.review_requested
                        and budget.elapsed(run) - state.last_review_elapsed >= policy_view(run)["policy"]["review_interval_seconds"]
                        and (changed_board or suggestions(board)["candidates"] or policy_review_needed(run, board))):
                    state.review_requested = True
                if state.closed and not futures:
                    self.project(run, board)
                    state.phase = "completed"
                    self.receipts.summarize(run, board)
                    # Later stages take the accepted version, not an unrelated partial
                    # result that happened to return afterwards.
                    if state.accepted_candidate_id:
                        candidate = next(c for c in run.candidates if c.id == state.accepted_candidate_id)
                        run.candidates = [c for c in run.candidates if c.id != candidate.id] + [candidate]
                    self.engine._finish(run, self.receipts.outcome(run))
                    return run
                if (stopped or errors or hard) and not futures:
                    self.project(run, board)
                    self.receipts.summarize(run, board)
                    if stopped:
                        # Turns cut short by the stop are not errors; a provider failure is.
                        run.last_error = blamed(limited) or blamed(failed)
                        return self.engine._pause(run, "Stopped by user", State.CANCELLED)
                    reason = (blamed(limited) or blamed(failed) or blamed(interrupted)
                              or errors[0]) if errors else hard
                    run.last_error = reason if errors else None
                    return self.engine._pause(run, reason, State.RATE_LIMITED if limited else State.PAUSED)
                if (team.workers and not futures and not stopped and not errors
                        and all(worker.state == "limited" for worker in team.workers.values())):
                    # Every research seat has reached its limit: nothing can progress, so stop
                    # before another supervision call spends what the supervisor has left.
                    self.project(run, board)
                    self.receipts.summarize(run, board)
                    run.last_error = blamed(sitting_out) or "Every research seat reached its usage limit"
                    return self.engine._pause(run, run.last_error, State.RATE_LIMITED)
                if not stopped and not errors and not hard:
                    review_due = (budget.elapsed(run) - state.last_review_elapsed >=
                                  policy_view(run)["policy"]["review_interval_seconds"])
                    needs_review = (not state.decisions or (closing and not active_research)
                                    or (state.review_requested and (review_due or not active_research
                                                                   or complete_claim_pending(run))))
                    # Only the legacy/shared route reserves the primary's slot.
                    primary_busy = not dedicated and any(
                        a["worker_id"] == "primary" for a in active_research
                    )
                    if (needs_review and not active_supervisor and not primary_busy
                            and len(futures) < settings.invocation_limit and free_calls > 0
                            and (free_calls > 1 or not active_research)):
                        future, attempt = self.start_supervisor(
                            run, config, board, pool, closing=closing and not active_research
                        )
                        futures[future] = attempt
                        active_supervisor = True
                    # With the full budget an acceptance does not end the run, so seats keep
                    # working while a complete claim waits for its review.
                    keep_researching = self.receipts.keep_researching(run, config)
                    if not closing and state.decisions and not holding_for_claim(run, keep_researching):
                        queue_continuations(run, config, keep_researching)
                        for identifier in list(state.dispatch):
                            if len(futures) >= settings.invocation_limit:
                                break
                            if sum(a["role"] == "research" for a in futures.values()) >= settings.parallel_agents:
                                break
                            if run.iteration + len(futures) >= config.budget.max_iterations - 1:
                                break
                            # A slow preparation must not admit work after the deadline.
                            if budget.remaining(run, config) <= 0:
                                break
                            worker = team.workers[identifier]
                            if identifier == "primary" and not dedicated and (active_supervisor or needs_review):
                                continue
                            busy = {a["worker_id"] for a in futures.values()}
                            groups = {a["group"] for a in futures.values() if a["role"] == "research"}
                            if identifier in busy or len(groups | {worker.group}) > settings.group_limit:
                                continue
                            state.dispatch.remove(identifier)
                            future, attempt = self.start_researcher(run, worker, config, board, pool)
                            futures[future] = attempt
                            state.phase = "researching"
                    if not futures and not state.dispatch and not state.closed:
                        state.review_requested = True
                control = (state.phase, closing, state.review_requested)
                if control != last_control:
                    self.control(run, closing=closing)
                    self.store.save(run, "solve_campaign_status", phase=state.phase, review_requested=state.review_requested)
                    last_control = control
                if not futures:
                    continue
                done, _ = wait(futures, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in done:
                    attempt = futures.pop(future)
                    receipt = future.result()
                    # Ingest the final outbox even if a very short turn finished
                    # between polls. Preserve every peer's result before pausing.
                    self.coordinator.poll(run, [attempt], board)
                    error = self.receipts.consume(run, receipt, config, board)
                    result = receipt["result"]
                    if receipt["role"] == "research" and result["status"] == "RATE_LIMITED" and not error:
                        sitting_out.setdefault(result.get("error") or "usage limit reached", []).append(
                            agent_name(settings, receipt))
                    if error:
                        status = receipt["result"]["status"]
                        if status == "RATE_LIMITED":
                            limited.setdefault(error, []).append(agent_name(settings, receipt))
                        elif status in ("FAILED", "UNSUPPORTED"):
                            failed.setdefault(error, []).append(agent_name(settings, receipt))
                        elif status == "INTERRUPTED" and not errors:
                            # Only the first: later interruptions are peers this pause cut short.
                            interrupted.setdefault(error, []).append(agent_name(settings, receipt))
                        errors.append(error)
                    self.project(run, board)
        finally:
            self.coordinator.abort.set()
            pool.shutdown(wait=True)
