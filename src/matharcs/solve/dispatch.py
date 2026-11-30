"""Which workers run next: a bounded plan, and bounded autonomy while a review is pending."""

from matharcs.models import SolveGroup, SolveWorker


def seat_worker(position, slot):
    """The conversation ID of a team's seat: the first seat is the primary."""
    return "primary" if position == 0 else f"slot-{slot.id}"


def selected_workers(run, config, slots):
    """Clamp a saved plan to current budgets while retaining inactive conversations."""
    team, settings = run.native.solve_team, config.team(run.workflow)
    groups = team.groups or [SolveGroup(
        id="research", agents=len(settings.agent_slots) or 1,
        objective=run.problem.statement[:8000],
    )]
    selected = []
    # A resumed run may lower the cap even if supervision times out or returns
    # an invalid plan. Saved inactive conversations are kept, never launched.
    for group in groups[: settings.group_limit]:
        for index in range(group.agents):
            if len(selected) >= min(settings.parallel_agents or 1, slots):
                break
            slot = settings.agent_slots[len(selected)] if settings.agent_slots else None
            identifier = seat_worker(len(selected), slot) if slot or not selected else f"{group.id}-{index + 1}"
            # Preserve every conversation even when a group is temporarily inactive.
            worker = team.workers.get(identifier) or SolveWorker(
                id=identifier,
                group=group.id,
                mode=group.mode,
                objective=group.objective,
                slot_id=slot.id if slot else None,
            )
            if worker.slot_id != (slot.id if slot else None):
                raise ValueError("A team conversation cannot be reassigned to another seat")
            worker.group, worker.mode, worker.objective = group.id, group.mode, group.objective
            team.workers[identifier] = worker
            selected.append(worker)
    return selected


def pending_signals(run):
    state = run.native.solve_team.campaign
    acknowledged = set(state.acknowledged_signals)
    return [s for s in state.signals if s["task_id"] not in acknowledged]


def complete_claim_pending(run):
    return any(s["status"] == "claimed_complete" for s in pending_signals(run))


def holding_for_claim(run, keep_researching):
    """Research waits for the review of a complete claim only when accepting it ends the run."""
    return complete_claim_pending(run) and not keep_researching


def queue_continuations(run, config, keep_researching=False):
    """Allow one extra attempt per worker ahead of review, never an unbounded retry loop.

    The current plan determines capacity/identity only. A worker chooses its own
    mathematical route and declares it on the board. No additional seats/accounts.
    """
    team, state = run.native.solve_team, run.native.solve_team.campaign
    if not state.decisions or state.closed or holding_for_claim(run, keep_researching):
        return
    busy = {a["worker_id"] for a in team.active_attempts}
    pending = pending_signals(run)
    eligible = {w.id for w in team.workers.values() if w.state == "completed"
                and w.id not in busy and w.id not in state.dispatch
                and sum(s["worker_id"] == w.id for s in pending) == 1}
    if not eligible:
        return
    planned = selected_workers(run.model_copy(deep=True), config,
                               config.team(run.workflow).parallel_agents)
    for planned_worker in planned:
        identifier = planned_worker.id
        worker = team.workers.get(identifier)
        if worker is None or identifier not in eligible:
            continue
        # Preserve the active plan's capacity and the worker's pinned conversation.
        worker.group, worker.mode, worker.objective = (
            planned_worker.group, planned_worker.mode, planned_worker.objective,
        )
        state.dispatch.append(identifier)


def continuation_reason(run, worker):
    if any(s["worker_id"] == worker.id for s in pending_signals(run)):
        return "autonomous_continuation_while_review_pending"
    return "supervisor_capacity_plan"
