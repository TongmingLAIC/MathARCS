"""Freeze the Lean files a formalizer submits, so the checked bytes are the reviewed bytes."""

from __future__ import annotations

from pathlib import Path

from matharcs.models import FormalFile, FormalizationInput, FormalSubmission, digest
from matharcs.storage.artifacts import read_confined

MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 2_000_000


def capture(workspace: Path, value: FormalizationInput) -> FormalSubmission:
    """Read each listed file once through directory descriptors; never follow links."""
    root = value.module_root.strip("/")
    files, total = [], 0
    for relative in value.files:
        relative = relative.strip().removeprefix("./")
        if relative in {item.path for item in files}:
            raise ValueError(f"List each Lean file once: {relative[:200]}")
        if not relative.endswith(".lean"):
            raise ValueError(f"Only .lean sources can be submitted for checking: {relative[:200]}")
        if root and not relative.startswith(root + "/"):
            raise ValueError("Every submitted file must be inside module_root")
        try:
            data = read_confined(workspace, relative, MAX_FILE_BYTES)
        except OSError as error:
            raise ValueError(f"Submitted Lean file is missing or unreadable: {relative[:200]}") from error
        try:
            content = data.decode("utf-8")
        except UnicodeError as error:
            raise ValueError(f"Submitted Lean file is not UTF-8 text: {relative[:200]}") from error
        if "\0" in content:
            raise ValueError(f"Submitted Lean file is not a text file: {relative[:200]}")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ValueError("Submit at most 2 MB of Lean sources; exclude generated files and dependencies")
        files.append(FormalFile(path=relative, size=len(data), sha256=digest(content), content=content))
    return FormalSubmission(
        statement=value.statement, files=files, module_root=root,
        declarations=value.declarations, alignment=value.alignment, notes=value.notes,
    )


def write_snapshot(directory: Path, submission: FormalSubmission) -> None:
    """Keep a browsable copy of the frozen sources next to the attempt that produced them."""
    from matharcs.storage.artifacts import write_confined

    directory.mkdir(parents=True, exist_ok=True)
    for item in submission.files:
        write_confined(directory, item.path, item.content.encode("utf-8"))
