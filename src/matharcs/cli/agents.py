"""Manage the workspace agent pool from the terminal."""

from __future__ import annotations

import subprocess
from enum import StrEnum
from typing import Annotated

import typer

from matharcs.cli.common import friendly, resources
from matharcs.config import DEFAULT_AGENT, Agent, BackendConfig
from matharcs.providers.base import resolve_codex
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.pool import (
    AgentPool,
    AgentRoster,
    AgentRosterStore,
    DefaultAgent,
    resolve_backend,
)

app = typer.Typer(no_args_is_help=False, help="The agent pool: who can be seated in a task.")


class Kind(StrEnum):
    codex = "codex"
    codex_api = "codex-api"
    responses = "responses"


def _login_status(store, agent: Agent) -> str:
    backend = agent.backend
    if backend.mode == "chat" or backend.codex_auth == "api_key":
        import os

        return "key set" if os.environ.get(backend.api_key_env_name) else f"${backend.api_key_env_name} not set"
    try:
        transport = NativeWorkBackend(backend, store.root)
        environment = transport.identity.environment()
        executable = resolve_codex(backend.codex_command, env=environment)
        result = subprocess.run(
            [executable, *transport.identity.overrides(), "login", "status"],
            text=True, capture_output=True, timeout=15, env=environment,
        )
        return "signed in" if result.returncode == 0 and "chatgpt" in (
            result.stdout + result.stderr).lower() else "not signed in"
    except (ValueError, OSError, subprocess.SubprocessError):
        return "Codex CLI unavailable"


@app.callback(invoke_without_command=True)
@friendly
def main(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        list_agents(ctx)


@app.command("list")
@friendly
def list_agents(ctx: typer.Context):
    """Show every pool agent, where it is defined, and whether it is ready on this machine."""
    store, config = resources(ctx)
    pool = AgentPool.load(store.root, config)
    for item in pool.public():
        agent = pool.get(item["id"])
        typer.echo(
            f"{item['id']}\t{item['kind']}\t{item['model'] or 'provider default'}"
            f"\t{item['reasoning_effort'] or '-'}\t{item['source']}\t{_login_status(store, agent)}"
            + (f"\t{item['label']}" if item["label"] else "")
        )


@app.command()
@friendly
def add(
    ctx: typer.Context,
    agent_id: Annotated[str, typer.Argument(help="Lowercase ID, e.g. codex-b or api")],
    kind: Annotated[Kind, typer.Option(help="codex: ChatGPT login · codex-api: Codex billed to an API key · "
                                       "responses: OpenAI-compatible Responses API")] = Kind.codex,
    label: Annotated[str | None, typer.Option()] = None,
    model: Annotated[str | None, typer.Option()] = None,
    reasoning_effort: Annotated[str | None, typer.Option()] = None,
    api_key_env: Annotated[str | None, typer.Option(help="NAME of the environment variable holding the key")] = None,
    base_url: Annotated[str | None, typer.Option(help="Responses API endpoint (responses kind)")] = None,
    provider: Annotated[str | None, typer.Option(help="A model_providers entry from config.yaml")] = None,
    account: Annotated[
        str | None, typer.Option(help="Share a login instead of creating one: another Codex agent's "
                                      "namespace, or default for the workspace login")
    ] = None,
):
    """Add an agent to the workspace pool. Keys are never stored, only their variable names."""
    store, config = resources(ctx)
    if agent_id in AgentPool(config):
        raise ValueError(f"{agent_id!r} is already defined in config.yaml")
    data: dict = {"mode": "chat" if kind == Kind.responses else "codex"}
    if kind == Kind.codex_api:
        data["codex_auth"] = "api_key"
        if api_key_env:
            data["codex_api_key_env"] = api_key_env
    elif kind == Kind.responses:
        chat = {}
        if api_key_env:
            chat["api_key_env"] = api_key_env
        if base_url:
            chat["base_url"] = base_url
        if chat:
            data["chat"] = chat
    elif api_key_env:
        raise ValueError("A ChatGPT-login agent uses no API key; choose --kind codex-api")
    if provider:
        if kind != Kind.responses:
            raise ValueError("--provider selects a Responses API provider")
        data.pop("mode")
        data["provider"] = provider
    if account:
        if kind == Kind.responses:
            raise ValueError("A Responses API agent has no Codex account")
        data["codex_identity"] = account
    for key, value in (("model", model), ("reasoning_effort", reasoning_effort)):
        if value is not None:
            data[key] = value
    backend = resolve_backend(config, BackendConfig.model_validate(data))
    roster_store = AgentRosterStore(store.root)
    roster = roster_store.load()
    agents = [item for item in roster.agents if item.id != agent_id]
    agents.append(Agent(id=agent_id, label=label, backend=backend))
    roster_store.save(AgentRoster(agents=agents, default=roster.default))
    typer.echo(f"Added {agent_id} ({kind.value}).")
    if kind == Kind.codex and not account:
        typer.echo(f"Sign it in with: matharcs agents login {agent_id}   (or in the browser's Agent pool)")


@app.command()
@friendly
def remove(ctx: typer.Context, agent_id: str):
    """Remove a pool agent. Saved runs keep their own pinned copy of it."""
    store, config = resources(ctx)
    roster_store = AgentRosterStore(store.root)
    roster = roster_store.load()
    if agent_id == DEFAULT_AGENT:
        # config.yaml's agent: taken out of the pool, config.yaml itself unchanged.
        roster_store.save(AgentRoster(agents=roster.agents, default=DefaultAgent(removed=True)))
        typer.echo("Removed default from the pool. config.yaml is unchanged and its login directory was left untouched.")
        return
    if not any(item.id == agent_id for item in roster.agents):
        raise ValueError(f"{agent_id!r} is not a workspace pool agent (config.yaml entries are edited there)")
    roster_store.save(AgentRoster(agents=[item for item in roster.agents if item.id != agent_id], default=roster.default))
    typer.echo(f"Removed {agent_id}. Its saved login directory under .matharcs/ was left untouched.")


@app.command()
@friendly
def test(
    ctx: typer.Context,
    agent_ids: Annotated[list[str] | None, typer.Argument(help="Pool agent IDs; every agent when omitted")] = None,
    timeout: Annotated[float, typer.Option(min=5, help="Seconds allowed for each agent")] = 120.0,
):
    """Send one minimal real request through each agent's own route. Spends a few tokens."""
    from concurrent.futures import ThreadPoolExecutor

    from matharcs.providers.probe import probe

    store, config = resources(ctx)
    pool = AgentPool.load(store.root, config)
    chosen = list(dict.fromkeys(agent_ids or pool.ids()))
    backends = [pool.get(identifier).backend for identifier in chosen]  # Unknown IDs fail before any request.
    with ThreadPoolExecutor(max_workers=min(8, len(chosen))) as executor:
        results = list(executor.map(lambda backend: probe(backend, store.root, config, timeout=timeout), backends))
    for identifier, result in zip(chosen, results, strict=True):
        typer.echo(f"{identifier}\t{'ok' if result['ok'] else 'FAILED'}\t{result['seconds']}s"
                   f"\t{result['model'] or 'provider default'}" + ("" if result["ok"] else f"\t{result['error']}"))
    if not all(result["ok"] for result in results):
        raise typer.Exit(1)


@app.command()
@friendly
def login(
    ctx: typer.Context,
    agent_id: Annotated[str, typer.Argument()] = DEFAULT_AGENT,
    device_auth: Annotated[bool, typer.Option(help="Use the device-code flow (headless machines)")] = False,
):
    """Sign a Codex agent in with ChatGPT, inside this workspace's isolated login directory."""
    store, config = resources(ctx)
    agent = AgentPool.load(store.root, config).get(agent_id)
    if agent.backend.mode != "codex" or agent.backend.codex_auth != "chatgpt":
        raise ValueError("Only ChatGPT-login Codex agents sign in; API agents read a key from the environment")
    transport = NativeWorkBackend(agent.backend, store.root)
    environment = transport.identity.environment()
    executable = resolve_codex(agent.backend.codex_command, env=environment)
    command = [executable, *transport.identity.overrides(), "login"]
    if device_auth:
        command.append("--device-auth")
    typer.echo(f"Signing in agent {agent_id}; your normal Codex CLI / IDE login is not touched.")
    raise typer.Exit(subprocess.run(command, env=environment).returncode)
