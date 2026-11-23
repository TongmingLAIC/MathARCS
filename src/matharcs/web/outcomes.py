"""A bounded, read-only statement of what a run established, one evidence rung at a time."""

from __future__ import annotations

from matharcs.formalize import lean
from matharcs.models import Level, Run, Workflow

CLAIM_LIMIT = 800


def _obligations(items: list[str]) -> dict:
    return {
        "remaining_obligations": [item[:300] for item in items[:10]],
        "remaining_obligations_count": len(items),
    }


def _check(candidate) -> dict | None:
    if candidate.formal is None:
        return None
    receipt = candidate.formal.receipt or {}
    return {
        "status": receipt.get("status", "NOT_RUN"), "reason": receipt.get("reason"),
        "passed": lean.kernel_checked(candidate.formal), "lean_version": receipt.get("lean_version"),
        "declarations": [{"name": d.get("name"), "type": (d.get("type") or "")[:4000],
                          "axioms": d.get("axioms", [])} for d in receipt.get("declarations", [])],
        "placeholders": len((receipt.get("source_scan") or {}).get("placeholders", [])),
    }


def research_outcome(run: Run) -> dict:
    """The accepted version if there is one, otherwise the latest; never an inferred verdict."""
    campaign = run.native.solve_team.campaign
    result = {"workflow": run.workflow.value, "headline": run.stop_reason, "candidate": None,
              "accepted": False, "ladder": []}
    if run.workflow == Workflow.FIND:
        result["shortlist"] = len(run.shortlist)
        return result
    if run.workflow == Workflow.ORGANIZE:
        result["manuscript"] = run.organization_report is not None
        return result
    candidate = next((c for c in run.candidates if c.id == campaign.accepted_candidate_id), None)
    accepted = candidate is not None
    candidate = candidate or (run.candidates[-1] if run.candidates else None)
    review = None
    if candidate is not None:
        review = next((r for r in reversed(campaign.candidate_reviews)
                       if r["candidate_id"] == candidate.id), None)
        result["candidate"] = {
            "id": candidate.id, "level": candidate.level.value, "scope": candidate.scope,
            "claim": candidate.claim[:CLAIM_LIMIT], "claim_truncated": len(candidate.claim) > CLAIM_LIMIT,
            "kind": "formal" if candidate.formal else "informal", "check": _check(candidate),
            "review": None if review is None else {
                "verdict": review["verdict"], "coverage": review["original_problem_coverage"]},
            **_obligations(candidate.remaining_obligations),
        }
        result["accepted"] = accepted
    if run.workflow == Workflow.FORMALIZE:
        checked = candidate is not None and candidate.level == Level.KERNEL_CHECKED
        result["ladder"] = [
            {"step": "submitted", "reached": candidate is not None},
            {"step": "kernel_checked", "reached": checked},
            {"step": "statement_reviewed", "reached": accepted},
            # Always open: only a person can confirm what the Lean statement means.
            {"step": "human_confirmed", "reached": False},
        ]
    else:
        result["ladder"] = [
            {"step": "claimed", "reached": candidate is not None},
            {"step": "team_accepted", "reached": accepted},
            # Reached by a separate Formalize task, never by Solve.
            {"step": "kernel_checked", "reached": False},
        ]
    return result
