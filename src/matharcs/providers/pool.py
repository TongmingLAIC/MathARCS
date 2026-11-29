"""The workspace agent pool and the selection of agents for one task.

Pool entries hold connection settings and environment-variable *names* only. Codex owns
its subscription credentials; every API key stays in the launching environment.

Three sources form the pool, in this order: the built-in ``default`` agent (the
``backend`` section), ``agents`` in config.yaml, and ``.matharcs/agents.json`` written by
the browser's Agent pool page or ``matharcs agents``. That file may also hold the browser's
edits to ``default``, which replace the few route settings the page can change.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from pydantic import Field, field_validator, model_validator

from matharcs.config import (
    DEFAULT_AGENT,
    Agent,
    AgentSlot,
    BackendConfig,
    Config,
    load_config,
    migrate_backend,
)
from matharcs.models import Model, Workflow
from matharcs.providers.catalog import validate_configured_selection

MAX_ROSTER_BYTES = 200_000
SECRET_KEY = re.compile(r"api.?key|authorization|password|secret|access.?token|refresh.?token", re.I)


def _no_embedded_secrets(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if SECRET_KEY.search(key):
                raise ValueError("Do not store credentials in agent tool settings")
            _no_embedded_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _no_embedded_secrets(item)


# What the browser may change about the default agent; config.yaml keeps everything else.
DEFAULT_FIELDS = ("mode", "provider", "model", "reasoning_effort", "codex_auth", "codex_api_key_env")
DEFAULT_CHAT_FIELDS = ("api_key_env", "base_url")


class DefaultAgent(Model):
    """The browser's edits to the agent that config.yaml's ``backend`` section defines (id
    ``default``), or its removal from the pool. It is a peer of every other agent; only where
    its settings start from differs."""

    label: str | None = Field(default=None, min_length=1, max_length=100)
    backend: dict = Field(default_factory=dict)
    removed: bool = False

    @field_validator("backend")
    @classmethod
    def editable_settings(cls, value):
        chat = value.get("chat", {})
        if (set(value) - {*DEFAULT_FIELDS, "chat"} or not isinstance(chat, dict)
                or set(chat) - set(DEFAULT_CHAT_FIELDS)):
            raise ValueError("Only the default agent's type, model, reasoning effort and key "
                             "settings can be changed here; edit the rest in config.yaml")
        return value


class AgentRoster(Model):
    """Workspace-local pool entries, editable from the browser and the CLI."""

    agents: list[Agent] = Field(default_factory=list, max_length=64)
    default: DefaultAgent | None = None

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
        if DEFAULT_AGENT in ids:
            raise ValueError("The default agent is configured in config.yaml, not in the pool file")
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

    def load(self) -> AgentRoster:
        self._check_path()
        if not self.path.exists():
            return AgentRoster()
        if self.path.stat().st_size > MAX_ROSTER_BYTES:
            raise ValueError("Agent settings exceed the local size limit")
        return AgentRoster.model_validate_json(self.path.read_text())

    def save(self, roster: AgentRoster):
        self._check_path()
        content = roster.model_dump_json(indent=2).encode()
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


def apply_default(config: Config, edits: DefaultAgent | None) -> Config:
    """config.yaml with the default agent's route as edited in the browser."""
    if edits is None or edits.removed or not edits.backend:
        return config
    data = config.backend.model_dump(mode="json")
    data.update({key: edits.backend[key] for key in DEFAULT_FIELDS if key in edits.backend})
    if edits.backend.get("provider") and "mode" not in edits.backend:
        data["mode"] = "codex" if edits.backend["provider"] == "codex" else "chat"
    data["chat"] = {**data["chat"], **edits.backend.get("chat", {})}
    return config.model_copy(update={"backend": resolve_backend(config, BackendConfig.model_validate(data))})


def workspace_config(root, path=None) -> Config:
    """The configuration a new task starts from: config.yaml, with the browser's edits to
    the default agent. Saved runs keep the configuration they were created with."""
    return apply_default(load_config(root, path), AgentRosterStore(root).load().default)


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


class AgentPool:
    """Read-only view of every agent this workspace can seat."""

    def __init__(self, config: Config, roster: AgentRoster | None = None):
        self.config = config
        self.default_edits = roster.default if roster else None
        label = self.default_edits.label if self.default_edits else None
        self.entries: dict[str, tuple[Agent, str]] = {}
        if not self.removed_default:
            self.entries[DEFAULT_AGENT] = (
                Agent(id=DEFAULT_AGENT, label=label, backend=config.backend.model_copy(deep=True)), "builtin")
        for agent in config.agents:
            self.entries[agent.id] = (agent, "config")
        for agent in (roster.agents if roster else []):
            # config.yaml is declarative and wins; the browser cannot shadow it.
            self.entries.setdefault(agent.id, (agent, "workspace"))

    @classmethod
    def load(cls, root, config: Config) -> AgentPool:
        return cls(config, AgentRosterStore(root).load())

    @property
    def removed_default(self) -> bool:
        return bool(self.default_edits and self.default_edits.removed)

    def first(self) -> str:
        """The agent a task uses when it names none: the first in the pool, whichever it is."""
        if not self.entries:
            raise ValueError("The agent pool is empty: add an agent on the Agent pool page or with matharcs agents add")
        return next(iter(self.entries))

    def __contains__(self, identifier) -> bool:
        return identifier in self.entries

    def ids(self) -> list[str]:
        return list(self.entries)

    def source(self, identifier: str) -> str:
        return self.entries[identifier][1]

    def get(self, identifier: str) -> Agent:
        if identifier not in self.entries:
            known = ", ".join(self.entries)
            raise ValueError(f"Unknown agent {identifier!r}; the pool contains: {known}")
        agent = self.entries[identifier][0]
        backend = resolve_backend(self.config, agent.backend)
        backend.codex_identity = self.namespace(identifier, backend)
        # Built without validation: the namespace is resolved, and an agent's own default
        # (its id) must not be applied to one that shares the workspace login.
        return Agent.model_construct(id=agent.id, label=agent.label, backend=backend)

    def namespace(self, identifier: str, backend: BackendConfig) -> str | None:
        """The Codex login this agent uses. ``default`` names the built-in agent's login."""
        if identifier != DEFAULT_AGENT and backend.codex_identity == DEFAULT_AGENT:
            return self.config.backend.codex_identity
        return backend.codex_identity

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
        """Display fields only: no endpoints beyond the host, never a key value."""
        result = []
        for identifier, (agent, source) in self.entries.items():
            backend = agent.backend
            kind = "responses" if backend.mode == "chat" else (
                "codex-api" if backend.codex_auth == "api_key" else "codex")
            env = backend.api_key_env_name
            result.append({
                "id": identifier, "label": agent.label, "source": source, "kind": kind,
                "mode": backend.mode, "provider": backend.provider or backend.mode,
                "model": backend.model, "reasoning_effort": backend.reasoning_effort,
                "reasoning_mode": backend.chat.reasoning_mode if backend.mode == "chat" else None,
                "codex_auth": backend.codex_auth if backend.mode == "codex" else None,
                "account": (self.namespace(identifier, backend) or DEFAULT_AGENT) if kind == "codex" else None,
                "api_key_env": env, "api_key_configured": bool(os.environ.get(env)) if env else None,
                "base_url": backend.chat.base_url if backend.mode == "chat" else None,
                "web_search": backend.native_web_search if backend.mode == "codex" else None,
                "editable": source == "workspace",
                "backend": backend.model_dump(mode="json") if source == "workspace" else None,
                # The default agent is edited in place, over config.yaml: only the settings the
                # page may change are shown, never its command or other connection details.
                "customized": source == "builtin" and self.default_edits is not None,
                "settings": {**{key: getattr(backend, key) for key in DEFAULT_FIELDS},
                             "chat": {key: getattr(backend.chat, key) for key in DEFAULT_CHAT_FIELDS}}
                if source == "builtin" else None,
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


def assign(config: Config, workflow, pool: AgentPool, *, agents: list[str] | None = None,
           supervisor: str | None = None, agent: str | None = None, model: str | None = None,
           reasoning_effort: str | None = None) -> Config:
    """Return the run configuration with every agent route of this task pinned.

    ``model``/``reasoning_effort`` are one-run overrides applied to each selected agent,
    which keeps single-variable comparisons between runs easy to set up.
    """
    workflow = Workflow(workflow)
    data = config.model_dump()
    if workflow.team:
        if agent is not None:
            raise ValueError(f"{workflow.value} takes a team (agents), not a single assistant")
        team = config.team(workflow)
        selection = agents if agents is not None else team.agents
        pinned = agents is None and selection is None and bool(team.agent_slots)
        if pinned:
            # Inline seats written directly in the configuration are already resolved.
            seats = [slot.model_copy(deep=True) for slot in team.agent_slots]
            dedicated = team.supervisor_backend
        else:
            if selection is None:
                selection = [pool.first()] * (team.parallel_agents or 1)
            seats = pool.seats(list(selection))
            chosen = supervisor if supervisor is not None else team.supervisor
            dedicated = pool.get(chosen).backend if chosen else None
            data[workflow.value].update(agents=list(selection), supervisor=chosen)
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
        if agents is not None or supervisor is not None:
            raise ValueError(f"{workflow.value} uses one assistant; choose it with agent")
        settings = getattr(config, workflow.value)
        chosen = agent or settings.agent or pool.first()
        data[workflow.value]["agent"] = chosen
        data["backend"] = _override(config, pool.get(chosen).backend, model, reasoning_effort).model_dump()
    result = Config.model_validate(data)
    ensure_billing_allowed(result, workflow)
    return result


def task_backends(config: Config, workflow) -> list[BackendConfig]:
    """Every route a task of this workflow may invoke, from its pinned configuration."""
    workflow = Workflow(workflow)
    if workflow.team:
        team = config.team(workflow)
        return team.configured_backends or [config.backend]
    return [config.backend]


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
        return {"agent": getattr(config, workflow.value).agent or DEFAULT_AGENT,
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
        {"id": DEFAULT_AGENT if index == 0 else f"{DEFAULT_AGENT}-{index + 1}",
         "agent": DEFAULT_AGENT, "label": None, **describe(config.backend)}
        for index in range(team.parallel_agents or 1)]
    return {
        "seats": seats, "agents": team.agents,
        "supervisor": team.supervisor,
        "supervisor_route": describe(team.supervisor_backend) if team.supervisor_backend else None,
        "max_groups": team.max_groups, "adaptive_coordination": team.adaptive_coordination,
    }
