"""Shared CLI options, workspace loading, and run presentation."""

from __future__ import annotations

import functools
from enum import StrEnum
from typing import Annotated

import typer
from pydantic import ValidationError

from matharcs.config import duration_minutes, load_config
from matharcs.models import Level, Run, State, Workflow, validation_summary
from matharcs.providers.network import apply_network_environment
from matharcs.providers.pool import AgentPool, implicit_agent, kind_of
from matharcs.runtime.orchestrator import Orchestrator, problem_from_text
from matharcs.storage.core import Store


class ReportLanguage(StrEnum):
    en = "en"
    zh = "zh"


AgentOption = Annotated[
    str | None, typer.Option("--agent", help="Pool agent that runs this assistant "
                                             "(default: config.yaml's choice, else the first pool agent)")
]
AgentsOption = Annotated[
    str | None,
    typer.Option(
        "--agents",
        help="Team seats as comma-separated pool agent IDs, e.g. codex-a,codex-a,api. "
        "Repeat an ID to open several sessions of the same agent.",
    ),
]
SupervisorOption = Annotated[
    str | None,
    typer.Option(help="Pool agent that supervises on its own connection; default: seat 1 between its turns"),
]
ModelOption = Annotated[
    str | None, typer.Option(help="One-run model override for every selected agent")
]
EffortOption = Annotated[
    str | None, typer.Option(help="One-run reasoning-effort override for every selected agent")
]
TimeOption = Annotated[str | None, typer.Option(help="Total active time, e.g. 3h or 60s")]
DirectionOption = Annotated[
    str | None, typer.Option("--message", help="Direction for the team, e.g. a method to try first; "
                                               "the problem statement itself is never changed")
]
CallsOption = Annotated[
    int | None, typer.Option("--max-calls", "--max-iterations", min=1,
                             help="Model calls across all agents, including supervision")
]


def friendly(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ValidationError as error:
            # Say where and why, without echoing the rejected value back into terminal logs.
            typer.echo(f"Error: {validation_summary(error)}", err=True)
            raise typer.Exit(2) from error
        except (ValueError, OSError) as error:
            typer.echo(f"Error: {error}", err=True)
            raise typer.Exit(2) from error

    return wrapped


def resources(ctx):
    root = ctx.obj["root"]
    apply_network_environment(root)
    return Store(root), load_config(root, ctx.obj["config"])


KINDS = {"codex": "Codex · ChatGPT", "codex-api": "Codex · API key", "responses": "Responses API"}


def announce(store, config, workflow, *, agents=None, agent=None):
    """Say which agent a task takes when it names none."""
    pool = AgentPool.load(store.root, config)
    chosen = implicit_agent(config, workflow, pool, agents=agents, agent=agent)
    if chosen is None:
        return
    workflow = Workflow(workflow)
    count = (config.team(workflow).parallel_agents or 1) if workflow.team else 1
    first = "first Codex agent" if workflow == Workflow.FORMALIZE else "first"
    sessions = f" for {count} seats" if count > 1 else ""
    typer.echo(f"No agent named; using {chosen} ({KINDS[kind_of(pool.entries[chosen][0].backend)]})"
               f"{sessions}, the {first} in the pool.")


def seats(value: str | None) -> list[str] | None:
    if value is None:
        return None
    result = [item.strip() for item in value.split(",") if item.strip()]
    if not result:
        raise ValueError("--agents needs at least one pool agent ID")
    return result


def apply_budget(config, budget_time, max_calls):
    if budget_time:
        config.budget.max_wall_time_minutes = duration_minutes(budget_time)
    if max_calls is not None:
        config.budget.max_iterations = max_calls


def research_problem(store, problem, prompt):
    """A saved problem by ID, or a problem typed on the command line."""
    if (prompt is None) == (problem is None):
        raise ValueError("Supply exactly one of --prompt or --problem")
    if prompt is not None:
        return problem_from_text(prompt)
    return store.load_problem(problem)


def create_solve(engine, config, store, problem, prompt, **selection) -> Run:
    """A typed statement joins the problem list only once its task was accepted."""
    run = engine.create(config, research_problem(store, problem, prompt),
                        workflow=Workflow.SOLVE, **selection)
    if prompt is not None:
        store.save_problem(run.problem)
    return run


def show_run(store: Store, run: Run):
    typer.echo(f"Run: {run.id}\nWorkflow: {run.workflow}\nState: {run.state}\nModel calls: {run.iteration}")
    # An outcome is the controller's sentence for finished work; a pause or stop gives a reason.
    if run.outcome:
        typer.echo(f"Outcome: {run.outcome}")
    if run.stop_reason and run.stop_reason != run.outcome:
        typer.echo(f"Reason: {run.stop_reason}")
    if run.last_error and run.last_error != run.stop_reason:
        typer.echo(f"Error: {run.last_error}")
    typer.echo(f"Record: {store.run_dir(run.id) / 'report.md'}")
    for number, problem in enumerate(run.shortlist, 1):
        typer.echo(f"{number}. {problem.id} [{problem.status}] {problem.title}")
        typer.echo(f"   Difficulty: {problem.difficulty_estimate}; Lean: {problem.lean_feasibility}")
    if run.workflow == Workflow.FIND and run.shortlist:
        typer.echo(f"Choose one: matharcs solve --from-find {run.id} --problem <problem-id>")
    campaign = run.native.solve_team.campaign
    for candidate in run.candidates if run.workflow != Workflow.ORGANIZE else []:
        mark = " (accepted)" if candidate.id == campaign.accepted_candidate_id else ""
        check = f" · Lean check {(candidate.formal.receipt or {}).get('status')}" if candidate.formal else ""
        typer.echo(f"- {candidate.id}{mark}: {candidate.level} · {candidate.scope}{check}")
    if run.state == State.COMPLETED and run.workflow == Workflow.SOLVE and run.candidates:
        typer.echo(f"Next: matharcs formalize --from-run {run.id}   (Lean kernel check)")
    if run.state == State.COMPLETED and run.workflow in {Workflow.SOLVE, Workflow.FORMALIZE} and run.candidates:
        typer.echo(f"      matharcs organize --from-run {run.id}   (paper draft)")
    if run.workflow == Workflow.FORMALIZE and any(c.level == Level.KERNEL_CHECKED for c in run.candidates):
        typer.echo("Read the Lean statement in the record and confirm it says what the problem says.")


def start_task(store, run: Run):
    """Drive a created run in the foreground and print where its results are."""
    typer.echo(f"Starting {run.id} ({run.workflow}); artifacts: {store.run_dir(run.id)}")
    result = Orchestrator(store).drive(run.id)
    show_run(store, result)
    if result.organization_report is not None:
        from matharcs.organize.workflow import report_documents, report_filename

        root = store.run_dir(result.id) / "organized"
        for language, document in report_documents(result).items():
            typer.echo(f"Manuscript ({language}): {root / report_filename(result, language, 'md')}")
            if document.pdf_status == "ready":
                typer.echo(f"PDF ({language}): {root / report_filename(result, language, 'pdf')}")
            else:
                typer.echo(f"PDF ({language}): {document.pdf_error or 'pending'}")
    return checked(result)


def checked(run: Run) -> Run:
    """Exit non-zero when the run stopped on an error, so scripts need not parse the output."""
    if run.state in {State.FAILED, State.RATE_LIMITED} or (run.state == State.PAUSED and run.last_error):
        raise typer.Exit(1)
    return run
