"""Validated browser requests. Agent routes come from the pool, never from the form."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, StrictBool, model_validator

from matharcs.config import IDENTIFIER, Config
from matharcs.models import Model

RUN_ID = r"^run-[a-f0-9]{12}$"


class Options(Model):
    """One-run limits. They never change who is seated or which account is used."""

    budget_minutes: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    max_iterations: int | None = Field(default=None, gt=0)
    max_groups: int | None = Field(default=None, ge=1, le=32, strict=True)
    full_budget: StrictBool | None = None
    adaptive_coordination: StrictBool | None = None

    def apply(self, config: Config, workflow: str) -> Config:
        config = Config.model_validate(config.model_dump(mode="json"))
        if self.budget_minutes is not None:
            config.budget.max_wall_time_minutes = self.budget_minutes
        if self.max_iterations is not None:
            config.budget.max_iterations = self.max_iterations
        team_only = {"max_groups": self.max_groups, "adaptive_coordination": self.adaptive_coordination}
        if workflow not in {"solve", "formalize"}:
            if any(value is not None for value in team_only.values()) or self.full_budget is not None:
                raise ValueError("Group limits, adaptive coordination and full-budget research apply to team workflows")
            return config
        team = config.team(workflow)
        for field, value in team_only.items():
            if value is not None:
                setattr(team, field, value)
        if self.full_budget is not None:
            if workflow != "solve":
                raise ValueError("Full-budget research applies only to Solve")
            config.budget.solve_until_budget_exhausted = self.full_budget
        return config


class TeamSelection(Model):
    agents: list[str] = Field(min_length=1, max_length=32)
    supervisor: str | None = Field(default=None, pattern=IDENTIFIER)


class StartRequest(Model):
    workflow: Literal["solve", "formalize", "find", "organize"]
    # Solve / Formalize: who works on it.
    team: TeamSelection | None = None
    # Find / Organize: the single assistant.
    agent: str | None = Field(default=None, pattern=IDENTIFIER)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    reasoning_effort: str | None = Field(default=None, min_length=1, max_length=50)
    # Problem input.
    problem_id: str | None = Field(default=None, max_length=100)
    statement: str | None = Field(default=None, max_length=30000)
    title: str | None = Field(default=None, max_length=200)
    from_discovery: str | None = Field(default=None, pattern=RUN_ID)
    discovery_problem_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    # Formalize / Organize source.
    from_run: str | None = Field(default=None, pattern=RUN_ID)
    candidate_id: str | None = Field(default=None, pattern=r"^candidate-[a-f0-9]{12}$")
    proof: str | None = Field(default=None, max_length=100000)
    # Find.
    query: str | None = Field(default=None, max_length=30000)
    source: str | None = Field(default=None, max_length=2048)
    count: int = Field(default=5, ge=1, le=50)
    # Organize.
    language: Literal["en", "zh"] | None = None
    instructions: str | None = Field(default=None, max_length=30000)
    options: Options = Field(default_factory=Options)

    @model_validator(mode="after")
    def inputs(self):
        flow = self.workflow
        typed = bool(self.statement and self.statement.strip())
        if flow in {"solve", "formalize"}:
            if self.agent is not None:
                raise ValueError(f"{flow} takes a team; choose its agents under team")
        elif self.team is not None:
            raise ValueError(f"{flow} uses a single assistant; choose it with agent")
        if self.language is not None and flow != "organize":
            raise ValueError("Language applies only to organize")
        if flow != "find" and (self.query or self.source):
            raise ValueError("Selection criteria and source apply only to find")
        if flow != "solve" and (self.from_discovery or self.discovery_problem_sha256):
            raise ValueError("A Find choice starts a Solve task")
        if self.discovery_problem_sha256 and not self.from_discovery:
            raise ValueError("A Find problem binding names the Find run it comes from")
        if flow not in {"formalize", "organize"} and (self.from_run or self.candidate_id):
            raise ValueError("A source run applies to formalize and organize")
        if flow != "formalize" and (self.proof or self.candidate_id):
            raise ValueError("A proof or candidate applies only to formalize")
        if flow == "find":
            if self.problem_id or typed:
                raise ValueError("Find accepts selection criteria, not a problem")
            if self.source:
                url = urlsplit(self.source)
                if url.scheme not in {"https", "http"} or not url.hostname or url.username or url.password:
                    raise ValueError("Source must be an HTTP(S) URL without credentials")
        elif flow == "organize":
            if not self.from_run or self.problem_id or typed:
                raise ValueError("Organize needs only a Solve or Formalize run to write up")
        elif flow == "solve":
            if self.from_discovery:
                if not self.problem_id or typed or not self.discovery_problem_sha256:
                    raise ValueError("Choose a problem from the Find shortlist as displayed")
            elif bool(self.problem_id) == typed:
                raise ValueError("Select a saved problem or enter a problem statement")
        else:
            if self.from_run:
                if self.problem_id or typed or self.proof:
                    raise ValueError("Formalize a saved Solve result or a problem you supply, not both")
            else:
                if self.candidate_id:
                    raise ValueError("A candidate belongs to a source run")
                if bool(self.problem_id) == typed:
                    raise ValueError("Select a Solve run, a saved problem, or enter a statement")
        return self


class ResumeRequest(Options):
    message: str | None = Field(default=None, max_length=30000)
