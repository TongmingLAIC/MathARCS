"""Durable native sessions, research teams, and usage accounting fields."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from matharcs.domain.common import Model


class Usage(Model):
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    measured_calls: int = 0
    unknown_calls: int = 0
    # Provider accounts own billing; MathARCS only reports tokens.
    external_cost_usd: float | None = None


class SolveGroup(Model):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    agents: int = Field(ge=1, le=32, strict=True)
    mode: Literal["independent", "peer", "critique"] = "peer"
    objective: str = Field(min_length=1, max_length=8000,
                          description="Optional research suggestion, not a compulsory route. "
                          "Agents may choose another approach and declare it on the board.")


class SolveWorker(Model):
    id: str
    group: str
    mode: str
    objective: str
    # Durable credential/transport binding, independent of changing research groups.
    slot_id: str | None = None
    session_id: str | None = None
    response_id: str | None = None
    # "limited": its account reached its usage limit; it sits out until the run is resumed.
    state: Literal["idle", "running", "completed", "interrupted", "limited"] = "idle"
    turns: int = 0


class SolveCampaign(Model):
    """Checkpointed supervisor/worker handshake shared by Solve and Formalize."""

    phase: Literal["planning", "researching", "draining", "closing", "completed"] = "planning"
    processed_tasks: list[str] = Field(default_factory=list)
    signals: list[dict] = Field(default_factory=list)
    acknowledged_signals: list[str] = Field(default_factory=list)
    dispatch: list[str] = Field(default_factory=list)
    candidate_reviews: list[dict] = Field(default_factory=list)
    decisions: list[dict] = Field(default_factory=list)
    last_review_elapsed: float = 0
    review_requested: bool = False
    accepted_candidate_id: str | None = None
    summary: str = ""
    summary_path: str | None = None
    closed: bool = False
    # Number of candidate reviews on record when the user last gave a new direction. An
    # acceptance older than that stays on record but no longer ends the work by itself.
    reopened_reviews: int = 0
    # Supervision turns in a row that reached their deadline without a checkpoint. The first
    # is continued in the same conversation; a second pauses the run.
    supervision_overruns: int = 0


class SolveTeam(Model):
    groups: list[SolveGroup] = Field(default_factory=list)
    workers: dict[str, SolveWorker] = Field(default_factory=dict)
    active_attempts: list[dict] = Field(default_factory=list)
    supervisor_session_id: str | None = None
    supervisor_response_id: str | None = None
    supervisor_usage: Usage = Field(default_factory=Usage)
    decision: str | None = None
    rounds: int = 0
    campaign: SolveCampaign = Field(default_factory=SolveCampaign)
    # Messages a person sent one seat, and how each reached it (solve/messages.py).
    operator_messages: list[dict] = Field(default_factory=list)


class NativeSession(Model):
    # The single conversation of a Find or Organize assistant. Team workflows keep
    # one conversation per worker in solve_team instead.
    solver_session_id: str | None = None
    solver_response_id: str | None = None
    active_attempt: str | None = None
    pending_result: dict | None = None
    history: list[dict] = Field(default_factory=list)
    steering: str | None = None
    checkpoint_error: str | None = None
    solve_team: SolveTeam = Field(default_factory=SolveTeam)
