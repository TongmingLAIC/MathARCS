"""Pool management, per-agent Codex logins and admission checks for the browser."""

from __future__ import annotations

import subprocess
import threading

from matharcs.config import BackendConfig
from matharcs.models import Workflow
from matharcs.providers.chat import ChatBackend
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.credentials import known_credential_env_names
from matharcs.providers.pool import (
    FORMER_BUILTIN,
    AgentPool,
    AgentRoster,
    AgentRosterStore,
    edit_roster,
    ensure_billing_allowed,
    legacy_default_view,
    original_login,
    task_backends,
    template_settings,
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
        root = self.service.store.root
        return {
            "agents": pool.public(),
            # What a new agent starts from (config.yaml's backend), without connection details.
            "template": template_settings(config),
            # The workspace's original login (.matharcs/codex-home) holds a credential to adopt.
            "original_login": original_login(root),
            "legacy_default": legacy_default_view(self.store.legacy_default()),
            "providers": [{"id": name, "label": provider.label} for name, provider in config.model_providers.items()],
        }

    def excluded_env(self, config=None):
        config = config or self.service.config()
        return tuple(sorted(known_credential_env_names(self.service.store.root, config)))

    def save(self, document):
        """Replace the workspace-managed entries with the page's list (see edit_roster).
        config.yaml entries are never shadowed."""
        posted = AgentRoster.model_validate(document)
        config = self.service.config()
        clash = sorted(agent.id for agent in posted.agents if agent.id in AgentPool(config))
        if clash:
            raise ValueError(f"Already defined in config.yaml: {', '.join(clash)}")
        # Fail before writing if a named provider is missing or capabilities conflict.
        with self.lock:
            self.store.save(edit_roster(config, self.store.load(), document))
            self._close_stale(self.pool(config))
        return self.public()

    def _key(self, backend: BackendConfig):
        return (backend.codex_identity, backend.codex_command)

    def _close_stale(self, pool: AgentPool):
        current = set()
        for identifier in pool.ids():
            try:
                backend = pool.get(identifier).backend
            except ValueError:
                continue  # An agent the pool refuses to resolve keeps no account client.
            if subscription(backend):
                current.add(self._key(backend))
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

    def usage(self, identifier: str) -> dict:
        """Ask OpenAI once, through this agent's own login, how much Codex usage it has left.
        No model request is made and no quota is spent."""
        config = self.service.config()
        backend = self.pool(config).get(identifier).backend
        if not subscription(backend):
            raise ValueError("Only a Codex agent signed in with ChatGPT has a usage limit to read")
        return self.operate(backend, "usage", config=config)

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
            if backend.codex_identity is None:
                return ("sign in with ChatGPT: this task uses the workspace's original login "
                        "(.matharcs/codex-home); add an agent with codex_identity: default (`matharcs "
                        "agents add <id> --account default`) if none uses it, and sign that agent in")
            if backend.codex_identity == FORMER_BUILTIN:
                # Pinned by an earlier version under that literal name, which now names another login.
                return ("this task uses the login in .matharcs/codex-accounts/default, which is not "
                        "signed in with ChatGPT and which no pool agent can sign in again; start a new "
                        "task with a signed-in agent")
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
            routes = [(chosen or FORMER_BUILTIN, config.backend)]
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
