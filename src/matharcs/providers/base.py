from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from matharcs.config import BackendConfig
from matharcs.providers.identity import CodexIdentity


class BackendStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"
    RATE_LIMITED = "RATE_LIMITED"
    UNSUPPORTED = "UNSUPPORTED"


@dataclass
class BackendResult:
    status: BackendStatus
    text: str = ""
    error: str | None = None
    usage: dict = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    invoked: bool = False
    session_id: str | None = None
    runtime: dict = field(default_factory=dict)
    pending: bool = False


class CodexCLIError(ValueError):
    """Safe installation diagnostics, without executable paths or raw process output."""

    messages = {
        "CLI_NOT_FOUND": "No working Codex CLI found. Install the official CLI in the environment "
        "running MathARCS, then restart MathARCS from that environment and refresh.",
        "CLI_UNAVAILABLE": "The installed Codex CLI could not run. Repair the official CLI "
        "installation in the environment running MathARCS, then refresh.",
        "CLI_PLATFORM_DEPENDENCY_MISSING": "The Codex npm launcher is missing its platform package. "
        "Install the official CLI in the environment running MathARCS. In WSL, install the "
        "Linux CLI inside WSL, then refresh the account status.",
    }

    def __init__(self, code):
        self.code = code
        super().__init__(self.messages[code])


def resolve_codex(
    command: str, deadline: float | None = None, *, env: dict | None = None
) -> str:
    """Skip broken PATH shims, but never replace an explicitly configured executable."""
    candidates = [command]
    if command == "codex":
        candidates = [
            str(Path(p) / "codex") for p in os.get_exec_path(env) if (Path(p) / "codex").is_file()
        ]
    failure = "CLI_NOT_FOUND"
    for candidate in dict.fromkeys(candidates):
        available = 8 if deadline is None else min(8, deadline - time.monotonic())
        if available <= 0:
            raise subprocess.TimeoutExpired("Codex executable detection", 0)
        try:
            result = subprocess.run(
                [candidate, "--version"], capture_output=True, text=True, timeout=available,
                env=env,
            )
            if result.returncode == 0 and "codex" in result.stdout.lower():
                search_path = os.pathsep.join(os.get_exec_path(env))
                return str(Path(shutil.which(candidate, path=search_path) or candidate).absolute())
            if "Missing optional dependency @openai/codex-" in result.stderr:
                failure = "CLI_PLATFORM_DEPENDENCY_MISSING"
            elif failure != "CLI_PLATFORM_DEPENDENCY_MISSING":
                failure = "CLI_UNAVAILABLE"
        except subprocess.TimeoutExpired:
            if deadline is not None and time.monotonic() >= deadline:
                raise
            if failure != "CLI_PLATFORM_DEPENDENCY_MISSING":
                failure = "CLI_UNAVAILABLE"
            continue
        except FileNotFoundError:
            continue
        except OSError:
            if failure != "CLI_PLATFORM_DEPENDENCY_MISSING":
                failure = "CLI_UNAVAILABLE"
    raise CodexCLIError(failure)


# The model provider an API-key Codex session uses (see authentication_overrides).
API_KEY_PROVIDER = "matharcs_openai_api_key"


class WorkBackend:
    """Isolated Codex CLI account, environment and authentication shared by Codex transports."""

    # Codex turns run through `codex app-server` (providers/app_server.py); its help must list this.
    help_command = ("app-server",)
    required_flags = ("--listen",)

    def __init__(self, config: BackendConfig, root: Path | None = None):
        self.config = config
        self.identity = CodexIdentity(
            root or Path.cwd(), profile=config.codex_identity, auth=config.codex_auth,
            excluded_env={config.codex_api_key_env, config.chat.api_key_env},
        )
        self.executable: str | None = None
        self.help_text = ""

    def capabilities(self):
        return {"automatic": True, "usage": "reported by Codex",
                "billing": "OpenAI API" if self.config.codex_auth == "api_key" else "ChatGPT subscription"}

    def check(self, timeout: float = 30) -> dict:
        deadline = time.monotonic() + timeout
        self.executable = None
        self.identity.prepare()
        if self.config.codex_auth == "api_key":
            self.api_key()  # Validate availability without sending it to version/help probes.
        environment = self.identity.environment()
        executable = resolve_codex(self.config.codex_command, deadline, env=environment)

        def remaining_timeout():
            available = min(10, deadline - time.monotonic())
            if available <= 0:
                raise subprocess.TimeoutExpired("Codex setup", timeout)
            return available

        if self.config.codex_auth == "chatgpt":
            result = subprocess.run(
                [executable, *self.identity.overrides(), "login", "status"],
                text=True,
                capture_output=True,
                timeout=remaining_timeout(),
                env=environment,
            )
            status = (result.stdout + result.stderr).strip()
            if result.returncode != 0 or "chatgpt" not in status.lower():
                raise ValueError(not_signed_in(self.config.codex_identity))
        result = subprocess.run(
            [executable, *self.help_command, "--help"],
            text=True,
            capture_output=True,
            timeout=remaining_timeout(),
            env=environment,
        )
        self.help_text = result.stdout
        for flag in self.required_flags:
            if flag not in self.help_text:
                raise ValueError(f"Codex CLI is too old: missing {flag}; update the official CLI")
        self.executable = executable
        return {"available": True, "executable": self.executable,
                "authentication": "API key" if self.config.codex_auth == "api_key" else "ChatGPT"}

    def api_key(self) -> str:
        """Read only the explicitly selected variable; never discover or store credentials."""
        value = os.environ.get(self.config.codex_api_key_env)
        if not value or not value.strip() or any(ord(char) < 32 for char in value):
            raise ValueError(
                f"Codex API requires a valid key in {self.config.codex_api_key_env}; "
                "ChatGPT login is not an API-key fallback"
            )
        return value

    def environment(self) -> dict:
        environment = self.identity.environment()
        if self.config.codex_auth == "api_key":
            # Official exec input, set on this child only. Never run `codex login`
            # with the value or put it in command-line/configuration artifacts.
            environment["CODEX_API_KEY"] = self.api_key()
        return environment

    def authentication_overrides(self) -> list[str]:
        credentials = sorted({
            "CODEX_API_KEY", "OPENAI_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_AUTH_TOKEN",
            self.config.codex_api_key_env, self.config.chat.api_key_env,
            *self.identity.credential_env_names(),
        })
        settings = {
            "forced_login_method": "api" if self.config.codex_auth == "api_key" else "chatgpt",
            "model_provider": "openai",
        }
        if self.config.codex_auth == "api_key":
            # The built-in provider authenticates only from a stored login; `CODEX_API_KEY` is
            # read by `codex exec` alone, so an app-server turn would send no key. A provider of
            # MathARCS's own reads it from this child's environment: never stored, never an
            # argument. Every field is set, so no configuration layer can redirect it.
            settings["model_provider"] = API_KEY_PROVIDER
            for field, value in {
                "name": "OpenAI (API key)", "base_url": "https://api.openai.com/v1",
                "wire_api": "responses", "env_key": "CODEX_API_KEY", "requires_openai_auth": False,
            }.items():
                settings[f"model_providers.{API_KEY_PROVIDER}.{field}"] = value
        result = [item for key, value in settings.items() for item in ("-c", f"{key}={json.dumps(value)}")]
        # Codex applies `set` after `exclude`, and its layered TOML merge does not
        # clear existing entries with set={}. Blank these specific entries so a
        # profile cannot restore a credential. Preserve its other environment
        # settings, including exclusions for additional user-managed secrets.
        for name in credentials:
            result.extend(["-c", f'shell_environment_policy.set.{name}=""'])
        return result


def not_signed_in(namespace: str | None) -> str:
    """Why a ChatGPT route cannot run yet, and how to sign it in. Never the normal Codex login."""
    if namespace is None:
        return ("This agent or task uses the workspace's original login (.matharcs/codex-home), which "
                "is not signed in with ChatGPT. Add an agent with codex_identity: default (`matharcs "
                "agents add <id> --account default`) if none uses it, and sign that agent in; your "
                "normal Codex CLI / IDE login is separate.")
    if namespace == "default":
        # Pinned by an earlier version under that literal name; `default` now names the original login.
        return ("This task uses the login in .matharcs/codex-accounts/default, which is not signed in "
                "with ChatGPT; an earlier version kept it under that name, and no pool agent can sign "
                "it in again. Start a new task with a signed-in agent; your normal Codex CLI / IDE "
                "login is separate.")
    return ("This agent is not signed in with ChatGPT in the workspace's isolated account storage. "
            "Sign it in on the Agent pool page or with `matharcs agents login <agent-id>`; your normal "
            "Codex CLI / IDE login is separate.")
