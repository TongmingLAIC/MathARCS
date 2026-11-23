"""Immutable handoffs between workflows: every stage starts from frozen, hashed inputs."""

from __future__ import annotations

from pydantic import Field

from matharcs.domain.common import Model


class DiscoveryFile(Model):
    path: str
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class DiscoveryContext(Model):
    """Frozen Find material selected by the user for a new Solve task."""

    source_run_id: str = Field(pattern=r"^run-[a-f0-9]{12}$")
    problem_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    captured_at: str
    files: list[DiscoveryFile] = Field(default_factory=list)
    omitted: list[str] = Field(default_factory=list)


class FormalizationSource(Model):
    """The exact informal proof a Formalize task starts from.

    ``source_run_id`` is absent when the user supplied the proof text directly.
    The hash identifies bytes; it never certifies that the informal proof is right.
    """

    source_run_id: str | None = Field(default=None, pattern=r"^run-[a-f0-9]{12}$")
    candidate_id: str | None = Field(default=None, pattern=r"^candidate-[a-f0-9]{12}$")
    candidate_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    captured_at: str
    claim: str = Field(min_length=1, max_length=30000)
    proof: str = Field(min_length=1, max_length=100000)
    assumptions: list[str] = Field(default_factory=list)
    remaining_obligations: list[str] = Field(default_factory=list)
    # What the source Solve itself established about this version (never upgraded here).
    source_level: str = "CLAIMED"
    # The source Solve's closing synthesis, as context only.
    summary: str = Field(default="", max_length=30000)
