"""Inspect, resume, and stop existing runs."""

from __future__ import annotations

from typing import Annotated

import typer

from matharcs.cli.common import (
    CallsOption,
    TimeOption,
    apply_budget,
    checked,
    friendly,
    resources,
    show_run,
)
from matharcs.config import Config
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.lifecycle import AT_LIMIT, finished
from matharcs.storage.core import json_text


@friendly
def status(
    ctx: typer.Context,
    run_id: Annotated[str | None, typer.Argument()] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
):
    """Inspect a run or list all local runs."""
    store, _ = resources(ctx)
    if run_id:
        task = store.load(run_id)
        if as_json:
            typer.echo(json_text(task))
        else:
            show_run(store, task)
            typer.echo(
                f"Input tokens: {task.usage.input_tokens if task.usage.input_tokens is not None else 'unknown'}\n"
                f"Output tokens: {task.usage.output_tokens if task.usage.output_tokens is not None else 'unknown'}"
            )
        return
    runs = store.list_runs()
    for task in runs:
        title = task.problem.title if task.problem else (task.discovery_request or "")
        typer.echo(f"{task.id}\t{task.workflow}\t{task.state}\t{task.iteration}\t{title[:60]}")
    legacy = store.legacy_run_count()
    if not runs:
        typer.echo('No runs yet. Start one with: matharcs solve --prompt "<problem>"')
    if legacy:
        typer.echo(f"({legacy} run(s) saved by an earlier MathARCS version are not listed; "
                   "their files remain under runs/.)")


@friendly
def resume(
    ctx: typer.Context,
    run_id: str,
    budget_time: TimeOption = None,
    max_calls: CallsOption = None,
    max_groups: Annotated[int | None, typer.Option(min=1, max=32, help="New cap on active groups")] = None,
    message: Annotated[
        str | None, typer.Option(help="Additional direction for the agents")
    ] = None,
):
    """Resume a checkpoint. Budgets are new totals, not added allowances; agents never change."""
    store, _ = resources(ctx)
    task = store.load(run_id)
    config = Config.model_validate(task.config)
    apply_budget(config, budget_time, max_calls)
    if max_groups is not None:
        if not task.workflow.team:
            raise ValueError("Group limits apply only to Solve and Formalize")
        config.team(task.workflow).max_groups = max_groups
    reason = finished(task, config, message)
    if reason:
        flags = "--budget-time, --max-calls or --message" if reason == AT_LIMIT else "--message"
        raise ValueError(f"{reason} ({flags})")
    result = Orchestrator(store).resume(run_id, config, message=message)
    show_run(store, result)
    checked(result)


@friendly
def stop(ctx: typer.Context, run_id: str):
    """Request a graceful stop, preserving the checkpoint and record."""
    store, _ = resources(ctx)
    show_run(store, Orchestrator(store).stop(run_id))
