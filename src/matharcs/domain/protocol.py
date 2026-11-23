"""Research milestones: the only structure imposed on an otherwise free native turn."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, model_validator

from matharcs.domain.common import Model
from matharcs.domain.problem import Problem
from matharcs.domain.proof import CandidateInput, FormalizationInput


class NativeCheckpoint(Model):
    """Optional milestone, never a schema imposed on individual research/tool actions."""

    run_id: str
    task_id: str
    kind: Literal[
        "progress", "selection", "candidate", "formalization", "organization", "stop"
    ] = "progress"
    summary: str = ""
    conclude: bool = False
    problem: Problem | None = None
    shortlist: list[Problem] = Field(default_factory=list)
    candidate: CandidateInput | None = None
    formalization: FormalizationInput | None = None
    report_markdowns: (
        dict[Literal["zh", "en"], Annotated[str, Field(min_length=1, max_length=400000)]] | None
    ) = None

    @model_validator(mode="after")
    def payload_matches_kind(self):
        if (self.kind == "candidate") != (self.candidate is not None):
            raise ValueError("Only a candidate milestone must contain candidate")
        if (self.kind == "formalization") != (self.formalization is not None):
            raise ValueError("Only a formalization milestone must contain formalization")
        if (self.kind == "organization") != (self.report_markdowns is not None):
            raise ValueError("Only an organization milestone must contain report_markdowns")
        if self.report_markdowns is not None:
            if set(self.report_markdowns) != {"zh", "en"}:
                raise ValueError("report_markdowns requires complete Chinese (zh) and English (en) texts")
            if any(not text.strip() for text in self.report_markdowns.values()):
                raise ValueError("The organized paper must not be blank")
        if self.kind == "selection" and (not self.problem or not self.shortlist):
            raise ValueError("Selection requires a selected problem and an ordered shortlist")
        if self.shortlist and self.kind != "selection":
            raise ValueError("Only selection milestones contain a shortlist")
        if self.kind == "selection":
            ids = [p.id for p in self.shortlist]
            if len(ids) != len(set(ids)) or self.problem.id not in ids:
                raise ValueError("Shortlist IDs must be unique and include the selected problem")
            selected = next(p for p in self.shortlist if p.id == self.problem.id)
            if selected != self.problem:
                raise ValueError("Selected problem must match its shortlist entry")
        return self
