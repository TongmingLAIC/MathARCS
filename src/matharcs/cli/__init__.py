"""Public CLI entry point; command implementations live in focused modules."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from matharcs.cli.agents import app as agents_app
from matharcs.cli.exports import export, report
from matharcs.cli.research import find, formalize, organize, run, solve
from matharcs.cli.tasks import resume, status, stop
from matharcs.cli.workspace import add, doctor, init, problems, serve

__all__ = [
    "app", "serve", "init", "doctor", "add", "problems", "solve", "formalize", "find",
    "organize", "run", "status", "resume", "report", "export", "stop",
]

app = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="MathARCS · Autoformalization, Reasoning, and Collaborative Solving.",
)


@app.callback()
def main(
    ctx: typer.Context,
    root: Annotated[Path, typer.Option(help="Project/workspace root")] = Path("."),
    config: Annotated[Path | None, typer.Option(help="Alternate YAML configuration")] = None,
):
    ctx.obj = {"root": root.resolve(), "config": config}


CORE, ASSIST, MANAGE = "Core workflows", "Assistants", "Workspace"
for command, panel in (
    (solve, CORE), (formalize, CORE), (run, CORE),
    (find, ASSIST), (organize, ASSIST),
    (serve, MANAGE), (init, MANAGE), (doctor, MANAGE), (add, MANAGE), (problems, MANAGE),
    (status, MANAGE), (resume, MANAGE), (stop, MANAGE), (report, MANAGE), (export, MANAGE),
):
    app.command(rich_help_panel=panel)(command)
app.add_typer(agents_app, name="agents", rich_help_panel=MANAGE)
