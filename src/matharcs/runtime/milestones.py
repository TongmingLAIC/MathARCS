"""Transport-independent parsing and validation of research milestones."""

import json
import re
from pathlib import Path

from matharcs.models import NativeCheckpoint, Phase, Run
from matharcs.storage.core import safe_path

MAX_MILESTONE_BYTES = 2_000_000
# The one outcome each workflow may register, besides progress and stop.
OUTCOME = {Phase.FIND: "selection", Phase.SOLVE: "candidate",
           Phase.FORMALIZE: "formalization", Phase.ORGANIZE: "organization"}


def validate_milestone(run: Run, data: dict) -> NativeCheckpoint:
    value = NativeCheckpoint.model_validate(data)
    if (value.run_id, value.task_id) != (run.id, run.task_id):
        raise ValueError("Stale milestone: run_id and task_id must match the current turn")
    allowed = {"progress", "stop", OUTCOME[run.phase]}
    if value.kind not in allowed:
        raise ValueError(
            f"A {run.phase.value} turn registers one of: {', '.join(sorted(allowed))}"
        )
    if run.phase != Phase.FIND:
        if value.problem and (not run.problem or value.problem.statement != run.problem.statement):
            raise ValueError("The registered problem statement must not be changed")
        if value.kind in {"candidate", "formalization"} and not run.problem:
            raise ValueError("A precise problem must be registered before submitting a result")
    return value


def answer_milestone(run: Run, text: str):
    blocks = re.findall(r"(?ms)^```matharcs(?:[ \t][^\n]*)?\n(.*?)^```\s*$", text)
    if len(blocks) > 1:
        raise ValueError("Use at most one matharcs milestone block")
    if blocks and len(blocks[0].encode()) > MAX_MILESTONE_BYTES:
        raise ValueError("Milestone exceeds 2 MB; keep detailed experiments in files")
    return (
        validate_milestone(run, json.loads(blocks[0])).model_dump(mode="json") if blocks else None
    )


def read_milestone(run: Run, workspace: Path, answer: str) -> dict | None:
    """Prefer the Codex submission; accept an explicit answer block if no file was written."""
    if run.mode == "codex":
        path = safe_path(workspace, f"submissions/{run.task_id}.json")
        if path.exists():
            if path.stat().st_size > MAX_MILESTONE_BYTES:
                raise ValueError("Milestone exceeds 2 MB; keep detailed experiments in files")
            # An invalid existing file is an error, not permission to choose a conflicting answer.
            return validate_milestone(run, json.loads(path.read_text())).model_dump(mode="json")
    milestone = answer_milestone(run, answer)
    if milestone is None:
        raise ValueError(
            "Missing milestone. Your answer and files are preserved. Register the existing "
            "result with the current run_id and task_id; do not repeat completed research"
        )
    return milestone
