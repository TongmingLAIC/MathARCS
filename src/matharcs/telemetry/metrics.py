"""Observable facts of one experiment, for comparing team configurations.

These are counts and timings of what happened. They are not a score of mathematical
ability, and no number here establishes correctness or novelty.
"""

from collections import Counter

from matharcs.models import Run


def _tally():
    # Time and tokens are summed over the returns that reported them. The counters beside
    # them say how many did, so a missing measurement is never read as zero.
    return {"returns": 0, "completed": 0, "handoff_errors": 0,
            "timed_returns": 0, "invocation_seconds": None,
            "input_tokens": 0, "output_tokens": 0, "unmeasured_returns": 0, "milestones": {}}


def _add(entry, tally):
    tally["returns"] += 1
    if entry.get("status") == "COMPLETED":
        tally["completed"] += 1
        kind = (entry.get("milestone") or {}).get("kind")
        if kind:
            tally["milestones"][kind] = tally["milestones"].get(kind, 0) + 1
        elif entry.get("role") != "supervision":
            tally["handoff_errors"] += 1
    seconds = entry.get("invocation_seconds")
    if seconds is not None:
        tally["timed_returns"] += 1
        tally["invocation_seconds"] = round((tally["invocation_seconds"] or 0) + seconds, 3)
    usage = entry.get("usage") or {}
    if isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int):
        tally["input_tokens"] += usage["input_tokens"]
        tally["output_tokens"] += usage["output_tokens"]
    else:
        tally["unmeasured_returns"] += 1


def candidate_authors(run: Run) -> dict:
    """Which seat and group submitted each candidate, from the recorded signals."""
    team = run.native.solve_team
    authors = {}
    for signal in team.campaign.signals:
        if signal.get("candidate_id"):
            worker = team.workers.get(signal["worker_id"])
            authors.setdefault(signal["candidate_id"], {
                "seat": (worker.slot_id if worker else None) or signal["worker_id"],
                "group": signal["group"],
            })
    return authors


def run_metrics(run: Run) -> dict:
    stages, agents = {}, {}
    for entry in run.native.history:
        _add(entry, stages.setdefault(entry.get("phase") or "UNKNOWN", _tally()))
        who = entry.get("worker_id") or entry.get("role") or "assistant"
        agent = agents.setdefault(who, {**_tally(), "role": entry.get("role"),
                                        "seat": entry.get("slot_id"), "model": entry.get("model"),
                                        "mode": entry.get("mode")})
        _add(entry, agent)
    campaign = run.native.solve_team.campaign
    checks = Counter(
        (candidate.formal.receipt or {}).get("status", "NOT_RUN")
        for candidate in run.candidates if candidate.formal
    )
    return {
        "schema_version": 2,
        "workflow": run.workflow.value,
        "state": run.state.value,
        "outcome": run.outcome or run.stop_reason,
        "elapsed_seconds": round(run.elapsed_seconds, 1),
        "model_calls": run.iteration,
        "stages": stages,
        "agents": agents,
        "candidates": len(run.candidates),
        "candidate_levels": dict(Counter(c.level.value for c in run.candidates)),
        "accepted_candidate_id": campaign.accepted_candidate_id,
        "candidate_authors": candidate_authors(run),
        "supervisor_reviews": dict(Counter(r["verdict"] for r in campaign.candidate_reviews)),
        "lean_checks": dict(checks),
        "usage": run.usage.model_dump(mode="json"),
        "supervisor_usage": run.native.solve_team.supervisor_usage.model_dump(mode="json"),
        "scope": (
            "Recorded returns, client invocation time and reported tokens only. Missing "
            "measurements are unknown. Supervisor reviews are model opinions; only a passing "
            "Lean check is a machine fact, and it concerns the formal statement alone."
        ),
    }
