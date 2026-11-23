"""Local record generation and manuscript exports; no model calls."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from matharcs.cli.common import ReportLanguage, friendly, resources
from matharcs.models import Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import json_text
from matharcs.telemetry.reporting import report as generate_report


@friendly
def report(
    ctx: typer.Context,
    run_id: str,
    show: Annotated[bool, typer.Option(help="Print Markdown to the terminal")] = False,
):
    """Regenerate the experiment record of a run."""
    store, _ = resources(ctx)
    path = generate_report(store, store.load(run_id))
    typer.echo(path.read_text() if show else str(path))


@friendly
def export(
    ctx: typer.Context,
    run_id: str,
    format: Annotated[str, typer.Option(help="markdown, json, pdf, bundle or public_bundle")] = "markdown",
    output: Annotated[Path | None, typer.Option(help="New destination file; never overwritten")] = None,
    language: Annotated[
        ReportLanguage | None, typer.Option(help="Manuscript language for markdown/pdf: zh or en")
    ] = None,
):
    """Export a run record, its JSON checkpoint, or an organized manuscript and its materials."""
    store, _ = resources(ctx)
    task = store.load(run_id)
    if format not in {"markdown", "json", "pdf", "bundle", "public_bundle"}:
        raise ValueError("--format must be markdown, json, pdf, bundle or public_bundle")
    organized = task.workflow == Workflow.ORGANIZE
    if format in {"pdf", "bundle", "public_bundle"} and not organized:
        raise ValueError(f"--format {format} applies to Organize runs")
    if language is not None and (not organized or format not in {"markdown", "pdf"}):
        raise ValueError("--language applies to an Organize run's markdown or pdf")
    selected = language.value if language is not None else None
    if organized and format != "json":
        from matharcs.organize.downloads import read_report

        if format == "pdf":
            Orchestrator(store).export_organized(run_id)
        content = read_report(store, run_id, format, language=selected)
        if output is None:
            if format != "markdown":
                raise ValueError(f"--format {format} requires --output <new-file>")
            typer.echo(content.decode("utf-8"))
            return
        with output.open("xb") as stream:
            stream.write(content)
        typer.echo(str(output.resolve()))
        return
    content = generate_report(store, task).read_text() if format == "markdown" else json_text(task)
    if output:
        with output.open("x") as stream:
            stream.write(content)
        typer.echo(str(output.resolve()))
    else:
        typer.echo(content)
