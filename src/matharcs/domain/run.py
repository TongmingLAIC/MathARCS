"""Authoritative checkpoint of one experiment: frozen inputs, team, progress and outcome."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from matharcs.domain.common import Model, Phase, State, Workflow, now
from matharcs.domain.organization import OrganizationContext, OrganizationReport
from matharcs.domain.problem import Problem
from matharcs.domain.proof import Candidate
from matharcs.domain.provenance import DiscoveryContext, FormalizationSource
from matharcs.domain.session import NativeSession, Usage

INTERFACE_VERSION = 3


class Run(Model):
    id: str = Field(pattern=r"^run-[a-f0-9]{12}$")
    # Transport of the primary agent; every worker's own route is pinned in config.team.
    mode: Literal["codex", "chat"]
    interface_version: Literal[3] = INTERFACE_VERSION
    workflow: Workflow
    discovery_request: str | None = None
    discovery_count: int = Field(default=5, ge=1, le=50)
    shortlist: list[Problem] = Field(default_factory=list)
    native: NativeSession = Field(default_factory=NativeSession)
    state: State = State.CREATED
    phase: Phase = Phase.FIND
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)
    iteration: int = 0
    revision: int = 0
    elapsed_seconds: float = 0
    active_since: str | None = None
    problem: Problem | None = None
    source: str | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    discovery_context: DiscoveryContext | None = None
    formal_source: FormalizationSource | None = None
    organization_context: OrganizationContext | None = None
    organization_report: OrganizationReport | None = None
    observations: list[dict] = Field(default_factory=list)
    task_id: str | None = None
    prompt_path: str | None = None
    # Why the run is not running now: a pause notice, or the outcome once it has ended.
    stop_reason: str | None = None
    # The controller's outcome sentence, fixed when the work ended. A pause while the
    # record is being written never rewrites it.
    outcome: str | None = None
    last_error: str | None = None
    usage: Usage = Field(default_factory=Usage)
    config: dict = Field(default_factory=dict)
    environment: dict = Field(default_factory=dict)
