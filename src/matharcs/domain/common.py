"""Shared model policy, identifiers, and workflow/evidence enums."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def uid(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def validation_summary(error, root: str = "input") -> str:
    """Where and why validation failed, without echoing the rejected value.

    Pydantic's own text quotes its input, which can be a private endpoint or a credential.
    """
    return "; ".join(
        f"{'.'.join(map(str, item['loc'])) or root}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    )


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class Workflow(StrEnum):
    """Two core team workflows and two single-agent assistants."""

    SOLVE = "solve"
    FORMALIZE = "formalize"
    FIND = "find"
    ORGANIZE = "organize"

    @property
    def team(self) -> bool:
        return self in TEAM_WORKFLOWS


TEAM_WORKFLOWS = frozenset({Workflow.SOLVE, Workflow.FORMALIZE})


class Phase(StrEnum):
    FIND = "FIND"
    SOLVE = "SOLVE"
    FORMALIZE = "FORMALIZE"
    ORGANIZE = "ORGANIZE"
    REPORT = "REPORT"


class State(StrEnum):
    CREATED = "CREATED"
    DISCOVERING = "DISCOVERING"
    SOLVING = "SOLVING"
    FORMALIZING = "FORMALIZING"
    ORGANIZING = "ORGANIZING"
    REPORTING = "REPORTING"
    COMPLETED = "COMPLETED"
    PAUSED = "PAUSED"
    RATE_LIMITED = "RATE_LIMITED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class OpenStatus(StrEnum):
    OPEN = "OPEN"
    SOLVED = "SOLVED"
    PARTIALLY_SOLVED = "PARTIALLY_SOLVED"
    DISPUTED = "DISPUTED"
    UNKNOWN = "UNKNOWN"


class Level(StrEnum):
    """What the platform itself has established about one exact candidate version.

    CLAIMED: an agent's own claim. TEAM_ACCEPTED: the supervisor reviewed these exact
    bytes and their board prerequisites (an LLM opinion). KERNEL_CHECKED: the Lean
    kernel replayed the submitted sources with only standard axioms (a machine fact
    about the formal statement, never about its faithfulness to the informal one).
    """

    CLAIMED = "CLAIMED"
    TEAM_ACCEPTED = "TEAM_ACCEPTED"
    KERNEL_CHECKED = "KERNEL_CHECKED"
    REJECTED = "REJECTED"
