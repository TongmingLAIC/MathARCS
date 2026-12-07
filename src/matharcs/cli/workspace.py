"""Workspace setup, problem imports and diagnostics."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from matharcs.cli.common import friendly, resources
from matharcs.formalize import lean
from matharcs.models import Problem, Reference, digest, uid
from matharcs.providers.chat import ChatBackend
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.pool import AgentPool, AgentRosterStore, legacy_default_view
from matharcs.providers.registry import isolate_credentials
from matharcs.storage.core import atomic_write, json_text
from matharcs.tooling.execution import python_exec
from matharcs.tooling.sources import WebTools

STARTER_CONFIG = """\
# MathARCS workspace configuration. Every key is optional; see config.example.yaml.
# Agents: `matharcs agents add <id>`, then `matharcs agents login <id>` (or the Agent pool page).
# A task that names no agent uses the first one in the pool.
backend:            # the settings a new agent starts from; not an agent itself
  mode: codex       # codex (official Codex agent) or chat (Responses API)
  codex_auth: chatgpt
budget:
  max_wall_time_minutes: 180
"""


def diagnostics(store, config):
    """Local readiness only: no model request is made and no key value is read back."""
    agents = {}
    pool = AgentPool.load(store.root, config)
    for identifier in pool.ids():
        try:
            backend = pool.get(identifier).backend
            if backend.mode == "chat":
                agents[identifier] = ChatBackend(backend).check()
            else:
                agents[identifier] = isolate_credentials(
                    NativeWorkBackend(backend, store.root), config, store.root
                ).check()
                agents[identifier].pop("executable", None)
        except Exception as error:
            agents[identifier] = {"available": False, "reason": str(error)}
    notes = [pool.empty_message()] if not agents else []
    legacy = legacy_default_view(AgentRosterStore(store.root).legacy_default())
    if legacy:
        notes.append(legacy["message"])
    with tempfile.TemporaryDirectory(dir=store.internal) as temp:
        isolation = python_exec("print('isolation ready')", Path(temp), config.tools)
    return {
        "workspace": str(store.root),
        "database": str(store.db_path),
        "agents": agents,
        "agents_scope": "Checked on this machine only. `matharcs agents test` asks each provider for one reply.",
        **({"notes": notes} if notes else {}),
        "lean_check": lean.preflight(config.formalize.lean, store.root),
        "source_fetch_isolation": isolation["status"],
        "bubblewrap": bool(shutil.which("bwrap")),
    }


@friendly
def serve(
    ctx: typer.Context,
    port: Annotated[
        int, typer.Option(min=1, max=65535, help="Preferred port to start; exact port with --stop or --status")
    ] = 8765,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the local browser interface")
    ] = False,
    loopback_only: Annotated[
        bool, typer.Option(help="Keep the default loopback-only binding")
    ] = False,
    wsl_direct: Annotated[
        bool, typer.Option(help="Explicitly allow direct WSL IP access from its Windows host")
    ] = False,
    stop: Annotated[
        bool, typer.Option("--stop", help="Close this workspace's UI servers; keep research workers running")
    ] = False,
    status: Annotated[
        bool, typer.Option("--status", help="Show this workspace's running UI servers and addresses")
    ] = False,
):
    """Open the browser workspace, inspect it with --status, or close it with --stop."""
    from matharcs.web.server import serve as serve_web
    from matharcs.web.startup import resolve_workspace

    source = ctx.find_root().get_parameter_source("root")
    root = resolve_workspace(
        ctx.obj["root"], explicit=source is not None and source.name != "DEFAULT"
    )
    if stop and status:
        raise ValueError("--stop and --status cannot be combined")
    if stop or status:
        action = "--stop" if stop else "--status"
        if open_browser or loopback_only or wsl_direct:
            raise ValueError(f"{action} cannot be combined with --open, --loopback-only or --wsl-direct")
        from matharcs.web.lifecycle import status_servers, stop_servers

        port_source = ctx.get_parameter_source("port")
        selected_port = port if port_source is not None and port_source.name != "DEFAULT" else None
        operation = stop_servers if stop else status_servers
        operation(root, ctx.obj["config"], selected_port)
        return
    serve_web(root, ctx.obj["config"], port, open_browser, loopback_only, wsl_direct)


@friendly
def init(ctx: typer.Context):
    """Create a starter config.yaml if none exists, then report local readiness."""
    store, config = resources(ctx)
    path = store.root / "config.yaml"
    if not path.exists():
        atomic_write(path, STARTER_CONFIG)
        typer.echo(f"Wrote {path}")
    typer.echo(json_text(diagnostics(store, config)))


@friendly
def doctor(ctx: typer.Context):
    """Check each pool agent's local readiness and the Lean check environment."""
    store, config = resources(ctx)
    typer.echo(json_text(diagnostics(store, config)))


@friendly
def add(
    ctx: typer.Context,
    file: Annotated[Path | None, typer.Option(help="Problem JSON or Markdown file")] = None,
    url: Annotated[str | None, typer.Option(help="Public problem page")] = None,
    statement: Annotated[str | None, typer.Option()] = None,
    title: Annotated[str | None, typer.Option()] = None,
    problem_id: Annotated[str | None, typer.Option("--id")] = None,
    formal_target: Annotated[
        str | None, typer.Option(help="Lean proposition you pin as the exact formalization target")
    ] = None,
):
    """Import a user problem, source URL, or a local problem file."""
    store, config = resources(ctx)
    if sum(value is not None for value in (file, url, statement)) != 1:
        raise ValueError("Supply exactly one of --file, --url or --statement")
    if file:
        if file.stat().st_size > 500000:
            raise ValueError("Problem file exceeds 500 KB")
        text = file.read_text()
        if file.suffix == ".json":
            problem = Problem.model_validate_json(text)
        else:
            problem = Problem(
                id=problem_id or f"manual-{digest(text)[:12]}",
                title=title or text.splitlines()[0].lstrip("# ") or file.stem,
                statement=text,
            )
    elif url:
        result = WebTools(store.internal / "imports", config.tools).fetch(url)
        problem = (
            Problem.model_validate(result["problem"])
            if result.get("problem")
            else Problem(
                id=problem_id or f"source-{digest(url)[:12]}",
                title=title or result["title"],
                statement=result["text"],
                source_url=result["url"],
            )
        )
        problem.references = [
            Reference(
                url=result["url"],
                title=result["title"],
                retrieved_at=result["retrieved_at"],
                artifact=str(store.internal / "imports" / result["artifact"]),
                sha256=result["sha256"],
                source="web_fetch",
            )
        ]
    else:
        problem = Problem(
            id=problem_id or uid("manual"),
            title=title or "User-supplied problem",
            statement=statement,
        )
    if problem_id:
        problem.id = problem_id
    if formal_target:
        problem.formal_target = formal_target
    problem = store.save_problem(problem)
    typer.echo(
        f"Problem: {problem.id}\nFile: {store.root / 'problems' / problem.id / 'problem.json'}"
    )


@friendly
def problems(ctx: typer.Context):
    """List imported mathematical problems."""
    store, _ = resources(ctx)
    for problem in store.list_problems():
        typer.echo(f"{problem.id}\t{problem.status}\t{problem.title}")
