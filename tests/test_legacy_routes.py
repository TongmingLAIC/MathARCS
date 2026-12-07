"""What MathARCS 0.2 saved while it had a built-in `default` agent.

Literal copies, recorded before that agent was removed and never rebuilt from current code: a
saved run keeps its routes, route digests and Codex logins whatever the pool becomes.
"""

import json

from matharcs.config import AgentSlot, BackendConfig, Config
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.pool import AgentRosterStore
from matharcs.solve.routes import route_fingerprint

# The built-in agent's Codex ChatGPT route, pinned with no namespace (the workspace login),
# from a config.yaml backend with a few non-default settings.
ROUTE = {
    "mode": "codex", "provider": None,
    "chat": {
        "api_key_env": "OPENAI_API_KEY", "base_url": "https://api.openai.com/v1",
        "reasoning_mode": None, "poll_interval_seconds": 1.0, "request_timeout_seconds": 30.0,
        "tools": [
            {"type": "web_search"}, {"type": "code_interpreter", "container": {"type": "auto"}},
        ],
    },
    "codex_command": "codex", "model": "gpt-6-astra", "reasoning_effort": "high",
    "codex_profile": None, "codex_identity": None, "codex_auth": "chatgpt",
    "codex_api_key_env": "OPENAI_API_KEY", "native_turn_timeout_seconds": 3600.0,
    "native_web_search": "live", "native_network_access": True, "native_multi_agent": False,
    "native_memories": None, "native_max_log_bytes": 100000000,
}
# route_fingerprint(ROUTE), recorded before the default-agent change; must never change.
# Attempts store it as route_sha256, and resume refuses a route whose digest differs.
ROUTE_SHA256 = "8a8466722fb442d514a489e78a38545fae3e9404d74dec96ba55832eefab3a4a"

TEAM = {
    "agents": None, "supervisor": None, "max_groups": None, "supervisor_timeout_seconds": 600.0,
    "board_review_interval_seconds": 300.0, "adaptive_coordination": False,
    "parallel_agents": None, "agent_slots": [], "supervisor_backend": None,
}
FIND = {
    "agent": None, "fetch_sources": True, "max_sources": 12, "source_timeout_seconds": 60.0,
    "context_max_files": 300, "context_max_file_bytes": 8000000,
    "context_max_total_bytes": 32000000, "chat_context_max_bytes": 256000,
}
SETTINGS = {
    "agents": [], "model_providers": {},
    "formalize": {**TEAM, "lean": {
        "required": True, "command": "lean", "library_paths": [], "timeout_seconds": 600.0,
        "memory_mb": 8192, "address_space_mb": 32768, "max_object_mb": 64,
        "max_total_object_mb": 960,
    }},
    "organize": {"agent": None},
    "budget": {
        "max_wall_time_minutes": 180.0, "solve_until_budget_exhausted": False,
        "max_iterations": 50, "max_input_tokens": None, "max_output_tokens": None,
        "allow_api_billing": True,
    },
    "resources": {
        "max_concurrent_runs": 1, "max_concurrent_formal": 1, "memory_soft_limit_mb": None,
        "min_available_memory_mb": 256, "sample_interval_seconds": 2.0,
    },
    "tools": {
        "timeout_seconds": 15.0, "memory_mb": 512, "max_output_chars": 20000,
        "web_timeout_seconds": 15.0, "web_interval_seconds": 3.0, "max_download_bytes": 2000000,
    },
}
# `solve --agents default,default --supervisor default`: two seats and a dedicated supervisor.
SOLVE_RUN = {**SETTINGS, "backend": ROUTE, "find": FIND, "solve": {
    **TEAM, "agents": ["default", "default"], "supervisor": "default", "parallel_agents": 2,
    "agent_slots": [
        {"id": "default", "label": "default", "agent": "default", "backend": ROUTE},
        {"id": "default-2", "label": "default #2", "agent": "default", "backend": ROUTE},
    ],
    "supervisor_backend": ROUTE,
}}
# A Find task on the built-in agent.
FIND_RUN = {**SETTINGS, "backend": ROUTE, "solve": TEAM, "find": {**FIND, "agent": "default"}}


def test_saved_runs_keep_their_routes_digests_and_login(tmp_path):
    root = tmp_path.resolve()
    solve, find = Config.model_validate(SOLVE_RUN), Config.model_validate(FIND_RUN)
    team = solve.solve
    assert [(seat.id, seat.agent) for seat in team.agent_slots] == [
        ("default", "default"), ("default-2", "default")]
    assert (team.agents, team.supervisor, find.find.agent) == (
        ["default", "default"], "default", "default")
    pinned = [seat.backend for seat in team.agent_slots] + [team.supervisor_backend]
    assert [route_fingerprint(route) for route in pinned] == [ROUTE_SHA256] * 3
    for route in (*pinned, solve.backend, find.backend):
        assert NativeWorkBackend(route, root).identity.home == root / ".matharcs" / "codex-home"
    # The same route billed to an API key keeps its separate login directory.
    api_key = BackendConfig.model_validate({**ROUTE, "codex_auth": "api_key"})
    assert NativeWorkBackend(api_key, root).identity.home == root / ".matharcs" / "codex-api-home"


def test_a_saved_route_naming_default_keeps_its_own_directory(tmp_path):
    # A 0.1 inline seat named `default` pinned its own namespace: the literal "default".
    seat = AgentSlot.model_validate({
        "id": "default", "label": None, "agent": None,
        "backend": {**ROUTE, "codex_identity": "default"},
    })
    root = tmp_path.resolve()
    assert NativeWorkBackend(seat.backend, root).identity.home == (
        root / ".matharcs" / "codex-accounts" / "default")


def test_agents_json_written_by_0_2_still_loads(tmp_path):
    # Every 0.2 save wrote the `default` key: null unless the built-in agent was edited.
    roster = {"agents": [
        {"id": "alpha", "label": None, "backend": {**ROUTE, "codex_identity": "alpha"}},
        {"id": "beta", "label": "Beta", "backend": {**ROUTE, "codex_identity": "beta"}},
    ], "default": None}
    (tmp_path / ".matharcs").mkdir()
    (tmp_path / ".matharcs" / "agents.json").write_text(json.dumps(roster, indent=2))
    assert [agent.id for agent in AgentRosterStore(tmp_path).load().agents] == ["alpha", "beta"]
