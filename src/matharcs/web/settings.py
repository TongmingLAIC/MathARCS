"""Public workspace and run settings, excluding credentials and connection details."""

from __future__ import annotations

from pathlib import Path

from matharcs.config import DEFAULT_AGENT, BackendConfig, Config
from matharcs.models import Workflow, digest
from matharcs.providers.pool import team_summary

# Bumped with the browser API, so a server left running by an earlier version is never
# mistaken for this one: `serve` starts beside it, and --status/--stop ignore it.
INSTANCE_PROTOCOL = 2


def workspace_defaults(config: Config) -> dict:
    """What a new task uses unless the form says otherwise."""

    def team(settings):
        return {"agents": settings.agents or [DEFAULT_AGENT] * (settings.parallel_agents or 1),
                "supervisor": settings.supervisor, "max_groups": settings.max_groups,
                "adaptive_coordination": settings.adaptive_coordination,
                "board_review_interval_seconds": settings.board_review_interval_seconds}

    return {
        "model_defaults": BackendConfig().model_dump(include={"model", "reasoning_effort"}),
        "budget_minutes": config.budget.max_wall_time_minutes,
        "max_iterations": config.budget.max_iterations,
        "full_budget": config.budget.solve_until_budget_exhausted,
        "allow_api_billing": config.budget.allow_api_billing,
        "solve": team(config.solve),
        "formalize": team(config.formalize),
        "find": {"agent": config.find.agent or DEFAULT_AGENT},
        "organize": {"agent": config.organize.agent or DEFAULT_AGENT},
        "resource_limits": config.resources.model_dump(),
    }


def run_settings(config: Config, workflow) -> dict:
    """The pinned agents and limits of one saved run."""
    workflow = Workflow(workflow)
    result = {
        "team": team_summary(config, workflow),
        "budget_minutes": config.budget.max_wall_time_minutes,
        "max_iterations": config.budget.max_iterations,
        "full_budget": config.budget.solve_until_budget_exhausted if workflow == Workflow.SOLVE else None,
    }
    if workflow.team:
        team = config.team(workflow)
        result.update(max_groups=team.max_groups, effective_max_groups=team.group_limit,
                      adaptive_coordination=team.adaptive_coordination)
    if workflow == Workflow.FORMALIZE:
        result["lean"] = config.formalize.lean.model_dump(exclude={"library_paths"})
    return result


def workspace_key(root, config_path=None):
    root = Path(root).resolve()
    config_path = (config_path or root / "config.yaml").resolve()
    return digest(str(root) + "\n" + str(config_path))
