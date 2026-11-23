"""Candidate proofs and Lean formalizations, as immutable submitted versions."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from matharcs.domain.common import Level, Model
from matharcs.domain.literature import Reference


class CandidateInput(Model):
    claim: str = Field(min_length=1, max_length=30000)
    proof: str = Field(min_length=1, max_length=100000)
    assumptions: list[str] = Field(default_factory=list)
    references: list[Reference] = Field(default_factory=list)
    scope: Literal["UNKNOWN", "COMPLETE", "PARTIAL", "COUNTEREXAMPLE"] = "UNKNOWN"
    remaining_obligations: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Unresolved mathematical proof or original-statement coverage obligations only, "
        "such as missing lemmas or unproved cases. Use [] when none remain, not a sentence saying "
        "none remain. Never hide an actual proof gap as a validation limitation.",
    )


class StatementAlignment(Model):
    """One facet of the informal-to-formal correspondence, stated so a reader can audit it."""

    facet: Literal[
        "DEFINITIONS", "ASSUMPTIONS", "QUANTIFIERS", "DOMAIN", "BOUNDARY_CASES", "CONCLUSION"
    ]
    original: str = Field(min_length=1, max_length=30000)
    formal: str = Field(min_length=1, max_length=30000)
    assessment: Literal["MATCHED", "DIFFERENT", "UNRESOLVED"] = "UNRESOLVED"
    reasoning: str = Field(min_length=1, max_length=10000)


class FormalizationInput(Model):
    """A formalizer's milestone: which Lean sources to check and what they are claimed to state."""

    statement: str = Field(
        min_length=1, max_length=30000,
        description="Lean source text of the main theorem statement(s), copied from the files.",
    )
    files: list[str] = Field(
        min_length=1, max_length=20,
        description="Lean source files relative to your workspace, ordered so that every file "
        "comes after the files it imports.",
    )
    module_root: str = Field(
        default="", max_length=300,
        description="Directory, relative to your workspace, that is the Lean module root. For "
        "formal/Main.lean importing Lemmas from the same directory use formal. Empty means the "
        "workspace itself. Every listed file must be inside this root.",
    )
    declarations: list[str] = Field(
        min_length=1, max_length=30,
        description="Fully qualified names of the main theorem(s) that state the target.",
    )
    alignment: list[StatementAlignment] = Field(default_factory=list, max_length=20)
    scope: Literal["COMPLETE", "PARTIAL"] = "PARTIAL"
    remaining_obligations: list[str] = Field(
        default_factory=list, max_length=50,
        description="Every remaining sorry, admitted lemma, extra axiom or part of the source "
        "claim that is not yet formalized. Use [] only when nothing remains.",
    )
    notes: str = Field(default="", max_length=20000)

    @model_validator(mode="after")
    def distinct_inputs(self):
        if len(set(self.files)) != len(self.files) or len(set(self.declarations)) != len(self.declarations):
            raise ValueError("List each Lean file and each theorem declaration once")
        return self


class FormalFile(Model):
    """Exact UTF-8 bytes of one submitted Lean source."""

    path: str = Field(min_length=1, max_length=2048)
    size: int = Field(ge=0, le=1_000_000)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    content: str = Field(max_length=1_000_000)


class FormalSubmission(Model):
    """A frozen formalization: the bytes that were checked are the bytes that are reviewed."""

    statement: str
    files: list[FormalFile] = Field(min_length=1, max_length=20)
    module_root: str = ""
    declarations: list[str] = Field(min_length=1, max_length=30)
    alignment: list[StatementAlignment] = Field(default_factory=list)
    notes: str = ""
    # Controller-run mechanical check of exactly these files; never supplied by an agent.
    receipt: dict | None = None


class Candidate(CandidateInput):
    id: str
    sha256: str
    source_iteration: int
    level: Level = Level.CLAIMED
    formal: FormalSubmission | None = None
