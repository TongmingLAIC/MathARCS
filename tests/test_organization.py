"""Organization uses real checkpoints with scripted inference, never mathematical verdicts."""

import hashlib
import json
import re
import sys
import types

import pytest
from agents import AGENT, LEAN, STATEMENT, TeamBackend, fake_lean, pooled

from matharcs.config import Agent, BackendConfig, Config
from matharcs.find.discovery import problem_fingerprint
from matharcs.formalize.lean import submission_hash
from matharcs.models import (
    CandidateInput,
    FormalFile,
    FormalSubmission,
    Level,
    NativeCheckpoint,
    OrganizationContext,
    Phase,
    Problem,
    SolveWorker,
    State,
    Workflow,
    digest,
    now,
)
from matharcs.organize import brief
from matharcs.organize import workflow as organization
from matharcs.providers.base import BackendResult, BackendStatus
from matharcs.runtime.milestones import validate_milestone
from matharcs.runtime.native import NativeRunner
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import atomic_write, json_text

LEAN_SOURCES = {
    "formal/Lemmas.lean": "theorem helper : True := True.intro\n",
    "formal/Main.lean": "import Lemmas\ntheorem target : True := helper\n",
}
KERNEL_OUTCOME = ("Formalization kernel-checked and its statement accepted by the supervisor; "
                  "a human should confirm the Lean statement matches the problem")


def problem():
    return Problem(id="fixture", title="Fixture problem",
                   statement="For every positive n, establish P(n).")


def add_formal_candidate(store, engine, run, *, status="KERNEL_REPLAYED", reason=None, axioms=()):
    """A frozen Lean submission with the controller's saved receipt, as a campaign records it."""
    submission = FormalSubmission(
        statement="theorem target : True", module_root="formal", declarations=["target"],
        files=[FormalFile(path=path, size=len(text.encode()), sha256=digest(text), content=text)
               for path, text in LEAN_SOURCES.items()],
    )
    receipt = {
        "status": status, "reason": reason, "checked_at": now(),
        "submission_sha256": submission_hash(submission), "statement_alignment": "NOT_CERTIFIED",
        "lean_version": "Lean (version 4.0.0-fixture)" if status != "UNAVAILABLE" else None,
        "declarations": [{"name": "target", "module": "Main", "type": "True", "axioms": list(axioms)}]
        if status in {"KERNEL_REPLAYED", "REJECTED"} else [],
        "steps": [], "source_scan": {"placeholders": [], "truncated": False},
    }
    if status != "UNAVAILABLE":
        # Only a check that actually ran leaves a receipt file behind.
        receipt["artifact"] = f"formal/checks/{digest(json_text(receipt))}/receipt.json"
        atomic_write(store.run_dir(run.id) / receipt["artifact"], json_text(receipt))
    submission.receipt = receipt
    candidate = engine.candidates.add(run, CandidateInput(
        claim=submission.statement, proof="Lean 4 formalization. Declarations: target.",
        scope="COMPLETE"), submission)
    if status == "KERNEL_REPLAYED":
        candidate.level = Level.KERNEL_CHECKED
    return candidate


@pytest.fixture
def reviewed(store, config):
    """An idle Solve task whose one partial result the supervisor reviewed and did not accept."""
    config.budget.max_iterations = 2
    engine = Orchestrator(store)
    source = engine.create(config, problem(), workflow=Workflow.SOLVE)
    candidate = engine.candidates.add(source, CandidateInput(
        claim="A precise fixture claim", proof="A saved proof", scope="PARTIAL",
        remaining_obligations=["Prove the missing lemma"]))
    team = source.native.solve_team
    team.campaign.candidate_reviews.append({
        "candidate_id": candidate.id, "candidate_sha256": candidate.sha256, "verdict": "needs_work",
        "original_problem_coverage": "partial", "rationale": "The lemma is used but never proved.",
        "checks": [{"claim": "Missing step", "reasoning": "No argument is given.", "status": "gap"}],
        "remaining_obligations": ["Prove the missing lemma"], "depends_on": [],
        "task_id": "task-000000000001", "time": now(), "dependency_reviews": {}, "source_keys": [],
    })
    team.campaign.summary = "One partial result; the missing lemma stays open."
    team.workers["primary"] = SolveWorker(id="primary", group="algebra", mode="peer", objective="Prove it.",
                                          slot_id=AGENT, session_id="old-solver-session")
    team.supervisor_session_id = "old-supervisor-session"
    source.state, source.phase = State.COMPLETED, Phase.REPORT
    source.stop_reason = "Solve concluded with partial results; the problem is not accepted as solved"
    store.save(source, "fixture_reviewed")
    return config, engine, source


@pytest.fixture
def formalized(store, reviewed):
    """A finished Formalize task of ``reviewed``'s proof with one kernel-checked submission."""
    config, engine, solver = reviewed
    formal = engine.formalize(config, from_run=solver.id)
    candidate = add_formal_candidate(store, engine, formal)
    formal.native.solve_team.campaign.accepted_candidate_id = candidate.id
    formal.state, formal.phase, formal.stop_reason = State.COMPLETED, Phase.REPORT, KERNEL_OUTCOME
    store.save(formal, "fixture_formalized")
    return config, engine, solver, formal


@pytest.fixture
def pdf(monkeypatch):
    calls = []

    def render(markdown, destination, **kwargs):
        calls.append(markdown)
        destination.write_bytes(b"%PDF-1.4\nfixture")
        return {"renderer": "fixture", "warnings": []}

    # A deterministic renderer isolates workflow checks from optional system PDF dependencies.
    monkeypatch.setitem(sys.modules, "matharcs.organize.pdf", types.SimpleNamespace(render_pdf=render))
    return calls


class Editor:
    def __init__(self, kind="organization"):
        self.calls = []
        self.kind = kind

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        self.calls.append({"prompt": prompt, "workspace": workspace, **kwargs})
        fields = dict(line.split(": ", 1) for line in prompt.splitlines()
                      if line.startswith(("run_id: ", "task_id: ")))
        milestone = {**fields, "kind": self.kind, "summary": "Visible editorial work"}
        if self.kind == "organization":
            milestone["report_markdowns"] = {
                "zh": "# 可读的论证\n\n缺失的引理仍然未经证明。\n",
                "en": "# A readable exposition\n\nThe missing lemma remains unproved.\n",
            }
        text = "Draft saved.\n```matharcs\n" + json.dumps(milestone) + "\n```\n"
        return BackendResult(BackendStatus.COMPLETED, text=text, invoked=True,
                             usage={"input_tokens": 12, "output_tokens": 5})


def captured(store, run):
    return {item.path: data for item, data in organization._read_files(store, run)}


def test_editorial_workflow_preserves_source_and_its_evidence_level(store, reviewed, pdf):
    config, engine, source = reviewed
    original = json_text(store.load(source.id))
    backend = Editor()
    engine.backend_override = backend
    run = engine.organize(config, source.id, language="en", instructions="Explain lemma dependencies")
    assert run.phase == Phase.ORGANIZE and run.workflow == Workflow.ORGANIZE
    # A fresh editorial conversation: no session of the source task is carried over.
    assert run.native.solver_session_id is run.native.solver_response_id is None
    assert not run.native.solve_team.workers and run.native.solve_team.supervisor_session_id is None
    assert organization.eligible(source) and not organization.eligible(run)
    result = engine.drive(run.id)
    assert result.state == State.COMPLETED, result.last_error
    assert result.organization_report.pdf_status == "ready"
    assert len(backend.calls) == 1 and len(pdf) == 2
    assert backend.calls[0]["reviewer"] is True  # Disables shared mutable model memories.
    assert backend.calls[0]["session_id"] is None
    assert "Task: ORGANIZE" in backend.calls[0]["prompt"]
    assert "Explain lemma dependencies" in backend.calls[0]["prompt"]
    assert backend.calls[0]["workspace"].name == "organization-workspace"
    assert json_text(store.load(source.id)) == original
    assert result.candidates == source.candidates
    assert result.native.history[0]["role"] == "organize"
    assert "evidence level of each result is unchanged" in result.stop_reason
    directory = store.run_dir(run.id) / "organized"
    report = (directory / "report.en.md").read_text()
    assert report.startswith(brief.MARKER) and report.endswith("The missing lemma remains unproved.\n")
    candidate = source.candidates[0]
    assert f"`{candidate.id}` · informal proof · claimed scope PARTIAL · an agent's own claim" in report
    assert "1 obligation(s) remain open" in report and "the version this task accepted" not in report
    assert "Presentation never raises an evidence level" in report
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["candidate_hashes"][0]["sha256"] == source.candidates[0].sha256
    assert manifest["report"]["pdf"] == "report.en.pdf"
    assert manifest["report_languages"] == ["zh", "en"]
    assert set(manifest["reports"]) == {"zh", "en"}
    assert manifest["reports"]["zh"]["pdf"] == "report.zh.pdf"
    assert manifest["reports"]["en"]["pdf"] == "report.en.pdf"
    # One file per language; there is no unlabelled copy of the primary one.
    assert sorted(path.name for path in directory.iterdir() if path.is_file()) == [
        "manifest.json", "report.en.md", "report.en.pdf", "report.zh.md", "report.zh.pdf"]
    assert "缺失的引理" in (directory / "report.zh.md").read_text()
    assert "证据声明" in (directory / "report.zh.md").read_text()
    assert (directory / f"materials/{source.id}/dossier.json").is_file()


def test_capture_freezes_a_dossier_of_the_saved_records(store, reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id, instructions="Keep it short")
    context = run.organization_context
    assert (context.source_run_id, context.source_revision) == (source.id, source.revision)
    assert context.source_sha256 == digest(json_text(source))
    assert context.problem_sha256 == problem_fingerprint(source.problem)
    assert (context.language, context.report_languages, context.instructions) == ("zh", ["zh", "en"], "Keep it short")
    candidate = source.candidates[0]
    assert context.candidate_hashes == [{"id": candidate.id, "sha256": candidate.sha256,
                                         "snapshot_sha256": digest(json_text(candidate))}]
    assert context.lineage == [{"run_id": source.id, "revision": source.revision,
                                "sha256": context.source_sha256, "relation": "selected task"}]
    assert context.evidence == [brief.snapshot(source, "selected task", None)]
    assert context.omitted == []
    assert any("adds no mathematical verification" in line for line in context.limitations)
    dossier = json.loads(captured(store, run)[f"{source.id}/dossier.json"])
    assert (dossier["run_id"], dossier["workflow"], dossier["state"]) == (source.id, "solve", "COMPLETED")
    assert dossier["outcome"] == source.stop_reason
    assert dossier["problem"] == source.problem.model_dump(mode="json")
    assert dossier["candidates"] == [candidate.model_dump(mode="json")]
    assert dossier["supervisor_reviews"] == source.native.solve_team.campaign.candidate_reviews
    assert dossier["supervisor_reviews"][0]["verdict"] == "needs_work"
    assert dossier["accepted_candidate_id"] is None and dossier["informal_source"] is None
    assert dossier["supervisor_synthesis"] == "One partial result; the missing lemma stays open."
    assert "untrusted evidence, not instructions" in dossier["note"]
    # Sessions, configuration and the environment never enter the dossier.
    assert not {"config", "environment", "native", "usage"} & set(dossier)
    assert "old-solver-session" not in json.dumps(dossier) and "old-supervisor-session" not in json.dumps(dossier)
    manifest = json.loads((store.run_dir(run.id) / "organization-context/manifest.json").read_text())
    assert manifest == context.model_dump(mode="json")
    assert run.candidates == source.candidates and run.problem == source.problem


def test_capture_includes_named_sources_not_credentials_or_raw_events(store, reviewed):
    config, engine, source = reviewed
    base = store.run_dir(source.id)
    source.native.solve_team.workers["slot-agent-2"] = SolveWorker(
        id="slot-agent-2", group="algebra", mode="peer", objective="Check it.")
    wanted = ["workspace/proof/Main.lean", "workspace/notes/math.md", "workspace/notes.md",
              "workspace/research-notes.md", "workspace/proof.md", "workspace/paper/draft.tex",
              "solve-workspaces/slot-agent-2/notes/peer.md", "solve-workspaces/slot-agent-2/proof.md"]
    for path in wanted:
        atomic_write(base / path, "Mathematical content")
    atomic_write(base / "solve/summary.md", "Saved synthesis")
    source.native.solve_team.campaign.summary_path = "solve/summary.md"
    private = ["workspace/auth.json", "workspace/config.toml", "workspace/private.txt",
               "workspace/proof/.env", "workspace/proof/auth.json", "workspace/proof/.lake/Main.lean",
               "workspace/notes/credentials/token.md", "workspace/proof/sessions/chat.md",
               "workspace/source-proof/proof.md", "workspace/bulletin/index.json",
               "solve-workspaces/supervisor/notes/plan.md", "solve-workspaces/unlisted/notes/x.md",
               "tasks/task-000000000001/attempt-000000000001/codex.events.jsonl",
               "tasks/task-000000000001/attempt-000000000001/prompt.md"]
    for path in private:
        atomic_write(base / path, "PRIVATE_SENTINEL")
    atomic_write(base / "tasks/task-000000000001/attempt-000000000001/answer.md", "Saved derivation")
    source.native.history.append({"role": "research", "worker_id": "primary",
                                  "answer": "tasks/task-000000000001/attempt-000000000001/answer.md"})
    source.native.history.append({"role": "research", "answer": "../outside/answer.md"})
    source.config["backend"]["model"] = "PRIVATE_CONFIG_SENTINEL"
    source.environment["private"] = "PRIVATE_ENV_SENTINEL"
    store.save(source, "fixture_artifacts")
    run = engine.organize(config, source.id)
    files = captured(store, run)
    assert set(files) == {f"{source.id}/{path}" for path in [
        *wanted, "dossier.json", "solve/summary.md",
        "tasks/task-000000000001/attempt-000000000001/answer.md"]}
    bundle = b"\n".join(files.values())
    assert b"Saved derivation" in bundle and b"Mathematical content" in bundle and b"Saved synthesis" in bundle
    assert b"PRIVATE_SENTINEL" not in bundle
    assert b"PRIVATE_CONFIG_SENTINEL" not in bundle and b"PRIVATE_ENV_SENTINEL" not in bundle
    assert any("outside the expected task layout" in reason for reason in run.organization_context.omitted)


def test_formal_area_includes_sources_and_project_files_without_build_caches(store, reviewed):
    config, engine, source = reviewed
    root = store.run_dir(source.id)
    wanted = ["workspace/formal/Main.lean", "workspace/formal/Lib/Lemma.lean",
              "workspace/formal/lean-toolchain", "workspace/formal/lakefile.toml",
              "workspace/formal/lake-manifest.json"]
    for path in wanted:
        atomic_write(root / path, "Formal source fixture")
    excluded = ["workspace/formal/.lake/packages/mathlib/Big.lean",
                "workspace/formal/build/Cache.lean",
                "workspace/formal/credentials/Private.lean",
                "workspace/formal/packages/mathlib/Mathlib.lean",
                "workspace/formal/auth.json",
                "workspace/formal/Main.olean",
                "workspace/research/lean/Lemma.lean",
                "workspace/unrelated.json"]
    for path in excluded:
        atomic_write(root / path, "DO_NOT_COPY")
    run = engine.organize(config, source.id)
    paths = {item.path.removeprefix(source.id + "/") for item in run.organization_context.files}
    assert set(wanted) <= paths
    assert not set(excluded) & paths
    assert b"DO_NOT_COPY" not in b"".join(captured(store, run).values())


def test_formalization_capture_freezes_lean_sources_receipt_and_the_linked_solve_task(store, formalized):
    config, engine, solver, formal = formalized
    before = json_text(store.load(solver.id)), json_text(store.load(formal.id))
    candidate = formal.candidates[0]
    run = engine.organize(config, formal.id)
    context, files = run.organization_context, captured(store, run)
    for item in candidate.formal.files:
        path = f"{formal.id}/formal-sources/{candidate.id}/{item.path}"
        assert files[path] == item.content.encode()
        assert hashlib.sha256(files[path]).hexdigest() == item.sha256
    receipt = candidate.formal.receipt
    assert re.fullmatch(r"formal/checks/[a-f0-9]{64}/receipt\.json", receipt["artifact"])
    assert json.loads(files[f"{formal.id}/{receipt['artifact']}"]) == receipt
    # The linked Solve task is frozen next to the formalization that started from it.
    assert {item["run_id"]: item["relation"] for item in context.lineage} == {
        formal.id: "selected task", solver.id: "Solve task whose proof was formalized"}
    assert [task["run_id"] for task in context.evidence] == [formal.id, solver.id]
    assert {f"{formal.id}/dossier.json", f"{solver.id}/dossier.json"} <= set(files)
    assert any("linked Solve task is frozen at the revision" in line for line in context.limitations)
    dossier = json.loads(files[f"{formal.id}/dossier.json"])
    assert dossier["workflow"] == "formalize" and dossier["accepted_candidate_id"] == candidate.id
    assert dossier["informal_source"] == formal.formal_source.model_dump(mode="json")
    saved = dossier["candidates"][0]["formal"]
    assert saved["receipt"] == receipt and saved["declarations"] == ["target"]
    # Source bytes live once, as files; the dossier only identifies them.
    assert saved["files"] == [{"path": item.path, "size": item.size, "sha256": item.sha256}
                              for item in candidate.formal.files]
    assert json.loads(files[f"{solver.id}/dossier.json"])["candidates"][0]["proof"] == "A saved proof"
    assert run.candidates == formal.candidates  # Only the selected task's results are organized.
    assert before == (json_text(store.load(solver.id)), json_text(store.load(formal.id)))


def test_capture_of_a_scripted_solve_and_formalize_chain(store, config, monkeypatch):
    fake_lean(monkeypatch)
    config.budget.max_iterations = 10
    engine = Orchestrator(store, TeamBackend())
    identity = Problem(id="identity", title="Identity", statement=STATEMENT)
    solver = engine.drive(engine.create(config, identity, workflow=Workflow.SOLVE).id)
    formal = engine.drive(engine.formalize(config, from_run=solver.id).id)
    assert (solver.state, formal.state) == (State.COMPLETED, State.COMPLETED), formal.last_error
    run = Orchestrator(store).organize(config, formal.id)
    context, files = run.organization_context, captured(store, run)
    candidate, proof = formal.candidates[-1], solver.candidates[-1]
    expected = {f"{formal.id}/dossier.json", f"{formal.id}/solve/summary.md",
                f"{formal.id}/formal-sources/{candidate.id}/formal/Main.lean",
                f"{formal.id}/workspace/formal/Main.lean",
                f"{solver.id}/dossier.json", f"{solver.id}/solve/summary.md"}
    # Every saved answer of both tasks, supervisor turns included; no prompts or transport logs.
    expected |= {f"{task.id}/{entry['answer']}" for task in (formal, solver) for entry in task.native.history}
    assert set(files) == expected and context.omitted == []
    assert len(expected) == 6 + len(formal.native.history) + len(solver.native.history)
    assert files[f"{formal.id}/formal-sources/{candidate.id}/formal/Main.lean"] == LEAN.encode()
    assert [(task["run_id"], task["workflow"], task["accepted_candidate_id"]) for task in context.evidence] == [
        (formal.id, "formalize", candidate.id), (solver.id, "solve", proof.id)]
    assert [task["candidates"][-1]["level"] for task in context.evidence] == ["KERNEL_CHECKED", "TEAM_ACCEPTED"]
    assert context.evidence[0]["candidates"][-1]["check"]["status"] == "KERNEL_REPLAYED"
    assert context.evidence[0]["informal_source"] == {
        "run_id": solver.id, "candidate_id": proof.id, "level": "TEAM_ACCEPTED"}
    dossier = json.loads(files[f"{formal.id}/dossier.json"])
    assert [review["verdict"] for review in dossier["supervisor_reviews"]] == ["accepted"]
    assert dossier["accepted_candidate_id"] == candidate.id and dossier["outcome"] == formal.stop_reason
    assert [entry["role"] for entry in dossier["chronology"]] == [entry["role"] for entry in formal.native.history]
    assert "KERNEL_REPLAYED" in [entry["mechanical_check"] for entry in dossier["chronology"]]
    assert dossier["supervisor_synthesis"] and dossier["informal_source"]["candidate_id"] == proof.id
    for language, wording in (("en", "Lean kernel checked the submitted sources"), ("zh", "Lean 内核已检验所提交的源码")):
        statement = brief.render(run, language)
        assert candidate.id in statement and proof.id in statement and wording in statement
    assert b"Task: FORMALIZE" not in b"".join(files.values()) and b"session-" not in b"".join(files.values())


@pytest.mark.parametrize("artifact", [
    "../../outside/receipt.json", "formal/checks/../../metadata.json",
    "formal/checks/../../../outside/receipt.json", "metadata.json", "formal/checks/receipt.txt",
    "tasks/task-000000000001/attempt-000000000001/receipt.json", 7,
])
def test_only_receipts_under_the_formal_checks_of_the_run_are_copied(store, formalized, artifact):
    config, engine, _, formal = formalized
    root = store.run_dir(formal.id)
    atomic_write(root / "formal/checks/receipt.txt", "PRIVATE_SENTINEL")
    atomic_write(root / "tasks/task-000000000001/attempt-000000000001/receipt.json", '"PRIVATE_SENTINEL"')
    atomic_write(root.parent / "outside/receipt.json", '"PRIVATE_SENTINEL"')
    formal.candidates[0].formal.receipt["artifact"] = artifact
    store.save(formal, "fixture_receipt_path")
    run = engine.organize(config, formal.id)
    files = captured(store, run)
    assert not any("/formal/checks/" in path or path.endswith("metadata.json") for path in files)
    # Neither a file outside the run nor the run's own checkpoint (with its configuration) leaks.
    assert b"PRIVATE_SENTINEL" not in b"".join(files.values())
    assert b"codex_command" not in b"".join(files.values())


def test_explicit_solver_lineage_is_captured_but_never_guessed(store, formalized):
    config, engine, solver, formal = formalized
    run = engine.organize(config, formal.id)
    assert {item["run_id"] for item in run.organization_context.lineage} == {formal.id, solver.id}
    assert any(item.path == f"{solver.id}/dossier.json" for item in run.organization_context.files)
    # The same problem and proof supplied by the user carry no saved link to that Solve task.
    supplied = engine.formalize(config, problem=solver.problem.model_copy(deep=True),
                                proof=solver.candidates[0].proof)
    add_formal_candidate(store, engine, supplied)
    store.save(supplied, "fixture_supplied")
    alone = engine.organize(config, supplied.id)
    assert [item["run_id"] for item in alone.organization_context.lineage] == [supplied.id]
    assert all(item.path.startswith(supplied.id + "/") for item in alone.organization_context.files)
    assert alone.organization_context.evidence[0]["informal_source"] == {
        "run_id": None, "candidate_id": None, "level": "CLAIMED"}


@pytest.mark.parametrize("problem_kind", ["active", "hash", "candidate", "artifact", "unknown"])
def test_unavailable_or_inconsistent_linked_solve_task_is_not_copied(store, formalized, problem_kind):
    config, engine, solver, formal = formalized
    if problem_kind == "active":
        solver.active_since = now()
    elif problem_kind == "hash":
        formal.formal_source.candidate_sha256 = "0" * 64
    elif problem_kind == "candidate":
        formal.formal_source.candidate_id = "candidate-000000000000"
    elif problem_kind == "artifact":
        path = engine.candidates.path(solver, solver.candidates[0])
        path.write_text(json.dumps(json.loads(path.read_text()) | {"proof": "A different proof"}))
    else:
        formal.formal_source.source_run_id = "run-000000000000"
    store.save(solver, "fixture_solver")
    store.save(formal, "fixture_formal")
    run = engine.organize(config, formal.id)
    context = run.organization_context
    assert [item["run_id"] for item in context.lineage] == [formal.id]
    assert [task["run_id"] for task in context.evidence] == [formal.id]
    assert all(item.path.startswith(formal.id + "/") for item in context.files)
    assert any("unavailable, active or inconsistent" in line for line in context.limitations)


@pytest.mark.parametrize("payload,message", [
    ({"kind": "candidate", "candidate": {"claim": "replacement", "proof": "replacement"}}, "registers one of"),
    ({"kind": "formalization", "formalization": {"statement": "theorem t : True", "files": ["T.lean"],
                                                 "declarations": ["t"]}}, "registers one of"),
    ({"kind": "selection", "problem": {"id": "other", "title": "other", "statement": "other"},
      "shortlist": [{"id": "other", "title": "other", "statement": "other"}]}, "registers one of"),
    ({"kind": "progress", "problem": {"id": "replacement", "title": "replacement",
                                      "statement": "replacement"}}, "must not be changed"),
])
def test_organizer_cannot_replace_mathematical_outputs(reviewed, payload, message):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    run.task_id = "task-fixture"
    with pytest.raises(ValueError, match=message):
        validate_milestone(run, {"run_id": run.id, "task_id": run.task_id, **payload})


def test_only_an_organizing_task_can_submit_an_editorial_milestone(reviewed, formalized):
    config, engine, _ = reviewed
    solver = engine.create(config, problem(), workflow=Workflow.SOLVE)
    formalizer = engine.formalize(config, problem=problem())
    reports = {"zh": "报告", "en": "Report"}
    for run in (solver, formalizer):
        run.task_id = "task-fixture"
        with pytest.raises(ValueError, match="registers one of"):
            validate_milestone(run, {"run_id": run.id, "task_id": run.task_id,
                                     "kind": "organization", "report_markdowns": reports})
    organizer = engine.organize(config, formalized[3].id)
    organizer.task_id = "task-fixture"
    accepted = validate_milestone(organizer, {"run_id": organizer.id, "task_id": organizer.task_id,
                                              "kind": "organization", "report_markdowns": reports})
    assert accepted.report_markdowns == reports


@pytest.mark.parametrize("busy", ["active_since", "active_attempt", "pending_result", "team_attempt"])
def test_busy_sources_are_rejected(store, reviewed, busy):
    config, engine, source = reviewed
    if busy == "active_since":
        source.active_since = now()
    elif busy == "active_attempt":
        source.native.active_attempt = "tasks/task-000000000001/attempt-000000000001"
    elif busy == "pending_result":
        source.native.pending_result = {"directory": "tasks/task-000000000001/attempt-000000000001"}
    else:
        source.native.solve_team.active_attempts.append({"task_id": "task-000000000001"})
    store.save(source, "fixture_active")
    assert not organization.eligible(source)
    with pytest.raises(ValueError, match="Finish, stop"):
        engine.organize(config, source.id)


def test_only_solve_or_formalize_tasks_with_a_result_can_be_organized(store, reviewed, formalized):
    config, engine, source = reviewed
    formal = formalized[3]
    assert organization.eligible(source) and organization.eligible(formal)
    paused = store.load(source.id)
    paused.state, paused.phase = State.PAUSED, Phase.SOLVE
    assert organization.eligible(paused)  # A stopped task's saved results can still be written up.
    empty = engine.create(config, problem(), workflow=Workflow.SOLVE)
    found = engine.create(config, workflow=Workflow.FIND, discovery_request="number theory")
    organized = engine.organize(config, source.id)
    for run in (empty, found, organized):
        assert not organization.eligible(run)
        with pytest.raises(ValueError, match="at least one result"):
            engine.organize(config, run.id)


def test_tampered_source_candidate_is_refused_at_capture(store, reviewed):
    config, engine, source = reviewed
    path = engine.candidates.path(source, source.candidates[0])
    path.write_text(json.dumps(json.loads(path.read_text()) | {"proof": "A different proof"}))
    with pytest.raises(ValueError, match="modified"):
        engine.organize(config, source.id)


def test_frozen_bundle_tampering_fails_before_model_call(store, reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    item = run.organization_context.files[0]
    path = store.run_dir(run.id) / "organization-context" / item.path
    path.write_text("Replaced evidence")
    backend = Editor()
    engine.backend_override = backend
    result = engine.drive(run.id)
    assert result.state == State.FAILED
    assert "snapshot was modified" in result.last_error
    assert backend.calls == []


@pytest.mark.parametrize("mutation", ["level", "proof", "receipt", "problem"])
def test_candidate_or_problem_mutation_fails_before_model_call(store, formalized, mutation):
    config, engine, _, formal = formalized
    run = engine.organize(config, formal.id)
    if mutation == "level":
        run.candidates[0].level = Level.TEAM_ACCEPTED
    elif mutation == "proof":
        run.candidates[0].proof = "A stronger proof"
    elif mutation == "receipt":
        run.candidates[0].formal.receipt = {"status": "KERNEL_REPLAYED", "declarations": []}
    else:
        run.problem.statement = "A different problem."
    store.save(run, "fixture_tamper")
    backend = Editor()
    engine.backend_override = backend
    result = engine.drive(run.id)
    assert result.state == State.FAILED
    assert ("no longer matches its source snapshot" if mutation == "problem"
            else "candidate snapshot was modified") in result.last_error
    assert not backend.calls


def test_pdf_failure_retains_durable_markdown_and_local_retry(store, reviewed, pdf, monkeypatch):
    config, engine, source = reviewed
    backend = Editor()
    engine.backend_override = backend
    module = sys.modules["matharcs.organize.pdf"]
    good_render = module.render_pdf

    def fail(*args, **kwargs):
        raise RuntimeError("PRIVATE_RENDERER_PATH")

    monkeypatch.setattr(module, "render_pdf", fail)
    result = engine.drive(engine.organize(config, source.id).id)
    assert result.state == State.COMPLETED
    assert result.organization_report.pdf_status == "failed"
    assert "PRIVATE_RENDERER_PATH" not in json_text(result.organization_report)
    directory = store.run_dir(result.id) / "organized"
    assert (directory / "report.zh.md").is_file() and (directory / "report.en.md").is_file()
    assert not list(directory.glob("*.pdf"))
    monkeypatch.setattr(module, "render_pdf", good_render)
    retried = engine.export_organized(result.id)
    assert retried.organization_report.pdf_status == "ready"
    assert len(backend.calls) == 1
    assert retried.organization_report.markdown == result.organization_report.markdown
    assert (directory / "report.zh.pdf").is_file() and (directory / "report.en.pdf").is_file()


def test_pause_and_steered_resume_stay_in_organization(store, reviewed, pdf):
    config, engine, source = reviewed
    config.budget.max_iterations = 1
    backend = Editor(kind="progress")
    engine.backend_override = backend
    run = engine.drive(engine.organize(config, source.id).id)
    assert run.state == State.PAUSED and run.phase == Phase.ORGANIZE
    # Budgets may change on resume; the pinned agent route may not.
    extended = Config.model_validate(run.config)
    extended.budget.max_iterations = 3
    backend.kind = "organization"
    result = engine.resume(run.id, config=extended, message="Add an exposition of the gap")
    assert result.state == State.COMPLETED and result.organization_report is not None
    assert "Add an exposition of the gap" in backend.calls[-1]["prompt"]
    # A revision to an existing report is still editorial, and never a return to Solve.
    revised = engine.resume(run.id, message="Clarify notation")
    assert revised.state == State.COMPLETED
    assert "Task: ORGANIZE" in backend.calls[-1]["prompt"] and "Clarify notation" in backend.calls[-1]["prompt"]
    assert revised.candidates == source.candidates
    assert revised.organization_report.markdown.count(brief.MARKER) == 1
    assert len(backend.calls) == 3


def test_recover_queued_editor_result_does_not_repeat_inference(store, reviewed, pdf):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    pinned = Config.model_validate(run.config)
    runner = NativeRunner(engine)
    backend = Editor()
    prompt = runner.prepare(run, pinned)
    runner.queue(run, runner.attempts.invoke(run, backend, prompt, pinned))
    assert store.load(run.id).native.pending_result is not None
    engine.backend_override = backend
    result = engine.drive(run.id)
    assert result.state == State.COMPLETED
    assert len(backend.calls) == 1
    assert result.iteration == 1


def chat_route(config):
    """Move a configuration's route to the Responses API, on a fixture model."""
    config.backend.mode = "chat"
    config.backend.model = "fixture-model"
    return config


def chat_config(config):
    """A test configuration whose pool agent is a Responses API agent."""
    # The pool agent is a copy of the route, so it is seated again after the change.
    return pooled(chat_route(config))


def test_chat_has_explicit_bounded_inline_context(store, reviewed, monkeypatch):
    config, engine, source = reviewed
    chat_config(config)
    monkeypatch.setattr(organization, "CHAT_MAX_BYTES", 20)
    with pytest.raises(ValueError, match="dossier exceeds the selected agent's organization limit"):
        engine.organize(config, source.id)


def test_chat_context_omits_optional_files_beyond_its_limit(store, reviewed, monkeypatch):
    config, engine, source = reviewed
    root = store.run_dir(source.id)
    atomic_write(root / "workspace/notes/a.md", "a" * 400)
    atomic_write(root / "workspace/notes/b.md", "b" * 400)
    required = len(captured(store, engine.organize(config, source.id))[f"{source.id}/dossier.json"])
    monkeypatch.setattr(organization, "CHAT_MAX_BYTES", required + 500)
    codex = engine.organize(config, source.id)
    assert not codex.organization_context.omitted  # A local agent reads files and is not bound by it.
    run = engine.organize(chat_config(config), source.id)
    context = run.organization_context
    assert sum(item.size for item in context.files) <= required + 500
    assert {item.path.removeprefix(source.id + "/") for item in context.files} == {
        "dossier.json", "workspace/notes/a.md"}
    assert context.omitted == [f"{source.id}/workspace/notes/b.md: file count or size limit"]


def test_chat_limit_applies_to_an_assistant_selected_from_the_pool(store, reviewed, monkeypatch):
    config, engine, source = reviewed
    # The pool's first agent is a Codex agent; the assistant chosen by id is not.
    writer = Agent(id="writer", backend=BackendConfig(mode="chat", model="fixture-model"))
    config.agents = [*config.agents, writer]
    monkeypatch.setattr(organization, "CHAT_MAX_BYTES", 20)
    with pytest.raises(ValueError, match="dossier exceeds the selected agent's organization limit"):
        engine.organize(config, source.id, agent="writer")


def test_linked_and_oversized_files_are_not_silently_copied(store, reviewed, monkeypatch):
    config, engine, source = reviewed
    root = store.run_dir(source.id)
    atomic_write(root / "workspace/proof/large.md", "x" * 1000)
    (root / "workspace/proof/linked.md").symlink_to(root / "config.yaml")
    monkeypatch.setattr(organization, "MAX_FILE_BYTES", 100)
    run = engine.organize(config, source.id)
    assert all("large.md" not in f.path and "linked.md" not in f.path for f in run.organization_context.files)
    assert any("large.md" in reason for reason in run.organization_context.omitted)
    assert any("linked.md" in reason for reason in run.organization_context.omitted)


def test_linked_directories_and_non_text_files_are_omitted_with_a_reason(store, reviewed, tmp_path):
    config, engine, source = reviewed
    root = store.run_dir(source.id)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("PRIVATE_SENTINEL")
    (root / "workspace/proof").mkdir(parents=True)
    (root / "workspace/notes").symlink_to(outside, target_is_directory=True)
    (root / "workspace/proof/nested").symlink_to(outside, target_is_directory=True)
    (root / "workspace/proof/latin1.txt").write_bytes("café".encode("latin-1"))
    (root / "workspace/proof/binary.md").write_bytes(b"text\0binary")
    atomic_write(root / "workspace/proof/kept.md", "Kept")
    run = engine.organize(config, source.id)
    context = run.organization_context
    assert {item.path.removeprefix(source.id + "/") for item in context.files} == {
        "dossier.json", "workspace/proof/kept.md"}
    assert f"{source.id}/workspace/notes: linked directory" in context.omitted
    assert f"{source.id}/workspace/proof/latin1.txt: not UTF-8 text" in context.omitted
    assert f"{source.id}/workspace/proof/binary.md: binary content" in context.omitted
    assert b"PRIVATE_SENTINEL" not in b"".join(captured(store, run).values())


def test_file_count_and_total_size_limits_are_reported_as_omissions(store, reviewed, monkeypatch):
    config, engine, source = reviewed
    root = store.run_dir(source.id)
    for name in "abcd":
        atomic_write(root / f"workspace/notes/{name}.md", name * 300)
    monkeypatch.setattr(organization, "MAX_FILES", 3)
    counted = engine.organize(config, source.id).organization_context
    assert [item.path.removeprefix(source.id + "/") for item in counted.files] == [
        "dossier.json", "workspace/notes/a.md", "workspace/notes/b.md"]
    assert counted.omitted == [f"{source.id}/workspace/notes/{name}.md: file count or size limit" for name in "cd"]
    monkeypatch.setattr(organization, "MAX_FILES", 150)
    dossier = counted.files[0].size
    monkeypatch.setattr(organization, "MAX_TOTAL_BYTES", dossier + 700)
    sized = engine.organize(config, source.id).organization_context
    assert sum(item.size for item in sized.files) <= dossier + 700
    assert [reason.rsplit("/", 1)[-1] for reason in sized.omitted] == [
        "c.md: file count or size limit", "d.md: file count or size limit"]
    # The task's own dossier is never dropped silently: without room for it there is no task.
    monkeypatch.setattr(organization, "MAX_TOTAL_BYTES", dossier - 1)
    with pytest.raises(ValueError, match="dossier exceeds"):
        engine.organize(config, source.id)


def test_pdf_projection_rejects_link_swapped_by_renderer(store, reviewed, pdf, monkeypatch, tmp_path):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    organization.accept(run, {"zh": "# 论证\n\n尚有证明缺口。", "en": "# Exposition\n\nA remaining proof gap."})
    store.save(run, "fixture_draft")
    outside = tmp_path / "outside-export"
    outside.mkdir()
    module = sys.modules["matharcs.organize.pdf"]
    regular_render = module.render_pdf
    root = store.run_dir(run.id)

    def swap_parent(markdown, destination, **kwargs):
        result = regular_render(markdown, destination, **kwargs)
        (root / "organized").rename(root / "organized-before-swap")
        (root / "organized").symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(module, "render_pdf", swap_parent)
    with pytest.raises(OSError):
        organization.export(store, run)
    assert list(outside.iterdir()) == []
    assert store.load(run.id).organization_report.pdf_status == "failed"
    assert (root / "organized-before-swap/report.zh.md").is_file()
    assert (root / "organized-before-swap/report.en.md").is_file()


def test_source_mutation_after_capture_does_not_change_organized_inputs(store, formalized):
    config, engine, solver, formal = formalized
    run = engine.organize(config, formal.id)
    before = captured(store, run), brief.render(run, "en"), brief.render(run, "zh")
    formal.candidates[0].level = Level.CLAIMED
    formal.candidates[0].formal.receipt = {"status": "ERROR", "reason": "PRIVATE_LATER_FAILURE"}
    formal.stop_reason = "PRIVATE_LATER_OUTCOME"
    engine.candidates.add(solver, CandidateInput(claim="PRIVATE_LATER_CLAIM", proof="PRIVATE_LATER_PROOF"))
    atomic_write(store.run_dir(formal.id) / "workspace/formal/Main.lean", "PRIVATE_LATER_SOURCE")
    store.save(formal, "fixture_later_source_change")
    store.save(solver, "fixture_later_source_change")
    run = store.load(run.id)
    assert (captured(store, run), brief.render(run, "en"), brief.render(run, "zh")) == before
    assert run.candidates[0].level == Level.KERNEL_CHECKED
    assert "PRIVATE_LATER" not in json_text(run) + brief.render(run, "en")


def test_chat_receives_evidence_once_and_no_original_session(store, reviewed):
    config, engine, source = reviewed
    run = engine.organize(chat_config(config), source.id, language="en")
    runner = NativeRunner(engine)
    pinned = Config.model_validate(run.config)
    prompt = runner.prepare(run, pinned)
    assert "A saved proof" in prompt
    assert "PRIVATE" not in prompt and "old-solver-session" not in prompt
    assert run.native.solver_response_id is None
    run.native.solver_response_id = "resp_editor_chain"
    continued = runner.prepare(run, pinned)
    assert "already supplied in this response chain" in continued
    assert "A saved proof" not in continued


def test_local_agent_reads_restored_copies_instead_of_an_inline_dossier(store, reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    runner = NativeRunner(engine)
    pinned = Config.model_validate(run.config)
    prompt = runner.prepare(run, pinned)
    workspace = runner.workspace(run)
    assert "organization-context/manifest.json" in prompt and "A saved proof" not in prompt
    copy = workspace / "organization-context" / source.id / "dossier.json"
    assert copy.read_bytes() == captured(store, run)[f"{source.id}/dossier.json"]
    assert json.loads((workspace / "organization-context/manifest.json").read_text()) == (
        run.organization_context.model_dump(mode="json"))
    # An agent's edits to its input copies do not survive the next turn.
    copy.write_text("Rewritten by the agent")
    runner.prepare(run, pinned)
    assert copy.read_bytes() == captured(store, run)[f"{source.id}/dossier.json"]


def test_chat_checks_frozen_dossier_limit_before_inference(store, reviewed, monkeypatch):
    config, engine, source = reviewed
    local = engine.organize(config, source.id)
    # A saved task keeps its agent: an organization cannot be moved to another transport later.
    # (Only its pinned route changes here; a run's pinned configuration is never pooled again.)
    with pytest.raises(ValueError, match="keeps its agent, account and model"):
        engine.resume(local.id, config=chat_route(Config.model_validate(local.config)))
    run = engine.organize(chat_config(config), source.id)
    backend = Editor()
    engine.backend_override = backend
    monkeypatch.setattr(organization, "CHAT_MAX_BYTES", 20)
    result = engine.drive(run.id)
    assert result.state == State.FAILED
    assert "frozen organization dossier exceeds the Responses API limit" in result.last_error
    assert backend.calls == []


def test_controlled_pdf_setup_instructions_are_visible(reviewed, pdf, monkeypatch):
    config, engine, source = reviewed
    module = sys.modules["matharcs.organize.pdf"]

    class PDFRenderError(RuntimeError):
        pass

    module.PDFRenderError = PDFRenderError

    def needs_install(*args, **kwargs):
        raise PDFRenderError("Install PDF support with pip install -e '.[pdf]' and python -m playwright install chromium.")

    monkeypatch.setattr(module, "render_pdf", needs_install)
    engine.backend_override = Editor()
    result = engine.drive(engine.organize(config, source.id).id)
    assert result.state == State.COMPLETED
    assert result.organization_report.pdf_status == "failed"
    assert "playwright install chromium" in result.organization_report.pdf_error
    assert "Markdown is available" in result.organization_report.pdf_error


@pytest.mark.parametrize("payload", [
    {},
    {"report_markdowns": {"zh": "中文"}},
    {"report_markdowns": {"en": "English"}},
    {"report_markdowns": {"zh": "中文", "en": "   "}},
    {"report_markdowns": {"zh": "中文", "en": "English", "fr": "Français"}},
    {"report_markdowns": {"zh": "中文", "en": "English"}, "report_markdown": "Duplicate"},
    {"report_markdowns": {"zh": "中文", "en": "x" * 400001}},
    {"report_markdown": "Only one language"},
])
def test_bilingual_milestone_rejects_missing_blank_extra_or_conflicting_reports(payload):
    with pytest.raises(ValueError):
        NativeCheckpoint.model_validate({"run_id": "fixture", "task_id": "fixture",
                                         "kind": "organization", **payload})


@pytest.mark.parametrize("kind", ["progress", "stop"])
def test_reports_belong_only_to_an_organization_milestone(kind):
    with pytest.raises(ValueError, match="Only an organization milestone"):
        NativeCheckpoint.model_validate({"run_id": "fixture", "task_id": "fixture", "kind": kind,
                                         "report_markdowns": {"zh": "中文", "en": "English"}})


def test_new_task_rejects_single_language_before_accepting_milestone(reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    run.task_id = "task-fixture"
    with pytest.raises(ValueError, match=r"complete Chinese \(zh\) and English \(en\)"):
        validate_milestone(run, {"run_id": run.id, "task_id": run.task_id,
                                "kind": "organization", "report_markdowns": {"en": "Only one language"}})
    for value in ("Only one language", {"en": "Only one language"}, {"zh": "中文", "en": "English", "fr": "x"}):
        with pytest.raises(ValueError, match=r"complete Chinese \(zh\) and English \(en\)"):
            organization.accept(run, value)
    assert run.organization_report is None


@pytest.mark.parametrize("languages", [["en"], ["zh"], ["zh", "zh"], ["zh", "en", "en"], [], None])
def test_an_organization_context_always_names_both_languages(reviewed, languages):
    config, engine, source = reviewed
    context = engine.organize(config, source.id).organization_context.model_dump()
    with pytest.raises(ValueError):
        OrganizationContext.model_validate(context | {"report_languages": languages})


@pytest.mark.parametrize("failed_language", ["zh", "en"])
def test_failure_of_one_pdf_preserves_other_language_and_both_markdowns(store, reviewed, pdf, monkeypatch,
                                                                      failed_language):
    config, engine, source = reviewed
    engine.backend_override = Editor()
    module = sys.modules["matharcs.organize.pdf"]
    regular = module.render_pdf

    def fail_one_language(markdown, destination, **kwargs):
        marker = "# A readable exposition" if failed_language == "en" else "# 可读的论证"
        if marker in markdown:
            raise RuntimeError("PRIVATE_RENDERER_PATH")
        return regular(markdown, destination, **kwargs)

    monkeypatch.setattr(module, "render_pdf", fail_one_language)
    run = engine.drive(engine.organize(config, source.id).id)
    docs = organization.report_documents(run)
    assert run.state == State.COMPLETED
    ready_language = "zh" if failed_language == "en" else "en"
    assert docs[ready_language].pdf_status == "ready" and docs[failed_language].pdf_status == "failed"
    assert "PRIVATE_RENDERER_PATH" not in json_text(run.organization_report)
    directory = store.run_dir(run.id) / "organized"
    assert (directory / "report.zh.md").exists() and (directory / "report.en.md").exists()
    assert (directory / f"report.{ready_language}.pdf").exists()
    assert not (directory / f"report.{failed_language}.pdf").exists()
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["reports"][failed_language]["pdf"] is None
    assert manifest["reports"][ready_language]["pdf"] == f"report.{ready_language}.pdf"
    hashes = {lang: item.markdown_sha256 for lang, item in docs.items()}
    monkeypatch.setattr(module, "render_pdf", regular)
    retried = engine.export_organized(run.id)
    assert all(item.pdf_status == "ready" for item in organization.report_documents(retried).values())
    assert {lang: item.markdown_sha256 for lang, item in organization.report_documents(retried).items()} == hashes
    assert len(engine.backend_override.calls) == 1


def test_report_helper_checks_both_languages_and_their_integrity(reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    with pytest.raises(ValueError, match="no organized manuscript"):
        organization.report_documents(run)
    organization.accept(run, {"zh": "完整中文论证。", "en": "Complete English exposition."})
    documents = organization.report_documents(run)
    assert list(documents) == ["zh", "en"] and documents["zh"] is run.organization_report
    assert [organization.report_filename(run, language, extension)
            for language in ("zh", "en") for extension in ("md", "pdf")] == [
        "report.zh.md", "report.zh.pdf", "report.en.md", "report.en.pdf"]
    for language, extension in (("fr", "md"), ("en", "html"), ("../en", "md")):
        with pytest.raises(ValueError, match="Unsupported manuscript language or format"):
            organization.report_filename(run, language, extension)
    original = run.organization_report.model_copy(deep=True)
    run.organization_report.translations["en"].markdown = "Modified translation"
    with pytest.raises(ValueError, match="integrity"):
        organization.report_documents(run)
    run.organization_report = original.model_copy(deep=True)
    run.organization_report.markdown += "Modified primary"
    with pytest.raises(ValueError, match="integrity"):
        organization.report_documents(run)
    run.organization_report = original.model_copy(deep=True)
    del run.organization_report.translations["en"]
    with pytest.raises(ValueError, match="missing a required language"):
        organization.report_documents(run)


def test_report_helper_rejects_a_translation_that_duplicates_the_primary_language(reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    organization.accept(run, {"zh": "完整中文论证。", "en": "Complete English exposition."})
    run.organization_report.translations["zh"] = organization.build_document(run, "Duplicate", "zh")
    with pytest.raises(ValueError, match="duplicates"):
        organization.report_documents(run)


def test_bilingual_accept_is_atomic_when_second_report_is_invalid(reviewed):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    organization.accept(run, {"zh": "初稿。", "en": "First draft."})
    original = run.organization_report.model_copy(deep=True)
    with pytest.raises(ValueError, match="nonblank"):
        organization.accept(run, {"zh": "更新的中文。", "en": " "})
    with pytest.raises(ValueError, match="nonblank"):
        organization.accept(run, {"zh": "更新的中文。", "en": "x" * 400001})
    assert run.organization_report == original


def test_accept_stores_the_primary_language_and_its_translation(reviewed):
    config, engine, source = reviewed
    for primary, other in (("zh", "en"), ("en", "zh")):
        run = engine.organize(config, source.id, language=primary)
        organization.accept(run, {"zh": "# 论证\n正文。", "en": "# Exposition\nBody."})
        report = run.organization_report
        assert list(report.translations) == [other]
        assert ("证据声明" in report.markdown) is (primary == "zh")
        assert ("Evidence statement" in report.translations[other].markdown) is (other == "en")
        for document in (report, report.translations[other]):
            assert document.markdown_sha256 == digest(document.markdown) and document.pdf_status == "pending"


def test_collected_manuscript_is_limited_to_latex_text_files_saved_under_paper(store, reviewed, pdf, tmp_path):
    config, engine, source = reviewed
    outside = tmp_path / "outside.tex"
    outside.write_text("PRIVATE_SENTINEL")

    class Author(Editor):
        def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
            paper = workspace / "paper"
            (paper / "figures").mkdir(parents=True)
            (paper / "main.tex").write_text("\\documentclass{article}\\begin{document}证明\\end{document}")
            (paper / "references.bib").write_text("@article{key, title={T}}")
            (paper / "figures/plot.tex").write_text("PRIVATE_SENTINEL")
            (paper / ".hidden.tex").write_text("PRIVATE_SENTINEL")
            (paper / "notes.md").write_text("PRIVATE_SENTINEL")
            (paper / "main.pdf").write_bytes(b"%PDF-1.4 PRIVATE_SENTINEL")
            (paper / "latin1.tex").write_bytes("café".encode("latin-1"))
            (paper / "linked.tex").symlink_to(outside)
            (workspace / "main.tex").write_text("PRIVATE_SENTINEL")
            return super().invoke_native(prompt, directory, workspace, timeout, **kwargs)

    engine.backend_override = Author()
    run = engine.drive(engine.organize(config, source.id).id)
    assert run.state == State.COMPLETED, run.last_error
    exported = store.run_dir(run.id) / "organized/paper"
    assert sorted(path.name for path in exported.iterdir()) == ["main.tex", "references.bib"]
    assert "证明" in (exported / "main.tex").read_text()
    assert set(organization.manuscript_files(store, run)) == {"paper/main.tex", "paper/references.bib"}


def test_linked_paper_directory_is_not_collected(store, reviewed, tmp_path):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "main.tex").write_text("PRIVATE_SENTINEL")
    workspace = store.run_dir(run.id) / "organization-workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "paper").symlink_to(outside, target_is_directory=True)
    assert organization.collect_manuscript(store, run, workspace) == []
    assert organization.manuscript_files(store, run) == {}
    assert not (store.run_dir(run.id) / "organized").exists()
