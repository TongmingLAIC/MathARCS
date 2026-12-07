import os
import shutil

import pytest
from agents import pooled

from matharcs.config import Config
from matharcs.providers.credentials import AUTH_ENV_NAMES
from matharcs.storage.core import Store

# Scripted Codex stand-ins import the app-server bridge (fake_app_server.py) from here.
os.environ["MATHARCS_TESTS_DIR"] = os.path.dirname(os.path.abspath(__file__))

# It answers the version check: the lookup skips a broken `codex` on PATH and would go on to
# an installed one further along, so the guard must look working and fail every real use.
GUARD = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "codex-cli 0.0.0 (MathARCS test guard)"; exit 0; fi
echo "A test tried to start the real Codex CLI. Script the agent instead (tests/agents.py)." >&2
exit 97
"""


@pytest.fixture(scope="session")
def real_path():
    return os.environ.get("PATH", "")


@pytest.fixture(scope="session")
def codex_guard(tmp_path_factory):
    directory = tmp_path_factory.mktemp("no-real-codex")
    (directory / "codex").write_text(GUARD)
    (directory / "codex").chmod(0o755)
    return directory


@pytest.fixture(autouse=True)
def no_real_agents(monkeypatch, real_path, codex_guard):
    """No test can reach a model, and none starts the installed Codex CLI by accident.

    Agents are scripted, and every workspace is a temporary directory with its own empty
    Codex login. A key inherited from the shell would be the one way left to bill anything,
    so none is inherited: a test that needs a key sets a synthetic one. And `codex` on PATH
    is a stand-in that fails, so a forgotten stub is an error instead of a real process.
    """
    for name in AUTH_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", f"{codex_guard}{os.pathsep}{real_path}")


@pytest.fixture
def installed_codex(monkeypatch, real_path):
    """The deliberate exception: a test that inspects the installed CLI offline, if there is one."""
    monkeypatch.setenv("PATH", real_path)
    return shutil.which("codex", path=real_path)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


@pytest.fixture
def config():
    value = Config()
    value.budget.max_wall_time_minutes = 1
    value.budget.max_iterations = 10
    # Unit tests script the agents and the Lean check; no machine has to provide Lean.
    value.formalize.lean.required = False
    # A workspace's tasks draw from its pool: here one agent, `agent`, on this route.
    return pooled(value)
