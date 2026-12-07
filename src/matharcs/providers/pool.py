"""The workspace agent pool and the selection of agents for one task.

Pool entries hold connection settings and environment-variable *names* only. Codex owns
its subscription credentials; every API key stays in the launching environment.

The pool is ``agents`` in config.yaml followed by ``.matharcs/agents.json`` (written by the
browser's Agent pool page and ``matharcs agents``), in that order. Every agent is a peer; only
config.yaml entries are read-only in the browser. config.yaml's ``backend`` is not an agent: a
new agent starts from its settings. A task that names no agent takes the first one.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

from pydantic import Field, ValidationError, model_validator

from matharcs.config import (
    ORIGINAL_LOGIN,
    ORIGINAL_LOGIN_RESERVED,
    Agent,
    AgentSlot,
    BackendConfig,
    ChatConfig,
    Config,
    migrate_backend,
)
from matharcs.models import Model, Workflow
from matharcs.providers.catalog import validate_configured_selection
from matharcs.providers.identity import CodexIdentity

MAX_ROSTER_BYTES = 200_000
SECRET_KEY = re.compile(r"api.?key|authorization|password|secret|access.?token|refresh.?token", re.I)
# What the Agent pool page shows of an agent or of the template, and may set. Connection
# details (command, native_* settings, hosted tools) never leave the server.
FORM_FIELDS = ("mode", "provider", "model", "reasoning_effort", "codex_auth", "codex_api_key_env")
FORM_CHAT_FIELDS = ("api_key_env", "base_url")
# Runs pinned before seats recorded their pool agent ran on the former built-in agent.
FORMER_BUILTIN = "default"
NO_BUILTIN_AGENT = (
    "MathARCS no longer has a built-in `default` agent. Name a pool agent (`matharcs agents` "
    "lists them); to keep the login it used, add one with `--account default`."
)


def _no_embedded_secrets(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if SECRET_KEY.search(key):
                raise ValueError("Do not store credentials in agent tool settings")
            _no_embedded_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _no_embedded_secrets(item)


def original_login(root) -> bool:
    """Whether the workspace's original Codex login holds a credential (checked, never read).
    Earlier versions also created .matharcs/codex-home to list models, with no login in it."""
    return os.path.lexists(Path(root) / ".matharcs" / "codex-home" / "auth.json")


def empty_pool_message(root=None) -> str:
    message = ("The agent pool is empty: add an agent (`matharcs agents add <id>` or the Agent pool "
               "page), then sign it in (`matharcs agents login <id>` or its card).")
    if root is not None and original_login(root):
        message += (" To keep using the workspace's original login (.matharcs/codex-home), "
                    "add the agent with --account default.")
    return message


class AgentRoster(Model):
    """Workspace-local pool entries, editable from the browser and the CLI."""

    agents: list[Agent] = Field(default_factory=list, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def migrate_slots(cls, value):
        # MathARCS 0.1 stored Solve slots; they become ordinary pool agents, and their
        # routes are translated exactly as a 0.1 config.yaml is.
        if isinstance(value, dict) and "slots" in value and "agents" not in value:
            value = {**value, "agents": value["slots"]}
            value.pop("slots")
        if isinstance(value, dict) and isinstance(value.get("agents"), list):
            value = {**value, "agents": [
                {**item, "backend": migrate_backend(item["backend"])}
                if isinstance(item, dict) and isinstance(item.get("backend"), dict) else item
                for item in value["agents"]
            ]}
        return value

    @model_validator(mode="after")
    def distinct_agents(self):
        ids = [agent.id for agent in self.agents]
        if len(set(ids)) != len(ids):
            raise ValueError("Agent IDs must be unique")
        if ORIGINAL_LOGIN in ids:
            raise ValueError(ORIGINAL_LOGIN_RESERVED)
        for agent in self.agents:
            _no_embedded_secrets(agent.backend.chat.tools)
        return self


class AgentRosterStore:
    def __init__(self, root):
        self.directory = Path(root).resolve() / ".matharcs"
        self.path = self.directory / "agents.json"

    def _check_path(self):
        if self.directory.is_symlink() or self.path.is_symlink():
            raise ValueError("Agent settings must not be symbolic links")
        if self.path.exists() and (not self.path.is_file() or self.path.stat().st_nlink != 1):
            raise ValueError("Agent settings must be an unlinked regular file")

    def _read(self) -> dict:
        self._check_path()
        if not self.path.exists():
            return {}
        if self.path.stat().st_size > MAX_ROSTER_BYTES:
            raise ValueError("Agent settings exceed the local size limit")
        try:
            document = json.loads(self.path.read_text())
        except ValueError:
            raise ValueError("Agent settings (.matharcs/agents.json) are not valid JSON") from None
        if not isinstance(document, dict):
            raise ValueError("Agent settings (.matharcs/agents.json) must be a JSON object")
        return document

    def load(self) -> AgentRoster:
        document = self._read()
        # Earlier versions kept their built-in agent's settings under this key (null when
        # unedited). It defines no agent; see legacy_default.
        document.pop(ORIGINAL_LOGIN, None)
        return AgentRoster.model_validate(document)

    def legacy_default(self):
        """The former built-in agent's settings an earlier version kept here, raw and unread;
        None when there are none."""
        return self._read().get(ORIGINAL_LOGIN)

    def save(self, roster: AgentRoster):
        document = roster.model_dump(mode="json")
        # Carried forward unchanged: they are the only record of those edits.
        legacy = self.legacy_default()
        if legacy is not None:
            document[ORIGINAL_LOGIN] = legacy
        content = json.dumps(document, indent=2, ensure_ascii=False).encode()
        if len(content) > MAX_ROSTER_BYTES:
            raise ValueError("Agent settings exceed the local size limit")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._check_path()
        descriptor, temporary = tempfile.mkstemp(prefix=".agents-", dir=self.directory)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)


def _shown(value, limit=100):
    return value if isinstance(value, str) and len(value) <= limit and value.isprintable() else None


def legacy_default_view(value) -> dict | None:
    """What agents.json still keeps for the former built-in agent, for one notice."""
    if value is None:
        return None
    value = value if isinstance(value, dict) else {}
    backend = value.get("backend") if isinstance(value.get("backend"), dict) else {}
    view = {"label": _shown(value.get("label")), "model": _shown(backend.get("model")),
            "reasoning_effort": _shown(backend.get("reasoning_effort"), 50),
            "removed": value.get("removed") is True}
    details = [f"{name} {view[key]}" for key, name in (
        ("label", "label"), ("model", "model"), ("reasoning_effort", "reasoning effort")) if view[key]]
    if view["removed"]:
        details.append("removed from the pool")
    view["message"] = (
        "agents.json keeps settings of the former built-in agent"
        + (f" ({', '.join(details)})" if details else "")
        + "; add an agent with --account default to keep using that login."
    )
    return view


def kind_of(backend: BackendConfig) -> str:
    if backend.mode == "chat":
        return "responses"
    return "codex-api" if backend.codex_auth == "api_key" else "codex"


def form_settings(backend: BackendConfig) -> dict:
    """The settings the Agent pool page shows and may set; never connection details."""
    return {**{key: getattr(backend, key) for key in FORM_FIELDS},
            "chat": {key: getattr(backend.chat, key) for key in FORM_CHAT_FIELDS}}


def template_settings(config: Config) -> dict:
    """What a new agent starts from, as the Agent pool page may show it."""
    return {"kind": kind_of(config.backend), **form_settings(config.backend)}


def resolve_backend(config: Config, backend: BackendConfig) -> BackendConfig:
    """Resolve a provider alias against this workspace and check declared capabilities."""
    data = config.model_dump()
    data["backend"] = backend.model_dump()
    data["agents"] = []
    for name in ("solve", "formalize"):
        data[name].update(agents=None, supervisor=None, parallel_agents=None, agent_slots=[],
                          supervisor_backend=None)
    selection = Config.model_validate(data)
    validate_configured_selection(selection)
    return selection.backend.model_copy(deep=True)


def _given(raw) -> dict:
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or not isinstance(raw.get("chat", {}), (dict, type(None))):
        raise ValueError("An agent's backend must be a mapping of settings")
    given = migrate_backend(raw)
    given["chat"] = dict(given.get("chat") or {})
    if "mode" not in given and given.get("provider") is not None:
        given["mode"] = "codex" if given["provider"] == "codex" else "chat"
    return given


def _kind(data: dict) -> str:
    if data["mode"] == "chat":
        return "responses"
    return "codex-api" if data["codex_auth"] == "api_key" else "codex"


def _endpoint(data: dict):
    """Where a model id is looked up: Codex, or one Responses provider and endpoint."""
    if data["mode"] != "chat":
        return ("codex",)
    return ("chat", data.get("provider"), str(data["chat"].get("base_url", "")).rstrip("/"))


def _merged(base: dict, given: dict) -> dict:
    data = {**base, **{key: value for key, value in given.items() if key != "chat"}}
    if "provider" not in given and given["chat"].keys() & {"base_url", "api_key_env"}:
        data["provider"] = None  # A provider fixes its own endpoint and key.
    chat = base["chat"]
    if base.get("provider") not in {None, "codex", "chat"} and data.get("provider") != base["provider"]:
        # Every chat setting came from the provider left behind; none follows the agent to another
        # endpoint, its key variable least of all.
        chat = ChatConfig().model_dump(mode="json")
    data["chat"] = {**chat, **given["chat"]}
    return data


def _settle(config: Config, base: dict, given: dict) -> BackendConfig:
    data = _merged(base, given)
    if ("model" in base and "model" in given and given["model"] != base["model"]
            and "reasoning_effort" not in given):
        # As a one-run override does: another model may not support the previous effort.
        data["reasoning_effort"] = None
        if "reasoning_mode" not in given["chat"]:
            data["chat"]["reasoning_mode"] = None
    return resolve_backend(config, BackendConfig.model_validate(data))


def agent_backend(config: Config, given: dict | None, stored: BackendConfig | None = None) -> BackendConfig:
    """A pool agent's route from the settings a person gave (`matharcs agents add`, the page).

    An edit that keeps the agent's kind starts from its stored route. A new agent, or one whose
    kind changes, starts from config.yaml's ``backend`` without its login: the kind is the one
    given (else Codex with a ChatGPT login), provider and key settings come from the template only
    for the template's own kind, and its model only for the template's own provider. A changed
    model drops the reasoning effort unless one is given; the login is the agent's own unless
    given (the Agent validator).
    """
    given = _given(given)
    if stored is not None:
        base = stored.model_dump(mode="json")
        if _kind(_merged(base, given)) == _kind(base):
            return _settle(config, base, given)
    base = config.backend.model_dump(mode="json", exclude={"codex_identity", "codex_profile"})
    if given.get("codex_identity") == ORIGINAL_LOGIN:
        # A Codex profile lives in its login's home: the agent adopting that login keeps the one
        # the former built-in agent's routes used.
        base["codex_profile"] = config.backend.codex_profile
    template = dict(base)
    base.update(mode="codex", codex_auth="chatgpt")
    if _kind(_merged(base, given)) != _kind(template):
        defaults = BackendConfig().model_dump(mode="json")
        base.update({key: defaults[key] for key in ("provider", "chat", "codex_api_key_env")})
    if _endpoint(_merged(base, given)) != _endpoint(template):
        # A model belongs to its provider; another provider takes BackendConfig's own default.
        del base["model"], base["reasoning_effort"]
        base["chat"] = {**base["chat"], "reasoning_mode": None}
    return _settle(config, base, given)


def edit_roster(config: Config, stored: AgentRoster, document) -> AgentRoster:
    """agents.json after the Agent pool page posts its complete list of workspace agents.

    Each posted backend holds only the settings it sets (see agent_backend); a missing label
    keeps the stored one. Stored agents keep their places, new ones follow in the order posted,
    and an agent left out is removed.
    """
    AgentRoster.model_validate(document)  # The posted list itself, strictly.
    items = document["agents"] if "agents" in document else document.get("slots") or []
    previous = {agent.id: agent for agent in stored.agents}
    edited = {}
    for item in items:
        old = previous.get(item["id"])
        edited[item["id"]] = Agent(
            id=item["id"], label=item["label"] if "label" in item else old.label if old else None,
            backend=agent_backend(config, item.get("backend"), old.backend if old else None),
        )
    order = [identifier for identifier in previous if identifier in edited]
    order += [identifier for identifier in edited if identifier not in previous]
    return AgentRoster(agents=[edited[identifier] for identifier in order])


class AgentPool:
    """Read-only view of every agent this workspace can seat."""

    def __init__(self, config: Config, roster: AgentRoster | None = None, root=None):
        self.config = config
        # The workspace, for the checks of its login directories (stat only, never read).
        self.root = Path(root).resolve() if root is not None else None
        self.entries: dict[str, tuple[Agent, str]] = {}
        for agent in config.agents:
            self.entries[agent.id] = (agent, "config")
        for agent in (roster.agents if roster else []):
            # config.yaml is declarative and wins; the browser cannot shadow it.
            self.entries.setdefault(agent.id, (agent, "workspace"))

    @classmethod
    def load(cls, root, config: Config) -> AgentPool:
        return cls(config, AgentRosterStore(root).load(), root)

    def empty_message(self) -> str:
        return empty_pool_message(self.root)

    def first(self, *, codex: bool = False) -> str:
        """The agent a task takes when it names none: the first in the pool, or the first
        Codex agent where a seat must be one (Formalize)."""
        if not self.entries:
            raise ValueError(self.empty_message())
        for identifier, (agent, _) in self.entries.items():
            if not codex or agent.backend.mode == "codex":
                return identifier
        raise ValueError("No agent was named and the pool has no Codex agent, which every Formalize "
                         "seat must be: add one with `matharcs agents add <id>`, or name the seats.")

    def __contains__(self, identifier) -> bool:
        return identifier in self.entries

    def ids(self) -> list[str]:
        return list(self.entries)

    def source(self, identifier: str) -> str:
        return self.entries[identifier][1]

    def get(self, identifier: str) -> Agent:
        if identifier not in self.entries:
            if identifier == ORIGINAL_LOGIN:
                raise ValueError(NO_BUILTIN_AGENT)
            if not self.entries:
                raise ValueError(self.empty_message())
            known = ", ".join(self.entries)
            raise ValueError(f"Unknown agent {identifier!r}; the pool contains: {known}")
        agent = self.entries[identifier][0]
        backend = resolve_backend(self.config, agent.backend)
        if backend.mode == "codex" and backend.codex_identity == ORIGINAL_LOGIN:
            self._adopt_original_login(identifier, backend)
            # Pinned exactly as the former built-in agent's routes were: with no namespace.
            backend.codex_identity = None
        # Built without validation, so an agent's own default (its id) is not applied again.
        return Agent.model_construct(id=agent.id, label=agent.label, backend=backend)

    def _adopt_original_login(self, identifier: str, backend: BackendConfig):
        """Refuse whenever `default` could name two logins; never pick one."""
        prefix = "codex-api" if backend.codex_auth == "api_key" else "codex"
        named = self.config.backend.codex_identity
        if named == ORIGINAL_LOGIN:
            raise ValueError(
                f"Agent {identifier}: codex_identity: default used to follow backend.codex_identity "
                f"(default) to the login in .matharcs/{prefix}-accounts/default, which no pool agent "
                "can adopt (the runs pinned to it keep it). Remove backend.codex_identity from "
                "config.yaml (it no longer selects any login) and give this agent a login of its own."
            )
        if named is not None:
            raise ValueError(
                f"Agent {identifier}: codex_identity: default used to follow backend.codex_identity "
                f"({named}); set this agent's codex_identity to {named} to keep that login, or remove "
                "backend.codex_identity from config.yaml (it no longer selects any login) to use the "
                f"workspace's original login (.matharcs/{prefix}-home)."
            )
        if self.root is None:
            # Only the workspace's directories can show that `default` names one login.
            raise ValueError(f"Agent {identifier}: codex_identity: default is resolved only within a workspace")
        other = self.root / ".matharcs" / f"{prefix}-accounts" / ORIGINAL_LOGIN
        if os.path.lexists(other):
            raise ValueError(
                f"Agent {identifier}: codex_identity: default names the workspace's original login "
                f"(.matharcs/{prefix}-home), but .matharcs/{prefix}-accounts/default also exists. "
                "MathARCS does not choose between them; give this agent another codex_identity."
            )

    def seats(self, selection: list[str]) -> list[AgentSlot]:
        """One seat per selected id. A repeated id opens another session of that agent."""
        if not 1 <= len(selection) <= 32:
            raise ValueError("A team needs between 1 and 32 seats")
        seats, used, counts = [], set(), {}
        for identifier in selection:
            agent = self.get(identifier)
            counts[identifier] = number = counts.get(identifier, 0) + 1
            seat = identifier if number == 1 else f"{identifier}-{number}"
            while seat in used:
                number += 1
                seat = f"{identifier}-{number}"
            used.add(seat)
            label = agent.label or identifier
            seats.append(AgentSlot(
                id=seat, agent=identifier, backend=agent.backend,
                label=label if counts[identifier] == 1 else f"{label} #{counts[identifier]}",
            ))
        return seats

    def public(self) -> list[dict]:
        """Display fields only: no connection details beyond the host, never a key value."""
        result = []
        for identifier, (agent, source) in self.entries.items():
            backend = agent.backend
            kind = kind_of(backend)
            env = backend.api_key_env_name
            result.append({
                "id": identifier, "label": agent.label, "source": source, "kind": kind,
                "mode": backend.mode, "provider": backend.provider or backend.mode,
                "model": backend.model, "reasoning_effort": backend.reasoning_effort,
                "reasoning_mode": backend.chat.reasoning_mode if backend.mode == "chat" else None,
                "codex_auth": backend.codex_auth if backend.mode == "codex" else None,
                # The login namespace as stored; `default` is the workspace's original login.
                "account": backend.codex_identity if kind == "codex" else None,
                "api_key_env": env, "api_key_configured": bool(os.environ.get(env)) if env else None,
                "base_url": backend.chat.base_url if backend.mode == "chat" else None,
                "web_search": backend.native_web_search if backend.mode == "codex" else None,
                "editable": source == "workspace",
                "backend": {**form_settings(backend), "codex_identity": backend.codex_identity}
                if source == "workspace" else None,
            })
        return result


def _override(config: Config, backend: BackendConfig, model, reasoning_effort) -> BackendConfig:
    if model is None and reasoning_effort is None:
        return backend
    data = backend.model_dump()
    if model is not None and model != data["model"]:
        data["model"], data["reasoning_effort"] = model, None
        data["chat"]["reasoning_mode"] = None
    if reasoning_effort is not None:
        data["reasoning_effort"] = reasoning_effort
    # An override is held to the same declared capabilities as the pool entry it modifies.
    return resolve_backend(config, BackendConfig.model_validate(data))


def implicit_agent(config: Config, workflow, pool: AgentPool, *, agents: list[str] | None = None,
                   agent: str | None = None) -> str | None:
    """The agent a task takes because it names none (None when it names its agents): the first
    in the pool, or for Formalize, whose seats must be Codex agents, the first Codex agent."""
    workflow = Workflow(workflow)
    if workflow.team:
        team = config.team(workflow)
        if agents is not None or team.agents is not None or team.agent_slots:
            return None
        return pool.first(codex=workflow == Workflow.FORMALIZE)
    if agent or getattr(config, workflow.value).agent:
        return None
    return pool.first()


def implicit_note(identifier: str, workflow) -> str:
    codex = Workflow(workflow) == Workflow.FORMALIZE
    return (f"No agent was named, so this task took {identifier}, "
            f"the first {'Codex agent' if codex else 'agent'} in the pool.")


@contextmanager
def implicit_errors(identifier: str | None, workflow):
    """Errors about an agent a task took because it named none (``identifier``) say so."""
    try:
        yield
    except ValidationError:
        raise
    except ValueError as error:
        if identifier is None:
            raise
        text = str(error).rstrip()
        # Readiness reasons are clauses without a final stop.
        text += " " if text.endswith((".", "!", "?")) else ". "
        raise ValueError(text + implicit_note(identifier, workflow)) from error


def assign(config: Config, workflow, pool: AgentPool, *, agents: list[str] | None = None,
           supervisor: str | None = None, agent: str | None = None, model: str | None = None,
           reasoning_effort: str | None = None) -> Config:
    """Return the run configuration with every agent route of this task pinned.

    ``model``/``reasoning_effort`` are one-run overrides applied to each selected agent,
    which keeps single-variable comparisons between runs easy to set up.
    """
    workflow = Workflow(workflow)
    if workflow.team and agent is not None:
        raise ValueError(f"{workflow.value} takes a team (agents), not a single assistant")
    if not workflow.team and (agents is not None or supervisor is not None):
        raise ValueError(f"{workflow.value} uses one assistant; choose it with agent")
    implicit = implicit_agent(config, workflow, pool, agents=agents, agent=agent)
    data = config.model_dump()
    if workflow.team:
        team = config.team(workflow)
        selection = agents if agents is not None else team.agents
        pinned = agents is None and selection is None and bool(team.agent_slots)
        if pinned:
            # Inline seats written directly in the configuration are already resolved.
            seats = [slot.model_copy(deep=True) for slot in team.agent_slots]
            dedicated = team.supervisor_backend
        else:
            if implicit is not None:
                selection = [implicit] * (team.parallel_agents or 1)
            with implicit_errors(implicit, workflow):
                seats = pool.seats(list(selection))
            chosen = supervisor if supervisor is not None else team.supervisor
            dedicated = pool.get(chosen).backend if chosen else None
            data[workflow.value].update(agents=list(selection), supervisor=chosen)
        with implicit_errors(implicit, workflow):
            seats = [slot.model_copy(update={"backend": _override(config, slot.backend, model, reasoning_effort)})
                     for slot in seats]
        if dedicated is not None:
            dedicated = _override(config, dedicated, model, reasoning_effort)
        data[workflow.value].update(
            parallel_agents=len(seats), agent_slots=[slot.model_dump() for slot in seats],
            supervisor_backend=dedicated.model_dump() if dedicated is not None else None,
        )
        data["backend"] = seats[0].backend.model_dump()
    else:
        settings = getattr(config, workflow.value)
        chosen = agent or settings.agent or implicit
        data[workflow.value]["agent"] = chosen
        with implicit_errors(implicit, workflow):
            data["backend"] = _override(config, pool.get(chosen).backend, model, reasoning_effort).model_dump()
    result = Config.model_validate(data)
    billed = implicit is not None and pool.entries[implicit][0].backend.uses_api_key
    with implicit_errors(implicit if billed else None, workflow):
        ensure_billing_allowed(result, workflow)
    return result


def task_backends(config: Config, workflow) -> list[BackendConfig]:
    """Every route a task of this workflow may invoke, from its pinned configuration."""
    workflow = Workflow(workflow)
    if workflow.team:
        team = config.team(workflow)
        return team.configured_backends or [config.backend]
    return [config.backend]


def login_homes(config: Config, workflow, root) -> set[Path]:
    """The ChatGPT login directories the routes of a pinned task sign in from."""
    return {CodexIdentity(root, backend.codex_identity).home for backend in task_backends(config, workflow)
            if backend.mode == "codex" and backend.codex_auth == "chatgpt"}


def busy_login(runs: Iterable, home: Path, root, running) -> str | None:
    """A running task whose ChatGPT route signs in from ``home``: that login must not change."""
    for run in runs:
        if home in login_homes(Config.model_validate(run.config), run.workflow, root) and running(run.id):
            return run.id
    return None


def ensure_billing_allowed(config: Config, workflow) -> None:
    if not config.budget.allow_api_billing and any(
        backend.uses_api_key for backend in task_backends(config, workflow)
    ):
        raise ValueError(
            "This task would bill an API key, which budget.allow_api_billing: false forbids. "
            "Choose subscription agents or allow API billing."
        )


def team_summary(config: Config, workflow) -> dict:
    """Public description of a pinned team, for reports and the browser."""
    workflow = Workflow(workflow)
    if not workflow.team:
        backend = config.backend
        return {"agent": getattr(config, workflow.value).agent or FORMER_BUILTIN,
                "mode": backend.mode, "model": backend.model,
                "reasoning_effort": backend.reasoning_effort,
                "reasoning_mode": backend.chat.reasoning_mode if backend.mode == "chat" else None}
    team = config.team(workflow)

    def describe(backend: BackendConfig) -> dict:
        return {"mode": backend.mode, "provider": backend.provider or backend.mode,
                "model": backend.model, "reasoning_effort": backend.reasoning_effort,
                "reasoning_mode": backend.chat.reasoning_mode if backend.mode == "chat" else None,
                "codex_auth": backend.codex_auth if backend.mode == "codex" else None}

    seats = [{"id": slot.id, "agent": slot.agent, "label": slot.label, **describe(slot.backend)}
             for slot in team.agent_slots] or [
        {"id": FORMER_BUILTIN if index == 0 else f"{FORMER_BUILTIN}-{index + 1}",
         "agent": FORMER_BUILTIN, "label": None, **describe(config.backend)}
        for index in range(team.parallel_agents or 1)]
    return {
        "seats": seats, "agents": team.agents,
        "supervisor": team.supervisor,
        "supervisor_route": describe(team.supervisor_backend) if team.supervisor_backend else None,
        "max_groups": team.max_groups, "adaptive_coordination": team.adaptive_coordination,
    }
