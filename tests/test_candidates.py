"""Candidate versions are immutable: informal proofs and frozen Lean formalizations alike."""

import json
import re

import pytest

from matharcs.models import (
    Candidate,
    CandidateInput,
    FormalFile,
    FormalSubmission,
    Level,
    Problem,
    Reference,
    Workflow,
    digest,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve import candidates as candidate_store
from matharcs.solve.candidates import CandidateStore, candidate_view, content_hash

MAIN = "import Lemmas\ntheorem target : True := helper\n"
LEMMAS = "theorem helper : True := True.intro\n"


def informal():
    return CandidateInput(
        claim="An exact claim",
        proof="An exact proof",
        assumptions=["n is positive"],
        references=[Reference(url="https://example.org/original")],
        scope="PARTIAL",
        remaining_obligations=["The boundary case"],
    )


def formal_submission(**changes):
    values = {
        "statement": "theorem target : True", "module_root": "formal", "declarations": ["target"],
        "files": [FormalFile(path=path, size=len(text.encode()), sha256=digest(text), content=text)
                  for path, text in (("formal/Lemmas.lean", LEMMAS), ("formal/Main.lean", MAIN))],
        "alignment": [{"facet": "CONCLUSION", "original": "True", "formal": "True",
                       "assessment": "MATCHED", "reasoning": "Identical."}],
        "notes": "Uses one helper lemma.",
        "receipt": {"status": "KERNEL_REPLAYED", "declarations": [{"name": "target", "axioms": []}]},
    } | changes
    return FormalSubmission(**values)


def formalized():
    return CandidateInput(claim="theorem target : True", proof="Lean 4 formalization.", scope="COMPLETE")


@pytest.fixture
def engine(store):
    return Orchestrator(store)


@pytest.fixture
def run(engine, config):
    problem = Problem(id="fixture", title="Fixture", statement="For every positive n, establish P(n).")
    return engine.create(config, problem, workflow=Workflow.SOLVE)


@pytest.fixture
def candidate_run(engine, run):
    engine.candidates.add(run, informal())
    return engine, run


@pytest.fixture
def formal_run(engine, run):
    engine.candidates.add(run, formalized(), formal_submission())
    return engine, run


def test_add_saves_an_identified_version_of_the_submitted_content(engine, run, store):
    run.iteration = 3
    candidate = engine.candidates.add(run, informal())
    assert isinstance(engine.candidates, CandidateStore) and run.candidates == [candidate]
    assert re.fullmatch(r"candidate-[a-f0-9]{12}", candidate.id)
    assert candidate.sha256 == digest("An exact claim\nAn exact proof") == content_hash(informal())
    assert (candidate.source_iteration, candidate.level, candidate.formal) == (3, Level.CLAIMED, None)
    assert candidate.model_dump(include=set(CandidateInput.model_fields)) == informal().model_dump()
    path = engine.candidates.path(run, candidate)
    assert path == store.run_dir(run.id) / "candidates" / f"{candidate.id}.json"
    assert Candidate.model_validate_json(path.read_text()) == candidate
    assert engine.candidates.check(run) == candidate


def test_resubmitted_content_is_a_new_version_and_never_replaces_an_earlier_one(engine, run):
    first = engine.candidates.add(run, informal())
    saved = engine.candidates.path(run, first).read_bytes()
    second = engine.candidates.add(run, informal())
    assert first.id != second.id and first.sha256 == second.sha256
    assert run.candidates == [first, second]
    assert engine.candidates.path(run, first).read_bytes() == saved
    assert engine.candidates.check(run) == second  # The latest version unless one is named.
    assert engine.candidates.check(run, first) == first


def test_an_existing_version_cannot_be_overwritten(engine, run, monkeypatch):
    monkeypatch.setattr(candidate_store, "uid", lambda prefix: "candidate-000000000000")
    first = engine.candidates.add(run, informal())
    saved = engine.candidates.path(run, first).read_bytes()
    with pytest.raises(ValueError, match="immutable"):
        engine.candidates.add(run, CandidateInput(claim="A replacement", proof="A replacement"))
    assert run.candidates == [first]
    assert engine.candidates.path(run, first).read_bytes() == saved


@pytest.mark.parametrize("identifier", ["../../outside", "../../run-000000000000/candidates/x", "nested/../../../outside"])
def test_candidate_artifacts_stay_inside_their_run(engine, run, identifier):
    candidate = Candidate(**informal().model_dump(), id=identifier, sha256="0" * 64, source_iteration=0)
    with pytest.raises(ValueError, match="inside its allowed directory"):
        engine.candidates.path(run, candidate)
    with pytest.raises(ValueError, match="inside its allowed directory"):
        engine.candidates.check(run, candidate)


@pytest.mark.parametrize(
    "changed",
    [
        {"claim": "A different claim"},
        {"proof": "A different proof"},
        {"assumptions": []},
        {"references": [{"url": "https://example.org/other"}]},
        {"scope": "COMPLETE"},
        {"remaining_obligations": []},
        {"id": "a-different-id"},
        {"source_iteration": 999},
        {"sha256": "0" * 64},
    ],
)
def test_all_immutable_candidate_fields_are_checked(candidate_run, changed):
    engine, run = candidate_run
    path = engine.candidates.path(run, run.candidates[-1])
    payload = json.loads(path.read_text())
    path.write_text(json.dumps(payload | changed))
    with pytest.raises(ValueError, match="modified"):
        engine.candidates.check(run)


def test_checkpoint_content_must_agree_with_candidate_artifact(candidate_run):
    engine, run = candidate_run
    run.candidates[-1].assumptions.clear()
    with pytest.raises(ValueError, match="modified"):
        engine.candidates.check(run)


def test_matching_edits_of_checkpoint_and_artifact_still_fail_the_content_hash(candidate_run):
    engine, run = candidate_run
    candidate = run.candidates[-1]
    candidate.proof = "A different proof"
    engine.candidates.path(run, candidate).write_text(candidate.model_dump_json())
    with pytest.raises(ValueError, match="modified"):
        engine.candidates.check(run)


@pytest.mark.parametrize("damage", ["missing", "not_json", "wrong_shape"])
def test_unreadable_artifact_is_never_accepted(candidate_run, damage):
    engine, run = candidate_run
    path = engine.candidates.path(run, run.candidates[-1])
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("not json" if damage == "not_json" else json.dumps({"claim": "An exact claim"}))
    with pytest.raises((ValueError, OSError)):
        engine.candidates.check(run)


def test_level_changes_do_not_rewrite_the_candidate_or_reach_a_reviewer(candidate_run):
    engine, run = candidate_run
    candidate = run.candidates[-1]
    path = engine.candidates.path(run, candidate)
    original = path.read_bytes()
    candidate.level = Level.TEAM_ACCEPTED
    assert engine.candidates.check(run) == candidate
    assert path.read_bytes() == original
    # What a reviewer or a later stage receives: content to assess, never an earlier verdict.
    view = candidate_view(candidate)
    assert set(view) == set(CandidateInput.model_fields) | {"id", "sha256"}
    assert "TEAM_ACCEPTED" not in json.dumps(view)
    assert view["assumptions"] == ["n is positive"]
    assert view["references"][0]["url"] == "https://example.org/original"
    assert (view["id"], view["sha256"]) == (candidate.id, candidate.sha256)


def test_informal_content_hash_identifies_claim_and_proof():
    base = content_hash(informal())
    assert base == digest("An exact claim\nAn exact proof")
    assert content_hash(informal().model_copy(update={"claim": "An exact claim."})) != base
    assert content_hash(informal().model_copy(update={"proof": "An exact proof."})) != base
    # Other submitted fields are protected by comparing the saved artifact, not by this hash.
    assert content_hash(informal().model_copy(update={"assumptions": [], "scope": "COMPLETE"})) == base


def test_formal_content_hash_covers_statement_declarations_module_root_and_every_file():
    base = content_hash(formalized(), formal_submission())
    assert re.fullmatch(r"[a-f0-9]{64}", base) and base == content_hash(formalized(), formal_submission())
    assert base != content_hash(formalized())  # Never the informal hash of the same claim.
    files = formal_submission().files

    def edited(index, **update):
        return [item.model_copy(update=update) if position == index else item
                for position, item in enumerate(files)]

    variants = {
        "statement": content_hash(formalized().model_copy(update={"claim": "theorem target : False"}),
                                  formal_submission()),
        "declarations": content_hash(formalized(), formal_submission(declarations=["target", "helper"])),
        "module root": content_hash(formalized(), formal_submission(module_root="")),
        "first file bytes": content_hash(formalized(), formal_submission(
            files=edited(0, sha256=digest(LEMMAS + "-- edited\n"), content=LEMMAS + "-- edited\n"))),
        "last file bytes": content_hash(formalized(), formal_submission(
            files=edited(1, sha256=digest(MAIN + " "), content=MAIN + " "))),
        "file path": content_hash(formalized(), formal_submission(files=edited(1, path="formal/Other.lean"))),
        "file order": content_hash(formalized(), formal_submission(files=files[::-1])),
        "dropped file": content_hash(formalized(), formal_submission(files=files[1:])),
    }
    assert base not in variants.values()
    assert len(set(variants.values())) == len(variants)
    # The controller's receipt is a fact about these bytes, not part of their identity.
    assert content_hash(formalized(), formal_submission(receipt=None)) == base


def test_formal_candidate_is_saved_with_its_frozen_sources(formal_run, store):
    engine, run = formal_run
    candidate = run.candidates[-1]
    assert candidate.sha256 == content_hash(formalized(), formal_submission())
    assert candidate.level == Level.CLAIMED  # Adding never assigns a level; the campaign does.
    saved = Candidate.model_validate_json(engine.candidates.path(run, candidate).read_text())
    assert saved == candidate
    assert [(item.path, item.content) for item in saved.formal.files] == [
        ("formal/Lemmas.lean", LEMMAS), ("formal/Main.lean", MAIN)]
    assert engine.candidates.check(run) == candidate
    view = candidate_view(candidate)
    assert view["formal"]["files"] == [
        {"path": item.path, "size": item.size, "sha256": item.sha256} for item in candidate.formal.files]
    assert view["formal"]["mechanical_check"] == candidate.formal.receipt
    assert (view["formal"]["statement"], view["formal"]["module_root"], view["formal"]["declarations"]) == (
        "theorem target : True", "formal", ["target"])
    assert "level" not in view and "KERNEL_CHECKED" not in json.dumps(view)


def _replace_file(formal, index, **update):
    formal.files = [item.model_copy(update=update) if position == index else item
                    for position, item in enumerate(formal.files)]


FORMAL_EDITS = {
    "statement": lambda formal: setattr(formal, "statement", "theorem target : False"),
    "module_root": lambda formal: setattr(formal, "module_root", ""),
    "declarations": lambda formal: setattr(formal, "declarations", ["target", "helper"]),
    "file_bytes": lambda formal: _replace_file(formal, 1, content=MAIN + "-- edited\n"),
    "file_hash": lambda formal: _replace_file(formal, 1, sha256="0" * 64),
    "file_size": lambda formal: _replace_file(formal, 0, size=1),
    "file_path": lambda formal: _replace_file(formal, 0, path="formal/Renamed.lean"),
    "file_order": lambda formal: setattr(formal, "files", formal.files[::-1]),
    "dropped_file": lambda formal: setattr(formal, "files", formal.files[1:]),
    "alignment": lambda formal: setattr(formal, "alignment", []),
    "notes": lambda formal: setattr(formal, "notes", "Rewritten notes."),
}


@pytest.mark.parametrize("target", ["checkpoint", "artifact"])
@pytest.mark.parametrize("edit", sorted(FORMAL_EDITS))
def test_every_part_of_a_frozen_formalization_is_checked(formal_run, edit, target):
    engine, run = formal_run
    candidate = run.candidates[-1]
    if target == "checkpoint":
        FORMAL_EDITS[edit](candidate.formal)
    else:
        path = engine.candidates.path(run, candidate)
        saved = Candidate.model_validate_json(path.read_text())
        FORMAL_EDITS[edit](saved.formal)
        path.write_text(saved.model_dump_json())
    with pytest.raises(ValueError, match="modified"):
        engine.candidates.check(run)


@pytest.mark.parametrize("target", ["checkpoint", "artifact"])
def test_a_formalization_cannot_be_detached_from_or_attached_to_a_candidate(formal_run, candidate_run, target):
    engine, run = formal_run
    formal, plain = run.candidates
    for candidate, replacement in ((formal, None), (plain, formal_submission())):
        if target == "checkpoint":
            original, candidate.formal = candidate.formal, replacement
        else:
            path = engine.candidates.path(run, candidate)
            original = path.read_text()
            path.write_text(candidate.model_copy(update={"formal": replacement}).model_dump_json())
        with pytest.raises(ValueError, match="modified"):
            engine.candidates.check(run, candidate)
        if target == "checkpoint":
            candidate.formal = original
        else:
            path.write_text(original)
        assert engine.candidates.check(run, candidate) == candidate


def test_check_ignores_only_the_receipt_of_a_formalization(formal_run):
    engine, run = formal_run
    candidate = run.candidates[-1]
    saved = engine.candidates.path(run, candidate).read_bytes()
    # A later controller check may replace the receipt; the frozen sources stay the same version.
    candidate.formal.receipt = {"status": "ERROR", "reason": "compile-0 did not complete successfully"}
    candidate.level = Level.KERNEL_CHECKED
    assert engine.candidates.check(run) == candidate
    candidate.formal.receipt = None
    assert engine.candidates.check(run) == candidate
    assert engine.candidates.path(run, candidate).read_bytes() == saved
    assert candidate.sha256 == content_hash(formalized(), candidate.formal)
