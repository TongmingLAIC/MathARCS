"""Which runs are driven by the supervised team campaign, and how their work continues."""

from matharcs.models import TEAM_WORKFLOWS, Phase, State, Workflow
from matharcs.runtime import budget

TEAM_PHASES = {Phase.SOLVE, Phase.FORMALIZE}


def supervised(run, config=None):
    """Solve and Formalize are always team campaigns; the deadline never kills a turn."""
    return run.workflow in TEAM_WORKFLOWS and run.phase in TEAM_PHASES


def formalizing(run) -> bool:
    return run.phase == Phase.FORMALIZE


def reopen(run, *, direction: bool) -> None:
    """Continue a team's work; every record is kept.

    Under a new user direction, a result accepted earlier stays accepted on record but no
    longer ends the work by itself: the supervisor decides again with the direction in view.
    """
    state = run.native.solve_team.campaign
    state.closed, state.review_requested, state.dispatch = False, True, []
    state.phase = "planning"
    if direction:
        state.reopened_reviews = len(state.candidate_reviews)


AT_LIMIT = ("This task ended at its time or call limit. Raise that limit to a new total above "
            "what is already used to continue it, or add a direction")
COMPLETE = "This task is complete. Add a direction to continue it"


def ended_by_acceptance(run, config) -> bool:
    """Did the team stop because a result was accepted, rather than at a limit?"""
    state = run.native.solve_team.campaign
    if config.budget.solve_until_budget_exhausted and run.workflow == Workflow.SOLVE:
        return False
    latest = {review["candidate_id"]: (index, review["verdict"])
              for index, review in enumerate(state.candidate_reviews)}
    return any(verdict == "accepted" and index >= state.reopened_reviews
               for index, verdict in latest.values())


def at_limit(run, config) -> bool:
    """A finished team run whose work a time or call limit ended."""
    return (run.workflow in TEAM_WORKFLOWS and run.state == State.COMPLETED
            and run.native.solve_team.campaign.closed and not ended_by_acceptance(run, config))


def cut_short(run, config) -> bool:
    """Such a run, when these limits leave room to continue."""
    return (at_limit(run, config) and budget.remaining(run, config) > 0
            and config.budget.max_iterations - run.iteration > 1
            and not budget.hard_limit_reason(run, config))


def finished(run, config, message=None) -> str | None:
    """Why a finished run cannot continue as requested; None when it can (or is not finished)."""
    if run.state != State.COMPLETED or (message and message.strip()) or cut_short(run, config):
        return None
    return AT_LIMIT if at_limit(run, config) else COMPLETE
