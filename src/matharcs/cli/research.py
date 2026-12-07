"""The four workflows, and the Solve → Formalize chain."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from matharcs.cli.common import (
    AgentOption,
    AgentsOption,
    CallsOption,
    DirectionOption,
    EffortOption,
    ModelOption,
    ReportLanguage,
    SupervisorOption,
    TimeOption,
    announce,
    apply_budget,
    create_solve,
    friendly,
    resources,
    seats,
    start_task,
)
from matharcs.models import State, Workflow
from matharcs.runtime.orchestrator import Orchestrator


@friendly
def solve(
    ctx: typer.Context,
    prompt: Annotated[str | None, typer.Option(help="The mathematical problem, in your own words")] = None,
    problem: Annotated[str | None, typer.Option(help="Saved problem ID")] = None,
    from_find: Annotated[
        str | None, typer.Option(help="Find run whose dossier accompanies the chosen --problem")
    ] = None,
    agents: AgentsOption = None,
    supervisor: SupervisorOption = None,
    model: ModelOption = None,
    reasoning_effort: EffortOption = None,
    budget_time: TimeOption = None,
    max_calls: CallsOption = None,
    max_groups: Annotated[int | None, typer.Option(min=1, max=32, help="Cap on active research groups")] = None,
    full_budget: Annotated[
        bool, typer.Option("--full-budget", help="Keep researching until the time limit, even after an accepted proof")
    ] = False,
    message: DirectionOption = None,
):
    """Reasoning and collaborative solving: a supervised team works on one problem."""
    store, config = resources(ctx)
    apply_budget(config, budget_time, max_calls)
    if max_groups is not None:
        config.solve.max_groups = max_groups
    if full_budget:
        config.budget.solve_until_budget_exhausted = True
    selection = dict(agents=seats(agents), supervisor=supervisor, model=model,
                     reasoning_effort=reasoning_effort, direction=message)
    announce(store, config, Workflow.SOLVE, agents=selection["agents"])
    engine = Orchestrator(store)
    if from_find:
        if prompt is not None or problem is None:
            raise ValueError("Use --from-find with an explicit --problem from its shortlist")
        run = engine.solve_discovered(config, from_find, problem, **selection)
    else:
        run = create_solve(engine, config, store, problem, prompt, **selection)
    start_task(store, run)


@friendly
def formalize(
    ctx: typer.Context,
    from_run: Annotated[
        str | None, typer.Option(help="Solve run whose accepted (or latest) proof to formalize")
    ] = None,
    candidate: Annotated[str | None, typer.Option(help="A specific candidate ID of that run")] = None,
    problem: Annotated[str | None, typer.Option(help="Saved problem ID, instead of --from-run")] = None,
    proof: Annotated[
        Path | None, typer.Option(exists=True, dir_okay=False, help="Informal proof file for --problem")
    ] = None,
    agents: AgentsOption = None,
    supervisor: SupervisorOption = None,
    model: ModelOption = None,
    reasoning_effort: EffortOption = None,
    budget_time: TimeOption = None,
    max_calls: CallsOption = None,
    max_groups: Annotated[int | None, typer.Option(min=1, max=32, help="Cap on active groups")] = None,
    message: DirectionOption = None,
):
    """Autoformalization: write Lean 4 sources for a result; the controller kernel-checks them."""
    store, config = resources(ctx)
    apply_budget(config, budget_time, max_calls)
    if max_groups is not None:
        config.formalize.max_groups = max_groups
    if proof is not None and proof.stat().st_size > 100_000:
        raise ValueError("The proof file exceeds 100 KB")
    announce(store, config, Workflow.FORMALIZE, agents=seats(agents))
    run = Orchestrator(store).formalize(
        config, from_run=from_run, candidate_id=candidate,
        problem=store.load_problem(problem) if problem else None,
        proof=proof.read_text() if proof else None,
        agents=seats(agents), supervisor=supervisor, model=model, reasoning_effort=reasoning_effort,
        direction=message,
    )
    start_task(store, run)


@friendly
def find(
    ctx: typer.Context,
    query: Annotated[
        str | None,
        typer.Option("--query", "--prompt", help="Selection criteria or mathematical field"),
    ] = None,
    source: Annotated[
        str | None, typer.Option(help="Preferred public problem list or source")
    ] = None,
    count: Annotated[int, typer.Option(min=1, max=50, help="Target shortlist size")] = 5,
    agent: AgentOption = None,
    model: ModelOption = None,
    reasoning_effort: EffortOption = None,
    budget_time: TimeOption = None,
    max_calls: CallsOption = None,
):
    """Assistant: find and rank publicly stated problems with status evidence."""
    store, config = resources(ctx)
    apply_budget(config, budget_time, max_calls)
    announce(store, config, Workflow.FIND, agent=agent)
    run = Orchestrator(store).create(
        config, workflow=Workflow.FIND, source=source, discovery_request=query,
        discovery_count=count, agent=agent, model=model, reasoning_effort=reasoning_effort,
    )
    start_task(store, run)


@friendly
def organize(
    ctx: typer.Context,
    from_run: Annotated[str, typer.Option(help="Solve or Formalize run to write up")],
    language: Annotated[
        ReportLanguage,
        typer.Option(help="Primary language; Chinese and English are always both produced"),
    ] = ReportLanguage.zh,
    instructions: Annotated[
        str | None, typer.Option(help="Audience, emphasis or editorial requirements")
    ] = None,
    agent: AgentOption = None,
    model: ModelOption = None,
    reasoning_effort: EffortOption = None,
    budget_time: TimeOption = None,
    max_calls: CallsOption = None,
):
    """Assistant: write a paper-style manuscript (zh + en, Markdown/PDF) from saved research."""
    store, config = resources(ctx)
    apply_budget(config, budget_time, max_calls)
    announce(store, config, Workflow.ORGANIZE, agent=agent)
    run = Orchestrator(store).organize(
        config, from_run, language=language.value, instructions=instructions,
        agent=agent, model=model, reasoning_effort=reasoning_effort,
    )
    start_task(store, run)


@friendly
def run(
    ctx: typer.Context,
    prompt: Annotated[str | None, typer.Option(help="The mathematical problem, in your own words")] = None,
    problem: Annotated[str | None, typer.Option(help="Saved problem ID")] = None,
    agents: AgentsOption = None,
    supervisor: SupervisorOption = None,
    formalize_agents: Annotated[
        str | None, typer.Option(help="Team seats for the Formalize stage; default: formalize.agents, "
                                      "else the first Codex agent in the pool")
    ] = None,
    model: ModelOption = None,
    reasoning_effort: EffortOption = None,
    budget_time: Annotated[str | None, typer.Option(help="Active time for EACH stage, e.g. 3h")] = None,
    max_calls: CallsOption = None,
    message: Annotated[str | None, typer.Option(help="Direction for the Solve stage")] = None,
):
    """Solve, then formalize the accepted proof. Stops after Solve if no complete proof was accepted."""
    store, config = resources(ctx)
    apply_budget(config, budget_time, max_calls)
    engine = Orchestrator(store)
    formal = dict(agents=seats(formalize_agents), model=model, reasoning_effort=reasoning_effort)
    announce(store, config, Workflow.SOLVE, agents=seats(agents))
    announce(store, config, Workflow.FORMALIZE, agents=formal["agents"])
    # Refuse a Formalize team that cannot run before Solve spends its budget, saying which stage.
    try:
        engine.pin(config, Workflow.FORMALIZE, **formal)
    except ValidationError:
        raise
    except ValueError as error:
        raise ValueError("Formalize stage (its agents: --formalize-agents, else formalize in "
                         f"config.yaml): {error}") from error
    solved = start_task(store, create_solve(
        engine, config, store, problem, prompt,
        agents=seats(agents), supervisor=supervisor, model=model, reasoning_effort=reasoning_effort,
        direction=message,
    ))
    if solved.state != State.COMPLETED or not solved.native.solve_team.campaign.accepted_candidate_id:
        typer.echo("Solve did not end with an accepted complete proof; nothing was formalized.")
        return
    start_task(store, engine.formalize(config, from_run=solved.id, **formal))
