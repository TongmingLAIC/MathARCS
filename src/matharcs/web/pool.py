"""Pool management, per-agent Codex logins and admission checks for the browser."""

from __future__ import annotations

import subprocess
import threading

from matharcs.config import DEFAULT_AGENT, BackendConfig, load_config
from matharcs.models import Workflow
from matharcs.providers.chat import ChatBackend
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.credentials import known_credential_env_names
from matharcs.providers.pool import (
    AgentPool,
    AgentRoster,
    AgentRosterStore,
    DefaultAgent,
    apply_default,
    ensure_billing_allowed,
    resolve_backend,
    task_backends,
)
from matharcs.providers.probe import probe
from matharcs.web.account import CodexAccount

CHATGPT = {"chatgpt", "chatgptAuthTokens"}


def subscription(backend: BackendConfig) -> bool:
    return backend.mode == "codex" and backend.codex_auth == "chatgpt"


class AgentConnections:
    def __init__(self, service, *, account_factory=CodexAccount, probe=probe):
        # Startup binds its socket before loading a workspace: resolve the service lazily.
        self._service = service
        self.account_factory = account_factory
        self.probe = probe
        self.accounts = {}
        self.lock = threading.RLock()

    @property
    def service(self):
        return self._service() if callable(self._service) else self._service

    @property
    def store(self):
        return AgentRosterStore(self.service.store.root)

    def pool(self, config=None) -> AgentPool:
        return AgentPool.load(self.service.store.root, config or self.service.config())

    def public(self):
        config = self.service.config()
        pool = self.pool(config)
        return {
            "agents": pool.public(),
            # config.yaml's agent, taken out of the pool on the page; it can be put back.
            "default_removed": pool.removed_default,
            "model_defaults": BackendConfig().model_dump(include={"model", "reasoning_effort"}),
            "providers": [{"id": name, "label": provider.label} for name, provider in config.model_providers.items()],
        }

    def excluded_env(self, config=None):
        config = config or self.service.config()
        return tuple(sorted(known_credential_env_names(self.service.store.root, config)))

    def save(self, roster: AgentRoster):
        """Replace the workspace-managed entries. config.yaml entries are never shadowed."""
        config = self.service.config()
        declared = set(AgentPool(config).ids())
        clash = sorted(agent.id for agent in roster.agents if agent.id in declared)
        if clash:
            raise ValueError(f"Already defined in config.yaml: {', '.join(clash)}")
        # Fail before writing if a named provider is missing or capabilities conflict.
        with self.lock:
            resolved = AgentRoster(agents=[
                agent.model_copy(update={"backend": resolve_backend(config, agent.backend)})
                for agent in roster.agents
            ], default=self.store.load().default)
            self.store.save(resolved)
            self._close_stale(self.pool(config))
        return self.public()

    def save_default(self, edits: DefaultAgent | None):
        """Change the default agent's route in the browser, or (None) return to config.yaml."""
        # Checked against config.yaml itself, not against the edits being replaced.
        apply_default(load_config(self.service.store.root, self.service.config_path), edits)
        with self.lock:
            current = self.store.load()
            self.store.save(AgentRoster(agents=current.agents, default=edits))
            self._close_stale(self.pool())
        return self.public()

    def _key(self, backend: BackendConfig):
        return (backend.codex_identity, backend.codex_command)

    def _close_stale(self, pool: AgentPool):
        current = {self._key(pool.get(i).backend) for i in pool.ids() if subscription(pool.get(i).backend)}
        for key in list(self.accounts):
            if key not in current:
                self.accounts.pop(key).close()

    def account(self, backend: BackendConfig, config=None):
        if not subscription(backend):
            raise ValueError("This agent reads an API key from the server environment; it has no ChatGPT login")
        key = self._key(backend)
        excluded_env = self.excluded_env(config)
        with self.lock:
            previous = self.accounts.get(key)
            if previous is not None and not set(excluded_env).issubset(
                getattr(previous, "excluded_env", ())
            ):
                self.accounts.pop(key).close()
            if key not in self.accounts:
                command = backend.codex_command
                self.accounts[key] = self.account_factory(
                    lambda: command, root=self.service.store.root, profile=backend.codex_identity,
                    excluded_env=excluded_env,
                )
            return self.accounts[key]

    def backend(self, identifier: str) -> BackendConfig:
        return self.pool().get(identifier).backend

    def test(self, identifier: str) -> dict:
        """Ask the provider once, through this agent's own route, whether it will serve it."""
        config = self.service.config()
        return self.probe(self.pool(config).get(identifier).backend, self.service.store.root, config)

    def operate(self, backend: BackendConfig, action="status", *, config=None):
        """Only a pending device login needs a persistent app-server connection."""
        account = self.account(backend, config)
        try:
            operation = account.start if action == "login" else getattr(account, action)
            return operation()
        finally:
            release = getattr(account, "release_idle", None)
            if release is not None:
                release()

    def readiness(self, backend: BackendConfig, config) -> str | None:
        """Why this route cannot run now, checked locally without a model request."""
        try:
            if backend.mode == "chat":
                ChatBackend(backend).check()
                return None
            if backend.codex_auth == "api_key":
                transport = NativeWorkBackend(backend, self.service.store.root)
                transport.identity.excluded_env.update(self.excluded_env(config))
                transport.check()
                return None
        except (OSError, subprocess.SubprocessError):
            return "the Codex CLI is unavailable or timed out"
        except ValueError as error:
            return str(error)
        status = self.operate(backend, config=config)
        if not status.get("available"):
            return status.get("error") or "the Codex CLI is unavailable"
        if not status.get("authenticated") or (status.get("account") or {}).get("type") not in CHATGPT:
            return "sign in with ChatGPT on the Agent pool page"
        return None

    def ensure_ready(self, config, workflow):
        """Check the task's pinned routes, not whatever the editable pool says now."""
        workflow = Workflow(workflow)
        ensure_billing_allowed(config, workflow)
        team = config.team(workflow) if workflow.team else None
        routes = [(slot.label or slot.id, slot.backend) for slot in team.agent_slots] if team else []
        if team and team.supervisor_backend is not None:
            routes.append(("Supervisor", team.supervisor_backend))
        if not routes:
            chosen = None if workflow.team else getattr(config, workflow.value).agent
            routes = [(chosen or DEFAULT_AGENT, config.backend)]
        seen = {}
        for name, backend in routes:
            key = backend.model_dump_json()
            if key not in seen:
                seen[key] = self.readiness(backend, config)
            if seen[key]:
                raise ValueError(f"Agent {name}: {seen[key]}")
        return task_backends(config, workflow)

    def close(self):
        with self.lock:
            for account in self.accounts.values():
                account.close()
            self.accounts.clear()
