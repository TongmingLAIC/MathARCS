"""What a formalizer is told about the controller's check of its own last submission."""

from __future__ import annotations

from matharcs.storage.core import safe_path

LOG_TAIL = 6000


def describe(store, run_id: str, receipt: dict | None) -> dict | None:
    """Status, the failing step's compiler output and what the kernel actually proved."""
    if not receipt:
        return None
    result = {
        "status": receipt.get("status"), "reason": receipt.get("reason"),
        "lean_version": receipt.get("lean_version"),
        "declarations": receipt.get("declarations") or [],
        "source_scan": receipt.get("source_scan"),
        "accepted_axioms": ["propext", "Classical.choice", "Quot.sound"],
    }
    failing = next((step for step in receipt.get("steps", []) if step.get("status") != "OK"), None)
    artifact = receipt.get("artifact")
    if failing and artifact:
        try:
            log = safe_path(store.run_dir(run_id), artifact).parent / failing["log"]
            text = log.read_text(errors="replace")
            result["failing_step"] = {
                "argv": failing.get("argv"), "status": failing.get("status"),
                "output_tail": text[-LOG_TAIL:], "output_truncated": len(text) > LOG_TAIL,
            }
        except (OSError, ValueError, KeyError):
            result["failing_step"] = {"argv": failing.get("argv"), "status": failing.get("status")}
    return result


def latest(store, run, worker_id: str) -> dict | None:
    signals = run.native.solve_team.campaign.signals
    candidates = {candidate.id: candidate for candidate in run.candidates}
    for signal in reversed(signals):
        candidate = candidates.get(signal.get("candidate_id"))
        if signal["worker_id"] == worker_id and candidate is not None and candidate.formal:
            value = describe(store, run.id, candidate.formal.receipt)
            if value is not None:
                value["candidate_id"] = candidate.id
                value["files"] = [item.path for item in candidate.formal.files]
            return value
    return None
