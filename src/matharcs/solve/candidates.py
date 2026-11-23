"""Immutable candidate versions: informal proofs and frozen Lean formalizations."""

from matharcs.formalize.lean import integrity_error
from matharcs.models import Candidate, CandidateInput, FormalSubmission, Run, digest, uid
from matharcs.storage.core import Store, atomic_write, json_text, safe_path

# What a reviewer or a later stage receives: content to assess, never an earlier verdict.
CONTENT_FIELDS = set(CandidateInput.model_fields) | {"id", "sha256"}


def candidate_view(candidate: Candidate) -> dict:
    """The submitted content, without the level other agents assigned to it."""
    view = candidate.model_dump(mode="json", include=CONTENT_FIELDS)
    if candidate.formal is not None:
        formal = candidate.formal
        view["formal"] = {
            "statement": formal.statement, "module_root": formal.module_root,
            "declarations": formal.declarations,
            "alignment": [item.model_dump(mode="json") for item in formal.alignment],
            "files": [{"path": f.path, "size": f.size, "sha256": f.sha256} for f in formal.files],
            "notes": formal.notes,
            # A controller-run fact about these exact bytes, not an agent opinion.
            "mechanical_check": formal.receipt,
        }
    return view


def content_hash(content: CandidateInput, formal: FormalSubmission | None = None) -> str:
    if formal is None:
        return digest(content.claim + "\n" + content.proof)
    # A formalization is identified by its statement and every submitted source byte.
    return digest(json_text({
        "claim": content.claim, "declarations": formal.declarations,
        "module_root": formal.module_root,
        "files": [[item.path, item.sha256] for item in formal.files],
    }))


class CandidateStore:
    def __init__(self, store: Store):
        self.store = store

    def path(self, run: Run, candidate: Candidate):
        return safe_path(self.store.run_dir(run.id), f"candidates/{candidate.id}.json")

    def add(self, run: Run, content: CandidateInput, formal: FormalSubmission | None = None) -> Candidate:
        candidate = Candidate(
            **content.model_dump(),
            id=uid("candidate"),
            sha256=content_hash(content, formal),
            source_iteration=run.iteration,
            formal=formal,
        )
        path = self.path(run, candidate)
        if path.exists():
            raise ValueError("Candidate versions are immutable")
        atomic_write(path, json_text(candidate))
        run.candidates.append(candidate)
        return candidate

    def check(self, run: Run, candidate: Candidate | None = None) -> Candidate:
        """Refuse to hand on a candidate whose saved bytes no longer match its checkpoint."""
        candidate = candidate or run.candidates[-1]
        original = Candidate.model_validate_json(self.path(run, candidate).read_text())
        immutable = set(CandidateInput.model_fields) | {"id", "sha256", "source_iteration"}
        formal = candidate.formal.model_dump(exclude={"receipt"}) if candidate.formal else None
        saved = original.formal.model_dump(exclude={"receipt"}) if original.formal else None
        if (
            original.model_dump(include=immutable) != candidate.model_dump(include=immutable)
            or formal != saved
            or content_hash(candidate, candidate.formal) != candidate.sha256
            or (candidate.formal is not None and integrity_error(candidate.formal))
        ):
            raise ValueError("Candidate artifact was modified; refusing to use it")
        return candidate
