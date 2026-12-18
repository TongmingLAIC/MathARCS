"""Workspace configuration: one agent pool, and the agents each workflow draws from it.

The pool is config.yaml ``agents`` followed by ``.matharcs/agents.json``; every agent is a
peer. ``backend`` is not an agent: it holds the settings a new agent starts from and, inside
a saved run configuration, the pinned route. Solve and Formalize select a *team* (any number
of seats, optionally a dedicated supervisor); Find and Organize select one assistant. A run
snapshot pins the resolved seats, so a later pool edit never moves a saved conversation to
another account.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, field_validator, model_serializer, model_validator

from matharcs.models import Model

DEFAULT_MODEL = "gpt-6-astra"
DEFAULT_REASONING_EFFORT = "max"
# The login namespace of the workspace's original Codex login, kept in .matharcs/codex-home
# (codex-api-home for API-key sessions). Earlier versions gave it to their built-in agent;
# an agent adopts it with codex_identity: default. It is not an agent id.
ORIGINAL_LOGIN = "default"
ORIGINAL_LOGIN_RESERVED = (
    "`default` names the workspace's original Codex login; give the agent another id and set "
    "codex_identity: default (CLI: --account default) to use that login."
)
# A 0.1 inline Codex seat signed in under its own id, here .matharcs/codex-accounts/default.
INLINE_DEFAULT_SEAT = (
    "config.yaml writes a team seat named `default` inline, but `default` now names the workspace's "
    "original Codex login (.matharcs/codex-home): give the seat another id. As a Codex seat it signed "
    "in at .matharcs/codex-accounts/default, which no pool agent can adopt (the runs pinned to it keep "
    "it), so under its new id it signs in anew."
)
IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
ENV_NAME = r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"


class ChatConfig(Model):
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=ENV_NAME)
    base_url: str = "https://api.openai.com/v1"
    reasoning_mode: Literal["standard", "pro"] | None = None
    poll_interval_seconds: float = Field(default=1, gt=0, le=30)
    request_timeout_seconds: float = Field(default=30, gt=0, le=60)
    tools: list[dict] = Field(
        default_factory=lambda: [
            {"type": "web_search"},
            {"type": "code_interpreter", "container": {"type": "auto"}},
        ]
    )

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value):
        from urllib.parse import urlsplit

        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("API base URL must be HTTP(S), without credentials, query or fragment")
        return value.rstrip("/")


class BackendConfig(Model):
    """How one agent is reached. ``codex`` is the official Codex agent with native tools;
    ``chat`` is an OpenAI-compatible Responses API harness with hosted tools."""

    mode: Literal["codex", "chat"] = "codex"
    provider: str | None = Field(default=None, pattern=IDENTIFIER)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    codex_command: str = "codex"
    model: str | None = DEFAULT_MODEL
    reasoning_effort: str | None = DEFAULT_REASONING_EFFORT
    codex_profile: str | None = None
    # A workspace-local credential namespace, never a caller-provided filesystem path. A pool
    # agent's `default` (the original login) is pinned as None; stored values are never rewritten.
    codex_identity: str | None = Field(default=None, pattern=IDENTIFIER)
    codex_auth: Literal["chatgpt", "api_key"] = "chatgpt"
    codex_api_key_env: str = Field(default="OPENAI_API_KEY", pattern=ENV_NAME)
    codex_sandbox_mode: Literal["workspace-write", "danger-full-access"] = "workspace-write"

    @model_serializer(mode="wrap")
    def _omit_default_sandbox_mode(self, handler):
        """Keep the default out of serialized routes.

        Route JSON is fingerprinted (``route_fingerprint``) and that digest is
        stored with saved attempts: adding a field with a default must not
        change the digest of routes recorded before the field existed.
        """
        data = handler(self)
        if isinstance(data, dict) and self.codex_sandbox_mode == "workspace-write":
            data.pop("codex_sandbox_mode", None)
        return data
    native_turn_timeout_seconds: float | None = Field(default=None, gt=0)
    native_web_search: Literal["live", "cached", "disabled"] = "live"
    native_network_access: bool = True
    # None inherits the isolated Codex configuration. Team seats never spawn nested agents.
    native_multi_agent: bool | None = None
    native_memories: bool | None = None
    native_max_log_bytes: int = Field(default=100_000_000, ge=100000)

    @model_validator(mode="before")
    @classmethod
    def scope_model_defaults(cls, value):
        """Default the model only for OpenAI routes; custom endpoints must name their own."""
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if data.get("provider") is not None and "mode" not in data:
            # Only the built-in codex provider is a Codex agent; every other provider is a
            # Responses endpoint. Without this, a pool entry naming a provider fell back to codex.
            data["mode"] = "codex" if data["provider"] == "codex" else "chat"
        chat = data.get("chat") or {}
        endpoint = (
            chat.base_url if isinstance(chat, ChatConfig) else
            chat.get("base_url", "https://api.openai.com/v1") if isinstance(chat, dict) else None
        )
        endpoint = endpoint.rstrip("/") if isinstance(endpoint, str) else endpoint
        custom = (
            data.get("provider") not in (None, "codex", "chat")
            or (data.get("mode") == "chat" and endpoint != "https://api.openai.com/v1")
        )
        if custom:
            data.setdefault("model", None)
            data.setdefault("reasoning_effort", None)
        elif data.get("model", DEFAULT_MODEL) != DEFAULT_MODEL:
            # An explicitly selected different model may not support max.
            data.setdefault("reasoning_effort", None)
        return data

    @property
    def uses_api_key(self) -> bool:
        return self.mode == "chat" or self.codex_auth == "api_key"

    @property
    def api_key_env_name(self) -> str | None:
        if self.mode == "chat":
            return self.chat.api_key_env
        return self.codex_api_key_env if self.uses_api_key else None


class Agent(Model):
    """One pool entry. Secrets never appear here: Codex owns its login, keys stay in the environment."""

    id: str = Field(pattern=IDENTIFIER)
    label: str | None = Field(default=None, min_length=1, max_length=100)
    backend: BackendConfig = Field(default_factory=BackendConfig)

    @model_validator(mode="after")
    def account_namespace(self):
        backend = self.backend
        if backend.mode == "chat":
            if backend.codex_identity is not None:
                raise ValueError("A Responses API agent has no Codex account")
        elif backend.codex_identity is None:
            # Each agent signs in separately unless it explicitly shares a namespace: another
            # agent's, or `default` for the workspace's original login (resolved by the pool).
            backend.codex_identity = self.id
        return self


class AgentSlot(Model):
    """A resolved team seat: one worker conversation pinned to one agent route."""

    id: str = Field(pattern=IDENTIFIER)
    label: str | None = Field(default=None, min_length=1, max_length=100)
    # Pool entry this seat was resolved from; None for an inline seat definition.
    agent: str | None = Field(default=None, pattern=IDENTIFIER)
    backend: BackendConfig

    @model_validator(mode="after")
    def account_namespace(self):
        if self.backend.mode == "chat":
            if self.backend.codex_identity is not None:
                raise ValueError("Responses API seats cannot select a Codex account identity")
        elif self.agent is None:
            # An inline seat is its own account; a pool seat keeps the pool agent's login.
            if self.backend.codex_identity not in {None, self.id}:
                raise ValueError("An inline Codex seat must use its own named account identity")
            self.backend.codex_identity = self.id
        return self


class TeamConfig(Model):
    """Who works on a Solve or Formalize task, and how the supervisor paces them."""

    # Pool selection. Repeat an id to seat several sessions of the same agent.
    agents: list[str] | None = Field(default=None, min_length=1, max_length=32)
    # Pool id of a dedicated supervisor; None lets seat 1 supervise between its own turns.
    supervisor: str | None = Field(default=None, pattern=IDENTIFIER)
    # None adds no group limit beyond the number of seats.
    max_groups: int | None = Field(default=None, ge=1, le=32, strict=True)
    # Null lets a long proof review finish naturally.
    supervisor_timeout_seconds: float | None = Field(default=600, gt=0, le=86400)
    board_review_interval_seconds: float = Field(default=300, gt=0, le=86400)
    adaptive_coordination: bool = Field(default=False, strict=True)
    # Resolved when a run is created and pinned in its snapshot. An explicit
    # parallel_agents without seats means that many sessions of the first pool agent.
    parallel_agents: int | None = Field(default=None, ge=1, le=32, strict=True)
    agent_slots: list[AgentSlot] = Field(default_factory=list, max_length=32)
    supervisor_backend: BackendConfig | None = None

    @field_validator("agents")
    @classmethod
    def agent_ids(cls, values):
        if values is not None and any(not re.fullmatch(IDENTIFIER, value) for value in values):
            raise ValueError("Team agents must be pool agent IDs")
        return values

    @model_validator(mode="after")
    def consistent_team(self):
        if self.agent_slots:
            if self.parallel_agents is None:
                # Bypass assignment validation: this is the model's own derived default.
                self.__dict__["parallel_agents"] = len(self.agent_slots)
            if self.parallel_agents != len(self.agent_slots):
                raise ValueError("parallel_agents must match the number of team seats")
            if len({slot.id for slot in self.agent_slots}) != len(self.agent_slots):
                raise ValueError("Team seat IDs must be unique")
        if self.supervisor_backend is not None:
            backend = self.supervisor_backend
            if not self.agent_slots:
                raise ValueError("A dedicated supervisor requires pinned team seats")
            if backend.mode == "chat" and backend.codex_identity is not None:
                raise ValueError("A Responses API supervisor cannot select a Codex account identity")
        return self

    @property
    def configured_backends(self) -> list[BackendConfig]:
        return [slot.backend for slot in self.agent_slots] + (
            [self.supervisor_backend] if self.supervisor_backend is not None else []
        )

    @property
    def invocation_limit(self) -> int:
        return (self.parallel_agents or 1) + int(self.supervisor_backend is not None)

    @property
    def group_limit(self) -> int:
        # Each active group needs at least one worker.
        return min(self.max_groups or 32, self.parallel_agents or 1)


SolveConfig = TeamConfig


class LeanConfig(Model):
    """The controller's own check of submitted Lean sources, independent of any agent's claim."""

    # Refuse to start a Formalize task that this machine cannot mechanically check.
    required: bool = True
    command: str = "lean"
    # Trusted prebuilt libraries (for example Mathlib's .lake/build/lib/lean), relative to the
    # workspace or absolute. Nothing is built or downloaded by the check.
    library_paths: list[str] = Field(default_factory=list, max_length=20)
    timeout_seconds: float = Field(default=600, gt=0, le=7200)
    # Lean's internal -M threshold; not a host-wide RAM cap. A check that imports all of
    # Mathlib needs about 6 GB (measured with Lean 4.36), so 4 GB cannot pass one.
    memory_mb: int = Field(default=8192, ge=256, le=65536)
    # Virtual address space includes Lean's stack reservations and mapped libraries.
    address_space_mb: int = Field(default=32768, ge=1024, le=131072)
    max_object_mb: int = Field(default=64, ge=1, le=1024)
    max_total_object_mb: int = Field(default=960, ge=1, le=4096)


class FormalizeConfig(TeamConfig):
    lean: LeanConfig = Field(default_factory=LeanConfig)


class FindConfig(Model):
    # Pool id of the single assistant; None uses the first pool agent.
    agent: str | None = Field(default=None, pattern=IDENTIFIER)
    # Independently fetch quoted sources before a status claim counts as supported.
    fetch_sources: bool = True
    max_sources: int = Field(default=12, ge=1, le=30)
    source_timeout_seconds: float = Field(default=60, gt=0, le=300)
    # Frozen dossier handed to a user-selected Solve task; skipped files are reported.
    context_max_files: int = Field(default=300, ge=1, le=3000)
    context_max_file_bytes: int = Field(default=8_000_000, ge=1000, le=100_000_000)
    context_max_total_bytes: int = Field(default=32_000_000, ge=1000, le=500_000_000)
    chat_context_max_bytes: int = Field(default=256_000, ge=1000, le=4_000_000)


class OrganizeConfig(Model):
    # Pool id of the single assistant; None uses the first pool agent.
    agent: str | None = Field(default=None, pattern=IDENTIFIER)


class BudgetConfig(Model):
    max_wall_time_minutes: float = Field(default=180, gt=0)
    solve_until_budget_exhausted: bool = Field(
        default=False,
        description="Solve keeps researching until the time budget closes admissions, even "
        "after an accepted complete claim. Other limits still apply.",
    )
    # Model calls across all agents of one run, including supervision.
    max_iterations: int = Field(default=50, gt=0)
    max_input_tokens: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    # False refuses every agent that bills an API key; subscription logins are unaffected.
    allow_api_billing: bool = True


class ToolConfig(Model):
    """Controller-side fetching and its isolated helper process (not the agents' own tools)."""

    timeout_seconds: float = Field(default=15, gt=0, le=300)
    memory_mb: int = Field(default=512, ge=128, le=8192)
    max_output_chars: int = Field(default=20000, ge=100, le=100000)
    web_timeout_seconds: float = Field(default=15, gt=0, le=60)
    web_interval_seconds: float = Field(default=3, ge=0)
    max_download_bytes: int = Field(default=2000000, ge=1000, le=10000000)


class ResourceConfig(Model):
    # Admission is shared by CLI and browser jobs within a workspace.
    max_concurrent_runs: int = Field(default=1, ge=1, le=32)
    max_concurrent_formal: int = Field(default=1, ge=1, le=16)
    # Cooperative protection based on sampled resident memory, not a hard OS quota.
    memory_soft_limit_mb: int | None = Field(default=None, ge=256)
    min_available_memory_mb: int = Field(default=256, ge=0)
    sample_interval_seconds: float = Field(default=2, ge=0.1, le=30)


class ModelChoice(Model):
    id: str = Field(min_length=1, max_length=200)
    label: str | None = Field(default=None, min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)
    # None means the provider has not supplied capability information.
    reasoning_efforts: list[str] | None = Field(default=None, max_length=30)
    default_reasoning_effort: str | None = Field(default=None, max_length=50)

    @field_validator("id", "label", "description", "default_reasoning_effort")
    @classmethod
    def plain_text(cls, value):
        if value is not None and any(ord(char) < 32 for char in value):
            raise ValueError("Model metadata must not contain control characters")
        return value

    @field_validator("reasoning_efforts")
    @classmethod
    def effort_values(cls, values):
        if values is not None and any(
            not value or len(value) > 50 or any(ord(char) < 32 for char in value)
            for value in values
        ):
            raise ValueError("Reasoning effort names must be nonempty short strings")
        return list(dict.fromkeys(values)) if values is not None else None

    @model_validator(mode="after")
    def effort_default(self):
        if self.default_reasoning_effort is not None and (
            self.reasoning_efforts is None
            or self.default_reasoning_effort not in self.reasoning_efforts
        ):
            raise ValueError("Default reasoning effort must be among the declared supported efforts")
        return self


class ModelProvider(Model):
    label: str = Field(min_length=1, max_length=200)
    transport: Literal["responses"] = "responses"
    chat: ChatConfig
    models: list[ModelChoice] = Field(default_factory=list, max_length=256)
    reasoning_modes: list[Literal["standard", "pro"]] = Field(default_factory=list, max_length=2)

    @field_validator("chat", mode="before")
    @classmethod
    def explicit_connection(cls, value):
        fields = value.model_fields_set if isinstance(value, ChatConfig) else value
        if not isinstance(fields, (set, dict)) or not {
            "base_url", "api_key_env", "tools"
        }.issubset(fields):
            raise ValueError("A custom provider must explicitly configure base_url, api_key_env and tools")
        return value

    @model_validator(mode="after")
    def consistent_choices(self):
        if len({item.id for item in self.models}) != len(self.models):
            raise ValueError("Provider model IDs must be unique")
        if self.chat.reasoning_mode and self.chat.reasoning_mode not in self.reasoning_modes:
            raise ValueError("Provider reasoning mode must be explicitly declared")
        return self


# Keys of the 0.1 schema whose features were removed. They are dropped on load so an
# existing config.yaml keeps working; none of them can silently change who is billed.
_OBSOLETE = {
    "backend": {"execution", "timeout_seconds", "max_retries"},
    "budget": {"finalize_minutes"},
    "solve": {"coordination"},
    "tools": {"lean_command"},
}


def migrate_backend(raw):
    """Translate one 0.1 agent route; removed modes fail loudly instead of changing meaning."""
    if not isinstance(raw, dict):
        return raw
    raw = dict(raw)
    if raw.get("execution", "native") != "native":
        raise ValueError("The structured protocol was removed in MathARCS 0.2; use native execution")
    if raw.get("mode") == "manual":
        raise ValueError("Manual handoff was removed in MathARCS 0.2; choose a codex or chat agent")
    if raw.get("mode") == "work":
        raw["mode"] = "codex"
    for key in _OBSOLETE["backend"]:
        raw.pop(key, None)
    return raw


def migrate_legacy(value):
    """Translate a 0.1 configuration. Unknown keys are still rejected by validation."""
    if not isinstance(value, dict):
        return value
    data = {key: (dict(item) if isinstance(item, dict) else item) for key, item in value.items()}
    backend = migrate_backend

    if "backend" in data:
        data["backend"] = backend(data["backend"])
    budget = data.get("budget")
    if isinstance(budget, dict):
        budget.pop("finalize_minutes", None)
        if "max_external_cost_usd" in budget:
            limit = budget.pop("max_external_cost_usd")
            if limit not in (None, 0):
                raise ValueError("max_external_cost_usd was replaced by budget.allow_api_billing")
            budget.setdefault("allow_api_billing", limit is None)
    for name in ("solve", "formalize"):
        team = data.get(name)
        if not isinstance(team, dict):
            continue
        if team.pop("coordination", "supervised") != "supervised":
            raise ValueError("Allocation scheduling was removed in MathARCS 0.2; teams are supervised")
        if team.get("supervisor_backend") is not None:
            team["supervisor_backend"] = backend(team["supervisor_backend"])
        team["agent_slots"] = [
            {**slot, "backend": backend(slot.get("backend"))} if isinstance(slot, dict) else slot
            for slot in team.get("agent_slots") or []
        ]
    agents = data.get("agents")
    if isinstance(agents, list):
        data["agents"] = [
            {**item, "backend": backend(item.get("backend"))}
            if isinstance(item, dict) and "backend" in item else item
            for item in agents
        ]
    tools = data.get("tools")
    if isinstance(tools, dict):
        tools.pop("lean_command", None)
    verification = data.pop("verification", None)
    if isinstance(verification, dict):
        find = dict(data.get("find") or {})
        for key in ("fetch_sources", "max_sources", "source_timeout_seconds"):
            if key in verification:
                find.setdefault(key, verification[key])
        data["find"] = find
        formalize = dict(data.get("formalize") or {})
        lean = dict(formalize.get("lean") or {})
        for old, new in (("lean_command", "command"), ("lean_library_paths", "library_paths")):
            if old in verification:
                lean.setdefault(new, verification[old])
        # Old resource limits were sized for small attached files, not a full Mathlib proof.
        formalize["lean"] = lean
        data["formalize"] = formalize
    discovery = data.pop("discovery", None)
    if isinstance(discovery, dict):
        data["find"] = {**discovery, **(data.get("find") or {})}
    data.pop("memory_context_chars", None)
    return data


class Config(Model):
    # Not a pool agent: the settings a new agent starts from (`matharcs agents add`, the Agent
    # pool page) and, inside a saved run configuration, the pinned route.
    backend: BackendConfig = Field(default_factory=BackendConfig)
    # Pool agents, read-only in the browser. They do not inherit `backend`. The Agent pool page
    # and `matharcs agents` keep more in .matharcs/agents.json, listed after these.
    agents: list[Agent] = Field(default_factory=list, max_length=64)
    model_providers: dict[str, ModelProvider] = Field(default_factory=dict, max_length=30)
    solve: TeamConfig = Field(default_factory=TeamConfig)
    formalize: FormalizeConfig = Field(default_factory=FormalizeConfig)
    find: FindConfig = Field(default_factory=FindConfig)
    organize: OrganizeConfig = Field(default_factory=OrganizeConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    resources: ResourceConfig = Field(default_factory=ResourceConfig)
    tools: ToolConfig = Field(default_factory=ToolConfig)

    @field_validator("model_providers")
    @classmethod
    def provider_identifiers(cls, values):
        if any(
            name in {"codex", "chat"} or not re.fullmatch(IDENTIFIER, name) for name in values
        ):
            raise ValueError("Custom provider IDs must be distinct from built-in backends")
        return values

    @model_validator(mode="before")
    @classmethod
    def resolve_provider(cls, value):
        if not isinstance(value, dict):
            return value
        data = migrate_legacy(value)
        profiles = data.get("model_providers") or {}

        def resolve(raw):
            was_model = isinstance(raw, BackendConfig)
            backend = raw or {}
            backend = backend.model_dump(exclude_unset=True) if isinstance(backend, BackendConfig) else dict(backend)
            provider = backend.get("provider")
            if provider is None:
                return raw if was_model else backend
            if provider in {"codex", "chat"}:
                mode = provider
            elif provider in profiles:
                mode = "chat"
                profile = profiles[provider]
                profile = profile if isinstance(profile, ModelProvider) else ModelProvider.model_validate(profile)
                old_chat = backend.get("chat") or {}
                old_chat = old_chat.model_dump() if isinstance(old_chat, ChatConfig) else old_chat
                resolved_chat = profile.chat.model_dump()
                if "reasoning_mode" in old_chat:
                    resolved_chat["reasoning_mode"] = old_chat["reasoning_mode"]
                if resolved_chat["reasoning_mode"] and resolved_chat["reasoning_mode"] not in profile.reasoning_modes:
                    raise ValueError("Reasoning mode is not declared by the selected provider")
                backend["chat"] = resolved_chat
            else:
                raise ValueError("Unknown model provider; configure it before selecting it")
            if "mode" in backend and backend["mode"] != mode:
                raise ValueError("Model provider and backend mode conflict")
            backend["mode"] = mode
            return BackendConfig.model_validate(backend) if was_model else backend

        def entries(items, model):
            result = []
            for item in items or []:
                item = item.model_dump(exclude_unset=True) if isinstance(item, model) else dict(item)
                result.append({**item, "backend": resolve(item.get("backend"))})
            return result

        if "backend" in data:
            data["backend"] = resolve(data["backend"])
        if data.get("agents"):
            data["agents"] = entries(data["agents"], Agent)
        for name, model in (("solve", TeamConfig), ("formalize", FormalizeConfig)):
            team = data.get(name)
            was_model = isinstance(team, TeamConfig)
            if was_model:
                team = team.model_dump(mode="json")
            if isinstance(team, dict):
                team = dict(team)
                team["agent_slots"] = entries(team.get("agent_slots"), AgentSlot)
                if team.get("supervisor_backend") is not None:
                    team["supervisor_backend"] = resolve(team["supervisor_backend"])
                data[name] = model.model_validate(team) if was_model else team
        return data

    @model_validator(mode="after")
    def distinct_agents(self):
        ids = [agent.id for agent in self.agents]
        if len(set(ids)) != len(ids):
            raise ValueError("Pool agent IDs must be unique")
        if ORIGINAL_LOGIN in ids:
            raise ValueError(ORIGINAL_LOGIN_RESERVED)
        return self

    def team(self, workflow) -> TeamConfig:
        """Team settings of a Solve or Formalize task."""
        return self.formalize if str(workflow) == "formalize" else self.solve


def adopt_inline_seats(data: dict) -> dict:
    """Read the seats and supervisor a 0.1 config.yaml defined inline as pool agents.

    The team then selects them by id, so the CLI and the browser list and seat the same
    agents. Logins do not move: a seat keeps its own namespace, and a supervisor that
    named none keeps the workspace's original login (.matharcs/codex-home).
    """
    pool = data.get("agents")
    if pool is not None and not isinstance(pool, list):
        return data  # Malformed; validation reports it.
    pool, result = list(pool or []), dict(data)
    known = {item["id"]: item for item in pool if isinstance(item, dict) and isinstance(item.get("id"), str)}

    def adopt(entry):
        if known.setdefault(entry["id"], entry) != entry:
            raise ValueError(f"config.yaml defines agent {entry['id']} twice with different settings")
        if entry not in pool:
            pool.append(entry)

    for name in ("solve", "formalize"):
        team = result.get(name)
        if not isinstance(team, dict):
            continue
        slots, supervisor = team.get("agent_slots"), team.get("supervisor_backend")
        inline = isinstance(slots, list) and bool(slots) and all(
            isinstance(slot, dict) and isinstance(slot.get("id"), str) and slot.get("agent") is None
            and set(slot) <= {"id", "label", "agent", "backend"} for slot in slots
        )
        if (slots and not inline) or not (inline or isinstance(supervisor, dict)):
            continue  # Nothing inline, or a shape only validation can explain.
        team = result[name] = dict(team)
        if inline:
            if any(slot["id"] == ORIGINAL_LOGIN for slot in slots):
                raise ValueError(INLINE_DEFAULT_SEAT)
            for slot in slots:
                adopt({key: value for key, value in slot.items() if key != "agent"})
            count = team.pop("parallel_agents", None)
            if count not in (None, len(slots)):
                raise ValueError(f"{name}.parallel_agents must match the number of team seats")
            team.pop("agent_slots")
            if team.get("agents") is None:
                team["agents"] = [slot["id"] for slot in slots]
        if isinstance(supervisor, dict):
            entry, identifier = dict(supervisor), f"{name}-supervisor"
            codex = entry.get("mode") in {"codex", "work"} or (
                entry.get("mode") is None and entry.get("provider") in {None, "codex"})
            if codex and entry.get("codex_identity") is None:
                entry["codex_identity"] = ORIGINAL_LOGIN
            adopt({"id": identifier, "backend": entry})
            team.pop("supervisor_backend")
            if team.get("supervisor") is None:
                team["supervisor"] = identifier
    if pool:
        result["agents"] = pool
    return result


def load_config(root: Path, path: Path | None = None) -> Config:
    path = path or root / "config.yaml"
    if not path.exists():
        return Config()
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        # The parser's own message quotes the file; the position is enough to find the slip.
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        raise ValueError(f"{path.name} is not valid YAML{where}") from None
    if data is None:
        return Config()
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must be a mapping of settings")
    return Config.model_validate(adopt_inline_seats(data))


def duration_minutes(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(s|m|h)", value.strip())
    if not match or float(match[1]) <= 0:
        raise ValueError("Use a positive duration such as 30s, 20m or 3h")
    return float(match[1]) * {"s": 1 / 60, "m": 1, "h": 60}[match[2]]
