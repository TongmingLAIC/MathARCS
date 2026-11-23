"""One minimal real request through an agent's exact route.

Local readiness says that a login exists or that a key variable is set. Only the provider can
say whether it will serve that account and model, so this asks it once, with a prompt that
needs no research. It spends a few tokens of the agent's own quota and changes nothing else.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from matharcs.config import BackendConfig, Config
from matharcs.providers.base import BackendStatus
from matharcs.providers.registry import research_backend

PROMPT = "Connection check. Reply with the single word OK and do nothing else."


def probe(backend: BackendConfig, root: Path, config: Config, *, timeout: float = 120.0) -> dict:
    """Whether the provider answered, how long it took, and its own words if it refused."""
    started = time.monotonic()
    transport = research_backend(backend, root, workspace_config=config)
    with tempfile.TemporaryDirectory(prefix="matharcs-check-") as scratch:
        result = transport.invoke_native(
            PROMPT, Path(scratch) / "attempt", Path(scratch) / "workspace", timeout)
    answered = result.status == BackendStatus.COMPLETED
    return {
        "ok": answered,
        "seconds": round(time.monotonic() - started, 1),
        "model": result.runtime.get("model") or backend.model,
        "error": None if answered else (result.error or str(result.status)),
    }
