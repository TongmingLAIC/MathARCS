"""Manage the workspace agent pool from the terminal."""

from __future__ import annotations

import os
import subprocess
import time
from enum import StrEnum
from typing import Annotated

import typer

from matharcs.cli.common import friendly, resources
from matharcs.config import ORIGINAL_LOGIN, ORIGINAL_LOGIN_RESERVED, Agent
from matharcs.providers.base import resolve_codex
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.pool import (
    NO_BUILTIN_AGENT,
    AgentPool,
    AgentRoster,
    AgentRosterStore,
    agent_backend,
    busy_login,
    legacy_default_view,
)

app = typer.Typer(no_args_is_help=False, help="The agent pool: who can be seated in a task.")


class Kind(StrEnum):
    codex = "codex"
    codex_api = "codex-api"
    responses = "responses"


def _login_status(store, agent: Agent) -> str:
    backend = agent.backend
    if backend.mode == "chat" or backend.codex_auth == "api_key":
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
    if not pool.ids():
        typer.echo(pool.empty_message())
    for item in pool.public():
        try:
            status = _login_status(store, pool.get(item["id"]))
        except ValueError as error:
            status = f"unusable: {error}"
        typer.echo(
            f"{item['id']}\t{item['kind']}\t{item['model'] or 'provider default'}"
            f"\t{item['reasoning_effort'] or '-'}\t{item['source']}\t{status}"
            + (f"\t{item['label']}" if item["label"] else "")
        )
    legacy = legacy_default_view(AgentRosterStore(store.root).legacy_default())
    if legacy:
        typer.echo(legacy["message"])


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
                                      "namespace, or default for the workspace's original login "
                                      "(.matharcs/codex-home)")
    ] = None,
):
    """Add an agent to the workspace pool, starting from config.yaml's backend settings, or change
    one in place. Keys are never stored, only their variable names."""
    store, config = resources(ctx)
    if agent_id == ORIGINAL_LOGIN:
        raise ValueError(ORIGINAL_LOGIN_RESERVED)
    if agent_id in AgentPool(config):
        raise ValueError(f"{agent_id!r} is already defined in config.yaml")
    given: dict = {"mode": "chat"} if kind == Kind.responses else {
        "mode": "codex", "codex_auth": "api_key" if kind == Kind.codex_api else "chatgpt"}
    if kind == Kind.codex_api:
        if api_key_env:
            given["codex_api_key_env"] = api_key_env
    elif kind == Kind.responses:
        chat = {}
        if api_key_env:
            chat["api_key_env"] = api_key_env
        if base_url:
            chat["base_url"] = base_url
        if chat:
            given["chat"] = chat
    elif api_key_env:
        raise ValueError("A ChatGPT-login agent uses no API key; choose --kind codex-api")
    if provider:
        if kind != Kind.responses:
            raise ValueError("--provider selects a Responses API provider")
        given.pop("mode")
        given["provider"] = provider
    if account:
        if kind == Kind.responses:
            raise ValueError("A Responses API agent has no Codex account")
        given["codex_identity"] = account
    for key, value in (("model", model), ("reasoning_effort", reasoning_effort)):
        if value is not None:
            given[key] = value
    roster_store = AgentRosterStore(store.root)
    roster = roster_store.load()
    previous = next((item for item in roster.agents if item.id == agent_id), None)
    entry = Agent(id=agent_id, label=label if label is not None else previous.label if previous else None,
                  backend=agent_backend(config, given, previous.backend if previous else None))
    agents = [entry if item.id == agent_id else item for item in roster.agents]
    roster_store.save(AgentRoster(agents=agents if previous else [*agents, entry]))
    if previous:
        typer.echo(f"Changed {agent_id} ({kind.value}) in place; it keeps its position in the pool.")
    else:
        typer.echo(f"Added {agent_id} ({kind.value}).")
    try:
        AgentPool.load(store.root, config).get(agent_id)
    except ValueError as error:
        typer.echo(f"It cannot be used yet: {error}")
        return
    if previous:
        return
    if kind == Kind.codex and account == ORIGINAL_LOGIN:
        typer.echo("It uses the workspace's original login (.matharcs/codex-home); `matharcs agents` "
                   f"shows whether it is signed in (else: matharcs agents login {agent_id}).")
    elif kind == Kind.codex and not account:
        typer.echo(f"Sign it in with: matharcs agents login {agent_id}   (or in the browser's Agent pool)")


@app.command()
@friendly
def remove(ctx: typer.Context, agent_id: str):
    """Remove a pool agent. Saved runs keep their own pinned copy of it."""
    store, config = resources(ctx)
    roster_store = AgentRosterStore(store.root)
    roster = roster_store.load()
    if not any(item.id == agent_id for item in roster.agents):
        if agent_id == ORIGINAL_LOGIN:
            raise ValueError(NO_BUILTIN_AGENT)
        raise ValueError(f"{agent_id!r} is not a workspace pool agent (config.yaml entries are edited there)")
    roster_store.save(AgentRoster(agents=[item for item in roster.agents if item.id != agent_id]))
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
    if not chosen:
        raise ValueError(pool.empty_message())
    backends, unusable = {}, {}
    for identifier in chosen:
        try:
            backends[identifier] = pool.get(identifier).backend
        except ValueError as error:
            if agent_ids:
                raise  # A named agent the pool cannot resolve fails before any request.
            unusable[identifier] = str(error)
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(backends)))) as executor:
        results = dict(zip(backends, executor.map(
            lambda backend: probe(backend, store.root, config, timeout=timeout), backends.values())))
    for identifier in chosen:
        if identifier in unusable:
            typer.echo(f"{identifier}\tunusable: {unusable[identifier]}")
            continue
        result = results[identifier]
        typer.echo(f"{identifier}\t{'ok' if result['ok'] else 'FAILED'}\t{result['seconds']}s"
                   f"\t{result['model'] or 'provider default'}" + ("" if result["ok"] else f"\t{result['error']}"))
    if unusable or not all(result["ok"] for result in results.values()):
        raise typer.Exit(1)


def window_name(minutes) -> str:
    named = {300: "5-hour", 1440: "daily", 10080: "weekly"}
    if not minutes:
        return "limit"
    if minutes in named:
        return named[minutes]
    return f"{minutes // 1440}-day" if minutes % 1440 == 0 else (
        f"{minutes // 60}-hour" if minutes % 60 == 0 else f"{minutes}-minute")


def until(moment: float, now: float) -> str:
    seconds = moment - now
    if seconds <= 0:
        return "due"
    if seconds < 3600:
        return f"in {max(1, round(seconds / 60))} min"
    if seconds < 86400:
        return f"in {seconds / 3600:.0f} h"
    return f"in {seconds / 86400:.0f} d"


def describe_usage(result: dict, now: float) -> str:
    """One line per login: the share of each window left and when that window resets."""
    if result.get("error"):
        return f"unavailable: {result['error']}"
    reading = result.get("usage")
    if not reading:
        return "not signed in"
    parts = []
    limits = reading["limits"]
    for limit in limits:
        name = (limit["name"] or limit["model"] or limit["id"]) if len(limits) > 1 else None
        for window in limit["windows"]:
            left = 100 - window["used_percent"]
            text = f"{window_name(window['minutes'])} {left:.0f}% left" if left >= 1 or left == 0 else (
                f"{window_name(window['minutes'])} <1% left")
            if window["resets_at"]:
                try:
                    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(window["resets_at"]))
                    text += f", resets {stamp} ({until(window['resets_at'], now)})"
                except (OverflowError, OSError, ValueError):
                    pass  # a time this platform cannot show; the share left still stands
            parts.append(f"{name}: {text}" if name else text)
    blocked = reading["allowed"] is False or any(limit["reached"] for limit in limits)
    line = " · ".join(parts) or "no usage windows reported"
    if blocked:
        line = "LIMIT REACHED · " + line
        if reading.get("resets_available"):
            line += f" · {reading['resets_available']} usage reset(s) available in the official Codex"
    return line


@app.command()
@friendly
def usage(
    ctx: typer.Context,
    agent_ids: Annotated[list[str] | None, typer.Argument(
        help="Pool agent IDs; every Codex agent signed in with ChatGPT when omitted")] = None,
):
    """Show how much Codex usage each ChatGPT login has left and when its windows reset.

    Asks OpenAI once per login; no model request is made and no quota is spent."""
    from concurrent.futures import ThreadPoolExecutor

    from matharcs.providers.credentials import known_credential_env_names
    from matharcs.web.account import CodexAccount

    store, config = resources(ctx)
    pool = AgentPool.load(store.root, config)
    chosen = list(dict.fromkeys(agent_ids or pool.ids()))
    if not chosen:
        raise ValueError(pool.empty_message())
    excluded = tuple(sorted(known_credential_env_names(store.root, config)))
    logins, lines, unusable = {}, {}, False
    for identifier in chosen:
        try:
            backend = pool.get(identifier).backend
        except ValueError as error:
            if agent_ids:
                raise  # A named agent the pool cannot resolve fails before any request.
            lines[identifier], unusable = f"unusable: {error}", True
            continue
        if backend.mode != "codex" or backend.codex_auth != "chatgpt":
            if agent_ids:
                lines[identifier] = "no usage limit to read: it is billed to an API key"
            continue
        # Agents that share a login share its usage: one read each.
        logins.setdefault((backend.codex_identity, backend.codex_command), []).append(identifier)

    def read(login):
        identity, command = login
        account = CodexAccount(lambda: command, root=store.root, profile=identity, excluded_env=excluded)
        try:
            return account.usage()
        finally:
            account.close()

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(logins)))) as executor:
        results = dict(zip(logins, executor.map(read, logins)))
    now = time.time()
    for login, identifiers in logins.items():
        for identifier in identifiers:
            lines[identifier] = describe_usage(results[login], now)
    if not lines:
        typer.echo("No Codex agent signed in with ChatGPT in the pool; API-key agents have no usage limit to read.")
    for identifier in chosen:
        if identifier in lines:
            typer.echo(f"{identifier}\t{lines[identifier]}")
    if unusable or any(result.get("error") for result in results.values()):
        raise typer.Exit(1)


@app.command()
@friendly
def login(
    ctx: typer.Context,
    agent_id: Annotated[str, typer.Argument(help="The pool agent to sign in")],
    device_auth: Annotated[bool, typer.Option(help="Use the device-code flow (headless machines)")] = False,
    replace: Annotated[bool, typer.Option("--replace", help="Replace the login already stored for it")] = False,
):
    """Sign a Codex agent in with ChatGPT, inside this workspace's isolated login directory."""
    from matharcs.web.jobs import Jobs

    store, config = resources(ctx)
    agent = AgentPool.load(store.root, config).get(agent_id)
    if agent.backend.mode != "codex" or agent.backend.codex_auth != "chatgpt":
        raise ValueError("Only ChatGPT-login Codex agents sign in; API agents read a key from the environment")
    transport = NativeWorkBackend(agent.backend, store.root)
    home = transport.identity.home
    where = home.relative_to(store.root)
    running = busy_login(store.list_runs(), home, store.root, Jobs(store).running)
    if running:
        raise ValueError(f"Running task {running} signs in from {where}; stop it and wait for its worker "
                         "to finish before signing this login in again.")
    # A stored credential, whatever `codex login status` makes of it (checked, never read).
    if not replace and os.path.lexists(home / "auth.json"):
        raise ValueError(f"{where} already holds a login. Signing in again replaces it for every agent "
                         "that shares it; add --replace to do so.")
    environment = transport.identity.environment()
    executable = resolve_codex(agent.backend.codex_command, env=environment)
    command = [executable, *transport.identity.overrides(), "login"]
    if device_auth:
        command.append("--device-auth")
    typer.echo(f"Signing in agent {agent_id} ({where}); your normal Codex CLI / IDE login is not touched.")
    raise typer.Exit(subprocess.run(command, env=environment).returncode)
