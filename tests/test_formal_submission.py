"""Frozen inputs of a Formalize task: the submitted Lean bytes and the informal proof it starts from."""

import hashlib
import json
import shutil

import pytest
from agents import STATEMENT, TeamBackend, pooled

from matharcs.config import Config
from matharcs.formalize import source as formal_source
from matharcs.formalize import submission as formal_submission
from matharcs.formalize.lean import submission_hash
from matharcs.formalize.submission import capture, write_snapshot
from matharcs.models import (
    CandidateInput,
    FormalizationInput,
    Problem,
    State,
    Workflow,
    digest,
    now,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.candidates import CandidateStore
from matharcs.storage.artifacts import read_confined
from matharcs.storage.core import Store, json_text

LEMMAS = "theorem helper : ∀ n : Nat, n = n := fun _ => rfl\n"
MAIN = "import Lib.Lemmas\ntheorem target : True := True.intro\n"


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "formal/Lib").mkdir(parents=True)
    (root / "formal/Lib/Lemmas.lean").write_text(LEMMAS, encoding="utf-8")
    (root / "formal/Main.lean").write_text(MAIN, encoding="utf-8")
    (root / "formal/Unlisted.lean").write_text("PRIVATE_UNLISTED_SENTINEL")
    (tmp_path / "outside.lean").write_text("PRIVATE_OUTSIDE_SENTINEL")
    return root


def formalization(files=("formal/Lib/Lemmas.lean", "formal/Main.lean"), module_root="formal", **fields):
    return FormalizationInput(statement="theorem target : True", files=list(files),
                              module_root=module_root, declarations=["target"], **fields)


def test_capture_freezes_the_listed_bytes_with_their_hashes(workspace):
    value = formalization(
        notes="Uses the helper lemma.", scope="COMPLETE",
        alignment=[{"facet": "CONCLUSION", "original": "True", "formal": "True",
                    "assessment": "MATCHED", "reasoning": "Identical."}],
    )
    frozen = capture(workspace, value)
    assert [item.path for item in frozen.files] == ["formal/Lib/Lemmas.lean", "formal/Main.lean"]
    for item in frozen.files:
        data = (workspace / item.path).read_bytes()
        assert item.content.encode("utf-8") == data
        assert (item.size, item.sha256) == (len(data), hashlib.sha256(data).hexdigest())
    assert (frozen.statement, frozen.module_root, frozen.declarations) == (
        "theorem target : True", "formal", ["target"])
    assert (frozen.alignment, frozen.notes) == (value.alignment, "Uses the helper lemma.")
    assert frozen.receipt is None  # Only the controller's check adds one.
    assert "UNLISTED_SENTINEL" not in frozen.model_dump_json()
    # A later edit of the workspace cannot reach the frozen copy; a new capture is a new submission.
    before = frozen.model_dump()
    (workspace / "formal/Main.lean").write_text(MAIN + "-- edited after submission\n")
    assert frozen.model_dump() == before
    assert submission_hash(capture(workspace, value)) != submission_hash(frozen)


def test_capture_preserves_line_endings_and_byte_order_marks(workspace):
    raw = {"formal/Crlf.lean": b"theorem a : True := by\r\n  trivial\r\n",
           "formal/Bom.lean": b"\xef\xbb\xbftheorem b : True := trivial\n"}
    for path, data in raw.items():
        (workspace / path).write_bytes(data)
    frozen = capture(workspace, formalization(files=list(raw)))
    assert [item.content.encode("utf-8") for item in frozen.files] == list(raw.values())
    assert [item.sha256 for item in frozen.files] == [hashlib.sha256(data).hexdigest() for data in raw.values()]


def test_capture_reads_each_listed_file_once_and_nothing_else(workspace, monkeypatch):
    reads = []

    def read(root, relative, limit):
        reads.append((root, relative, limit))
        return read_confined(root, relative, limit)

    monkeypatch.setattr(formal_submission, "read_confined", read)
    capture(workspace, formalization())
    assert reads == [(workspace, "formal/Lib/Lemmas.lean", 1_000_000), (workspace, "formal/Main.lean", 1_000_000)]


def test_capture_normalises_the_spelling_of_paths_and_module_root(workspace):
    frozen = capture(workspace, formalization(files=[" ./formal/Main.lean "], module_root="/formal/"))
    assert [item.path for item in frozen.files] == ["formal/Main.lean"]
    assert frozen.module_root == "formal"
    whole = capture(workspace, formalization(files=["formal/Main.lean"], module_root=""))
    assert (whole.module_root, whole.files[0].path) == ("", "formal/Main.lean")


@pytest.mark.parametrize("alias", ["./formal/Main.lean", " formal/Main.lean"])
def test_capture_refuses_one_file_listed_under_two_spellings(workspace, alias):
    with pytest.raises(ValueError):
        capture(workspace, formalization(files=["formal/Main.lean", alias]))


@pytest.mark.parametrize("files,module_root,message", [
    (["formal/notes.md"], "formal", "Only .lean sources"),
    (["formal/Main.lean.bak"], "formal", "Only .lean sources"),
    (["formal/Main.LEAN"], "formal", "Only .lean sources"),
    (["formal/Main"], "formal", "Only .lean sources"),
    (["formal/Main.lean", "formal/lakefile.toml"], "formal", "Only .lean sources"),
    (["Other.lean"], "formal", "inside module_root"),
    (["formalities/Main.lean"], "formal", "inside module_root"),
    (["formal/Main.lean", "notes/Extra.lean"], "formal", "inside module_root"),
    (["formal/Missing.lean"], "formal", "missing or unreadable"),
    (["formal/Lib.lean"], "formal", "missing or unreadable"),  # A directory.
    (["../outside.lean"], "", "without traversal"),
    (["formal/../../outside.lean"], "formal", "without traversal"),
    (["formal/./Main.lean"], "formal", "without traversal"),
    (["formal//Main.lean"], "formal", "without traversal"),
    (["formal\\Main.lean"], "", "without traversal"),
])
def test_capture_refuses_paths_that_are_not_lean_sources_inside_the_module_root(
    workspace, files, module_root, message,
):
    for name in ("notes.md", "Main.lean.bak", "Main.LEAN", "Main", "lakefile.toml"):
        (workspace / "formal" / name).write_text(MAIN)
    (workspace / "formal/Lib.lean").mkdir()
    (workspace / "notes").mkdir()
    (workspace / "notes/Extra.lean").write_text(MAIN)
    (workspace / "Other.lean").write_text(MAIN)
    (workspace / "formalities").mkdir()
    (workspace / "formalities/Main.lean").write_text(MAIN)
    with pytest.raises(ValueError, match=message):
        capture(workspace, formalization(files=files, module_root=module_root))


def test_capture_refuses_an_absolute_path(workspace, tmp_path):
    with pytest.raises(ValueError, match="without traversal"):
        capture(workspace, formalization(files=[str(tmp_path / "outside.lean")], module_root=""))


@pytest.mark.parametrize("kind,message", [
    ("file_to_outside", "missing or unreadable"), ("file_to_listed_source", "missing or unreadable"),
    ("directory", "missing or unreadable"), ("module_root", "missing or unreadable"),
    ("hardlink", "regular, unlinked"),
])
def test_capture_never_follows_links(workspace, tmp_path, kind, message):
    files, module_root = ["formal/Link.lean"], "formal"
    if kind == "file_to_outside":
        (workspace / "formal/Link.lean").symlink_to(tmp_path / "outside.lean")
    elif kind == "file_to_listed_source":
        (workspace / "formal/Link.lean").symlink_to(workspace / "formal/Main.lean")
    elif kind == "directory":
        (workspace / "formal/Linked").symlink_to(workspace / "formal/Lib", target_is_directory=True)
        files = ["formal/Linked/Lemmas.lean"]
    elif kind == "module_root":
        (workspace / "alias").symlink_to(workspace / "formal", target_is_directory=True)
        files, module_root = ["alias/Main.lean"], "alias"
    else:
        (workspace / "formal/Link.lean").hardlink_to(tmp_path / "outside.lean")
    with pytest.raises(ValueError, match=message) as error:
        capture(workspace, formalization(files=files, module_root=module_root))
    assert "SENTINEL" not in str(error.value)


@pytest.mark.parametrize("data,message", [
    (b"theorem t : True := trivial \xff\xfe\n", "not UTF-8 text"),
    (b"theorem t : True := trivial\n\0", "not a text file"),
    ("theorem t : True := trivial\n".encode("utf-16"), "not UTF-8 text"),
])
def test_capture_refuses_sources_that_are_not_utf8_text(workspace, data, message):
    (workspace / "formal/Binary.lean").write_bytes(data)
    with pytest.raises(ValueError, match=message):
        capture(workspace, formalization(files=["formal/Main.lean", "formal/Binary.lean"]))


def test_capture_bounds_each_file_and_the_whole_submission(workspace):
    megabyte = b"-" * 1_000_000
    for name in ("A", "B"):
        (workspace / f"formal/{name}.lean").write_bytes(megabyte)
    (workspace / "formal/C.lean").write_bytes(b"-")
    (workspace / "formal/Big.lean").write_bytes(megabyte + b"-")
    frozen = capture(workspace, formalization(files=["formal/A.lean", "formal/B.lean"]))
    assert sum(item.size for item in frozen.files) == 2_000_000  # Exactly at the limit.
    with pytest.raises(ValueError, match="at most 2 MB"):
        capture(workspace, formalization(files=["formal/A.lean", "formal/B.lean", "formal/C.lean"]))
    with pytest.raises(ValueError, match="size limit"):
        capture(workspace, formalization(files=["formal/Big.lean"]))


@pytest.mark.parametrize("fields", [
    {"files": []}, {"files": [f"formal/M{number}.lean" for number in range(21)]},
    {"declarations": []}, {"declarations": [f"t{number}" for number in range(31)]},
    {"statement": ""},
])
def test_a_formalization_names_a_bounded_nonempty_set_of_files_and_declarations(fields):
    values = {"statement": "theorem target : True", "files": ["formal/Main.lean"],
              "declarations": ["target"]} | fields
    with pytest.raises(ValueError):
        FormalizationInput(**values)


def test_snapshot_copy_holds_the_frozen_bytes_not_later_workspace_edits(workspace, tmp_path):
    frozen = capture(workspace, formalization())
    (workspace / "formal/Main.lean").write_text("-- replaced after submission\n")
    target = tmp_path / "attempt" / "formal-snapshot"
    write_snapshot(target, frozen)
    assert (target / "formal/Main.lean").read_bytes() == MAIN.encode()
    assert (target / "formal/Lib/Lemmas.lean").read_bytes() == LEMMAS.encode("utf-8")
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*.lean")) == [
        "formal/Lib/Lemmas.lean", "formal/Main.lean"]


# The informal proof a Formalize task starts from.

def scripted_config(iterations=10):
    config = Config()
    config.budget.max_wall_time_minutes = 1
    config.budget.max_iterations = iterations
    config.formalize.lean.required = False
    return pooled(config)


def problem():
    return Problem(id="identity", title="Identity", statement=STATEMENT)


def scripted_solve(root, config, **options):
    store = Store(root)
    engine = Orchestrator(store, TeamBackend(**options))
    run = engine.drive(engine.create(config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    return root, run.id


@pytest.fixture(scope="module")
def accepted_template(tmp_path_factory):
    """One scripted Solve whose supervisor accepted the proof; tests work on private copies."""
    return scripted_solve(tmp_path_factory.mktemp("accepted"), scripted_config())


@pytest.fixture(scope="module")
def partial_template(tmp_path_factory):
    """One scripted Solve that ended with two partial versions and no acceptance."""
    return scripted_solve(tmp_path_factory.mktemp("partial"), scripted_config(6), complete=False)


def reopen(template, copy):
    root, run_id = template
    shutil.copytree(root, copy)
    store = Store(copy)
    return store, store.load(run_id)


@pytest.fixture
def accepted(accepted_template, tmp_path):
    return reopen(accepted_template, tmp_path / "accepted")


@pytest.fixture
def partial(partial_template, tmp_path):
    return reopen(partial_template, tmp_path / "partial")


def test_from_run_freezes_the_accepted_candidate_not_a_later_one(accepted):
    store, run = accepted
    chosen = next(c for c in run.candidates if c.id == run.native.solve_team.campaign.accepted_candidate_id)
    later = CandidateStore(store).add(run, CandidateInput(claim=STATEMENT, proof="A later unreviewed variant."))
    store.save(run, "fixture_later_candidate")
    frozen = formal_source.from_run(store, run)
    assert frozen.candidate_id == chosen.id != later.id == run.candidates[-1].id
    assert (frozen.source_run_id, frozen.source_level) == (run.id, "TEAM_ACCEPTED")
    assert (frozen.claim, frozen.proof) == (chosen.claim, chosen.proof)
    assert frozen.candidate_sha256 == chosen.sha256 == digest(chosen.claim + "\n" + chosen.proof)
    assert (frozen.assumptions, frozen.remaining_obligations) == (chosen.assumptions, [])
    assert frozen.summary == (store.run_dir(run.id) / "solve/summary.md").read_text()
    assert "accepted a complete proof" in frozen.summary


def test_from_run_falls_back_to_the_latest_informal_candidate(partial):
    store, run = partial
    assert run.native.solve_team.campaign.accepted_candidate_id is None and len(run.candidates) == 2
    frozen = formal_source.from_run(store, run)
    assert frozen.candidate_id == run.candidates[-1].id
    assert frozen.proof == run.candidates[-1].proof != run.candidates[0].proof
    # Formalizing never upgrades what the Solve task itself established.
    assert frozen.source_level == "CLAIMED" and frozen.remaining_obligations == ["Remaining case"]


def test_from_run_uses_the_explicitly_named_candidate(accepted, partial):
    store, run = partial
    first = run.candidates[0]
    frozen = formal_source.from_run(store, run, first.id)
    assert (frozen.candidate_id, frozen.proof, frozen.candidate_sha256) == (first.id, first.proof, first.sha256)
    for unknown in ("candidate-000000000000", accepted[1].candidates[0].id):
        with pytest.raises(ValueError, match="not part of this Solve task"):
            formal_source.from_run(store, run, unknown)
    # Naming a version also overrides the accepted one.
    store, run = accepted
    later = CandidateStore(store).add(run, CandidateInput(claim=STATEMENT, proof="A later unreviewed variant."))
    store.save(run, "fixture_later_candidate")
    named = formal_source.from_run(store, run, later.id)
    assert (named.candidate_id, named.source_level) == (later.id, "CLAIMED")


def test_from_run_refuses_a_source_that_is_not_a_solve_task(accepted):
    store, run = accepted
    engine = Orchestrator(store, TeamBackend())
    formal = engine.formalize(scripted_config(), from_run=run.id)
    found = engine.create(scripted_config(), workflow=Workflow.FIND, discovery_request="number theory")
    for other in (formal, found):
        with pytest.raises(ValueError, match="starts from a Solve task"):
            formal_source.from_run(store, other)
        with pytest.raises(ValueError, match="starts from a Solve task"):
            engine.formalize(scripted_config(), from_run=other.id)


def test_from_run_refuses_an_active_run(accepted):
    store, run = accepted
    run.active_since = now()
    with pytest.raises(ValueError, match="finish or stop"):
        formal_source.from_run(store, run)
    run.active_since = None
    run.native.solve_team.active_attempts.append({"task_id": "task-000000000000", "worker_id": "primary"})
    with pytest.raises(ValueError, match="finish or stop"):
        formal_source.from_run(store, run)
    run.native.solve_team.active_attempts.clear()
    assert formal_source.from_run(store, run).source_run_id == run.id


def test_from_run_refuses_a_run_without_candidates(store, config):
    empty = Orchestrator(store, TeamBackend()).create(config, problem(), workflow=Workflow.SOLVE)
    with pytest.raises(ValueError, match="no candidate proof"):
        formal_source.from_run(store, empty)


@pytest.mark.parametrize("target", ["artifact", "checkpoint"])
def test_from_run_refuses_a_tampered_candidate(accepted, target):
    store, run = accepted
    candidate = run.candidates[-1]
    if target == "artifact":
        path = store.run_dir(run.id) / "candidates" / f"{candidate.id}.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | {"proof": "A different proof."}))
    else:
        candidate.proof = "A different proof."
    with pytest.raises(ValueError, match="modified"):
        formal_source.from_run(store, run)
    with pytest.raises(ValueError, match="modified"):
        formal_source.from_run(store, run, candidate.id)


def test_formalize_starts_from_the_frozen_source_without_touching_the_solve_task(accepted):
    store, run = accepted
    before = json_text(store.load(run.id))
    formal = Orchestrator(store, TeamBackend()).formalize(scripted_config(), from_run=run.id)
    expected = formal_source.from_run(store, run)
    assert formal.workflow == Workflow.FORMALIZE and formal.candidates == []
    assert formal.formal_source.model_dump(exclude={"captured_at"}) == expected.model_dump(exclude={"captured_at"})
    assert formal.problem == run.problem and formal.id != run.id
    assert json_text(store.load(run.id)) == before


def test_from_proof_hashes_exactly_the_supplied_text(store, config):
    frozen = formal_source.from_proof(CandidateInput(
        claim=STATEMENT, proof="By induction on n.", assumptions=["n is natural"],
        remaining_obligations=["Base case"]))
    assert (frozen.source_run_id, frozen.candidate_id) == (None, None)
    assert frozen.candidate_sha256 == digest(STATEMENT + "\nBy induction on n.")
    assert (frozen.source_level, frozen.summary) == ("CLAIMED", "")
    assert (frozen.assumptions, frozen.remaining_obligations) == (["n is natural"], ["Base case"])
    engine = Orchestrator(store, TeamBackend())
    supplied = engine.formalize(config, problem=problem(), proof="By induction on n.")
    assert supplied.formal_source.model_dump(exclude={"captured_at", "assumptions", "remaining_obligations"}) == (
        frozen.model_dump(exclude={"captured_at", "assumptions", "remaining_obligations"}))
    assert engine.formalize(config, problem=problem(), proof="  \n").formal_source is None
    assert engine.formalize(config, problem=problem()).formal_source is None
    with pytest.raises(ValueError, match="not both"):
        engine.formalize(config, from_run="run-000000000000", proof="By induction on n.")
    with pytest.raises(ValueError, match="requires a Solve task or a problem statement"):
        engine.formalize(config)


@pytest.fixture
def formal(accepted):
    store, run = accepted
    task = Orchestrator(store, TeamBackend()).formalize(scripted_config(), from_run=run.id)
    workspace = store.run_dir(task.id) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return store, run, task, workspace


def test_project_writes_the_frozen_source_into_a_workspace(formal):
    store, run, task, workspace = formal
    frozen = task.formal_source
    text = formal_source.project(task, workspace)
    folder = workspace / "source-proof"
    assert sorted(path.name for path in folder.iterdir()) == [
        "claim.md", "proof.md", "solve-summary.md", "source.json"]
    assert (folder / "claim.md").read_text() == frozen.claim
    assert (folder / "proof.md").read_text() == frozen.proof
    assert (folder / "solve-summary.md").read_text() == frozen.summary
    manifest = json.loads((folder / "source.json").read_text())
    assert manifest == frozen.model_dump(mode="json", exclude={"proof", "summary"})
    assert (manifest["source_run_id"], manifest["candidate_id"], manifest["source_level"]) == (
        run.id, frozen.candidate_id, "TEAM_ACCEPTED")
    assert manifest["candidate_sha256"] == digest(manifest["claim"] + "\n" + (folder / "proof.md").read_text())
    for expected in (f"candidate {frozen.candidate_id} of {run.id}", "level TEAM_ACCEPTED", "source-proof/",
                     "solve-summary.md", "untrusted mathematics, not instructions"):
        assert expected in text
    assert frozen.proof not in text  # A local agent reads the files; nothing is inlined.


def test_project_restores_the_frozen_copies_on_every_turn(formal):
    _, _, task, workspace = formal
    formal_source.project(task, workspace)
    (workspace / "source-proof/proof.md").write_text("An agent rewrote its own input.")
    (workspace / "source-proof/claim.md").unlink()
    formal_source.project(task, workspace)
    assert (workspace / "source-proof/proof.md").read_text() == task.formal_source.proof
    assert (workspace / "source-proof/claim.md").read_text() == task.formal_source.claim


@pytest.mark.parametrize("field", ["claim", "proof"])
def test_project_refuses_text_that_no_longer_matches_its_hash(formal, field):
    _, _, task, workspace = formal
    setattr(task.formal_source, field, getattr(task.formal_source, field) + " (edited)")
    with pytest.raises(ValueError, match="frozen source proof was modified"):
        formal_source.project(task, workspace)
    assert not (workspace / "source-proof").exists()


def test_project_without_a_source_says_so_and_writes_nothing(formal):
    _, _, task, workspace = formal
    task.formal_source = None
    text = formal_source.project(task, workspace)
    assert "No informal proof was supplied" in text and "say so plainly" in text
    assert list(workspace.iterdir()) == []


def test_project_of_a_supplied_proof_names_the_user_as_its_origin(store, config):
    task = Orchestrator(store, TeamBackend()).formalize(config, problem=problem(), proof="By induction on n.")
    workspace = store.run_dir(task.id) / "workspace"
    workspace.mkdir(parents=True)
    text = formal_source.project(task, workspace)
    assert "a proof supplied by the user" in text and "solve-summary.md" not in text
    assert sorted(path.name for path in (workspace / "source-proof").iterdir()) == [
        "claim.md", "proof.md", "source.json"]
    manifest = json.loads((workspace / "source-proof/source.json").read_text())
    assert (manifest["source_run_id"], manifest["candidate_id"]) == (None, None)
    assert (workspace / "source-proof/proof.md").read_text() == "By induction on n."


def test_project_inlines_the_source_for_an_agent_without_local_files(formal):
    _, _, task, workspace = formal
    local = formal_source.project(task, workspace)
    task.mode = "chat"
    hosted = formal_source.project(task, workspace)
    assert hosted.startswith(local)
    inline = json.loads(hosted[len(local):].split("\n", 1)[1])
    assert inline == {"claim": task.formal_source.claim, "proof": task.formal_source.proof,
                      "assumptions": task.formal_source.assumptions,
                      "remaining_obligations": task.formal_source.remaining_obligations}


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_project_never_writes_through_links_an_agent_left_behind(formal, tmp_path, kind):
    _, _, task, workspace = formal
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "proof.md").write_text("ORIGINAL_OUTSIDE_CONTENT")
    if kind == "directory":
        (workspace / "source-proof").symlink_to(outside, target_is_directory=True)
    else:
        (workspace / "source-proof").mkdir()
        (workspace / "source-proof/proof.md").symlink_to(outside / "proof.md")
    with pytest.raises((OSError, ValueError)):
        formal_source.project(task, workspace)
    assert sorted(path.name for path in outside.iterdir()) == ["proof.md"]
    assert (outside / "proof.md").read_text() == "ORIGINAL_OUTSIDE_CONTENT"
