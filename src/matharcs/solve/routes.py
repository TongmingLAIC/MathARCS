"""Pinned agent routes of a team, independent of the supervisor's changing groups."""

from __future__ import annotations

from matharcs.config import BackendConfig, Config, TeamConfig
from matharcs.models import Workflow, digest
from matharcs.storage.core import json_text


def team_of(run, config: Config) -> TeamConfig:
    return config.team(run.workflow)


def slot_config(config: Config, team: TeamConfig, slot_id: str | None) -> Config:
    if slot_id is None:
        if team.agent_slots:
            raise ValueError("Configured team attempts must identify their pinned seat")
        return config
    slot = next((slot for slot in team.agent_slots if slot.id == slot_id), None)
    if slot is None:
        raise ValueError("The saved team seat is unavailable; refusing account fallback")
    return config.model_copy(deep=True, update={"backend": slot.backend.model_copy(deep=True)})


def route_metadata(config: Config, team: TeamConfig, slot_id: str | None) -> dict:
    backend = slot_config(config, team, slot_id).backend
    return {
        "slot_id": slot_id,
        "mode": backend.mode,
        "model": backend.model,
        "provider": backend.provider or backend.mode,
        "codex_auth": backend.codex_auth if backend.mode == "codex" else None,
        "route_sha256": route_fingerprint(backend),
    }


def agent_name(team: TeamConfig, attempt: dict) -> str:
    """The pool agent behind an attempt, and its seat when the two names differ."""
    if attempt.get("route_kind") == "supervisor":
        return f"{team.supervisor or 'supervisor'} (supervisor)"
    slot = next((slot for slot in team.agent_slots if slot.id == attempt.get("slot_id")), None)
    if slot is None:
        return attempt["worker_id"]
    agent = slot.agent or slot.id
    return agent if agent == slot.id else f"{agent} (seat {slot.id})"


def route_fingerprint(backend: BackendConfig) -> str:
    return digest(json_text(backend.model_dump(mode="json")))


def attempt_config(config: Config, attempt: dict, team: TeamConfig) -> Config:
    """Recover only through the route that originally created this conversation."""
    if attempt.get("route_kind") == "supervisor":
        if attempt.get("role") != "supervision" or team.supervisor_backend is None:
            raise ValueError("The saved dedicated supervisor route is unavailable")
        if attempt.get("slot_id") is not None or not attempt.get("route_sha256"):
            raise ValueError("The saved dedicated supervisor route is incomplete")
        selected = config.model_copy(deep=True, update={
            "backend": team.supervisor_backend.model_copy(deep=True),
        })
    else:
        if attempt.get("role") == "supervision" and team.supervisor_backend is not None:
            raise ValueError("A saved shared supervisor cannot switch to a dedicated account")
        selected = slot_config(config, team, attempt.get("slot_id"))
    expected = attempt.get("route_sha256")
    if expected and expected != route_fingerprint(selected.backend):
        raise ValueError("The saved route changed; refusing to resume with another account")
    return selected


def validate_resume_routes(previous: Config, requested: Config, workflow):
    """A continuation may change budgets and limits, never move a session across identities."""
    workflow = Workflow(workflow)
    if previous.backend != requested.backend:
        raise ValueError("A saved task keeps its agent, account and model; start a new task to change them")
    if not workflow.team:
        return
    old, new = previous.team(workflow), requested.team(workflow)
    if old.supervisor_backend != new.supervisor_backend:
        raise ValueError("A saved task keeps its supervisor account and model; start a new task to change them")
    old_routes = [(slot.id, slot.backend.model_dump(mode="json")) for slot in old.agent_slots]
    new_routes = [(slot.id, slot.backend.model_dump(mode="json")) for slot in new.agent_slots]
    if (old_routes or new_routes) and (
        old_routes != new_routes or new.parallel_agents != old.parallel_agents
    ):
        raise ValueError("A saved task keeps its team seats and accounts; start a new task to change them")
