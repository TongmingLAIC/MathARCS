"""Lean artifact visibility does not imply formal verification."""

import pytest
from agents import PASSING, pooled
from test_web import serving

from matharcs.config import Config
from matharcs.formalize.artifacts import (
    MAX_SOURCE_BYTES,
    list_formal_artifacts,
    read_formal_artifact,
)
from matharcs.models import (
    CandidateInput,
    FormalFile,
    FormalSubmission,
    Problem,
    Workflow,
    digest,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.web.service import WebService


def write(root, relative, content="example : 1 = 1 := rfl\n"):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_lists_only_sources_and_project_files(tmp_path):
    write(tmp_path, "workspace/formal/Proof.lean")
    write(tmp_path, "workspace/formal/lean-toolchain", "leanprover/lean4:v4.35.0\n")
    write(tmp_path, "workspace/formal/lakefile.toml", 'name = "proof"\n')
    write(tmp_path, "solve-workspaces/slot-agent-2/Check.lean")
    for excluded in ("workspace/.lake/packages/mathlib/Mathlib/Foo.lean", "workspace/build/Foo.lean", "workspace/.hidden.lean", "workspace/auth.json", "workspace/Proof.olean", "outside.lean",
                     # Frozen inputs and board internals are not a worker's own proof sources.
                     "workspace/source-proof/Source.lean", "workspace/discovery-context/Found.lean",
                     "workspace/research-history/Earlier.lean", "workspace/bulletin/Board.lean",
                     "workspace/outbox/Queued.lean", "workspace/submissions/Milestone.lean",
                     "solve-workspaces/supervisor/shared-checkpoints/Saved.lean",
                     # Only team workspaces of this version are served.
                     "review-workspaces/candidate-example/Check.lean", "organization-workspace/Paper.lean"):
        write(tmp_path, excluded)
    result = list_formal_artifacts(tmp_path)
    assert [item["path"] for item in result["items"]] == [
        "solve-workspaces/slot-agent-2/Check.lean", "workspace/formal/Proof.lean",
        "workspace/formal/lakefile.toml", "workspace/formal/lean-toolchain",
    ]
    assert all(item["downloadable"] for item in result["items"])
    assert not result["truncated"]


def test_lists_and_reads_small_proof_materials_but_not_general_workspace_files(tmp_path):
    permitted = [
        "workspace/proof/Proof.md", "workspace/formal/check.py",
        "workspace/proof/certificates.json", "workspace/proof/data/table.csv",
        "workspace/proof/notes.txt",
        "solve-workspaces/slot-agent-2/proof/Proof.md",
    ]
    excluded = [
        "workspace/notes.md", "workspace/auth.json", "workspace/research/history.json",
        "workspace/proof/.env", "workspace/proof/Proof.olean",
        "workspace/proof/.lake/manifest.json", "workspace/proof/build/table.json",
        "workspace/source-proof/proof.md", "workspace/source-proof/proof/Proof.md",
        "workspace/proof/submissions/milestone.json", "solve-workspaces/proof/Proof.md",
        "review-workspaces/candidate-example/submitted-evidence/proof/Proof.md",
    ]
    for relative in permitted + excluded:
        write(tmp_path, relative, "small proof material\n")
    result = list_formal_artifacts(tmp_path)
    assert [item["path"] for item in result["items"]] == sorted(permitted)
    for relative in permitted:
        assert read_formal_artifact(tmp_path, relative) == b"small proof material\n"
    for relative in excluded:
        with pytest.raises(ValueError):
            read_formal_artifact(tmp_path, relative)


@pytest.mark.parametrize("variant", ["binary", "large", "symlink", "hardlink"])
def test_proof_materials_keep_download_guards(tmp_path, variant):
    path = write(tmp_path, "workspace/proof/certificate.json", "{}")
    if variant == "binary":
        path.write_bytes(b"\0not text")
    elif variant == "large":
        path.write_text("x" * (MAX_SOURCE_BYTES + 1))
    else:
        other = write(tmp_path, "private/certificate.json", "must not be exposed")
        path.unlink()
        if variant == "symlink":
            path.symlink_to(other)
        else:
            path.hardlink_to(other)
    with pytest.raises(ValueError):
        read_formal_artifact(tmp_path, "workspace/proof/certificate.json")


@pytest.mark.parametrize("relative", ["../outside.lean", "/tmp/outside.lean", "workspace/../outside.lean", "workspace/.lake/Dep.lean", "workspace//Proof.lean", "workspace/./Proof.lean", "workspace\\Proof.lean", "workspace/auth.json", "workspace/build/Proof.lean"])
def test_rejects_unapproved_paths(tmp_path, relative):
    with pytest.raises(ValueError):
        read_formal_artifact(tmp_path, relative)


def test_linked_sources_and_directories_are_neither_listed_nor_read(tmp_path):
    root = tmp_path / "run"
    outside = write(tmp_path, "outside/Proof.lean")
    (root / "workspace").mkdir(parents=True)
    (root / "workspace/Symlink.lean").symlink_to(outside)
    (root / "workspace/Hardlink.lean").hardlink_to(outside)
    (root / "workspace/linked").symlink_to(outside.parent, target_is_directory=True)
    assert list_formal_artifacts(root)["items"] == []
    for relative in ("workspace/Symlink.lean", "workspace/Hardlink.lean", "workspace/linked/Proof.lean"):
        with pytest.raises(ValueError):
            read_formal_artifact(root, relative)


def test_list_and_reads_are_bounded(tmp_path, monkeypatch):
    from matharcs.formalize import artifacts

    write(tmp_path, "workspace/Large.lean", "x" * (MAX_SOURCE_BYTES + 1))
    assert list_formal_artifacts(tmp_path)["items"][0]["downloadable"] is False
    with pytest.raises(ValueError, match="1 MB"):
        read_formal_artifact(tmp_path, "workspace/Large.lean")
    write(tmp_path, "workspace/Small.lean")
    monkeypatch.setattr(artifacts, "MAX_FILES", 1)
    result = list_formal_artifacts(tmp_path)
    assert len(result["items"]) == 1 and result["truncated"]
    monkeypatch.setattr(artifacts, "MAX_ENTRIES", 0)
    assert list_formal_artifacts(tmp_path) == {"items": [], "truncated": True}


def test_binary_source_rejected(tmp_path):
    write(tmp_path, "workspace/Binary.lean", "\0secret")
    with pytest.raises(ValueError, match="text"):
        read_formal_artifact(tmp_path, "workspace/Binary.lean")


def test_http_sources_are_downloadable_but_not_verification_evidence(tmp_path):
    service = WebService(tmp_path)
    run = Orchestrator(service.store).create(pooled(Config()), Problem(id="sample", title="Example", statement="1 = 1"), workflow=Workflow.SOLVE)
    folder = service.store.run_dir(run.id)
    source = write(folder, "workspace/formal/Proof.lean")
    with serving(service) as (client, _):
        response = client.get(f"/api/runs/{run.id}")
        data = response.json()
        assert data["candidates"] == []
        assert data["artifacts"]["items"][0]["path"] == "workspace/formal/Proof.lean"
        # A Lean file an agent left in its workspace is not a submission, let alone a checked one.
        assert data["outcome"]["candidate"] is None and data["outcome"]["accepted"] is False
        assert not any(step["reached"] for step in data["outcome"]["ladder"])
        assert data["can_formalize"] is False and data["can_organize"] is False
        response = client.get(f"/api/runs/{run.id}/artifact", params={"path": "workspace/formal/Proof.lean"})
        assert response.status_code == 200
        assert response.text == source.read_text()
        assert response.headers["content-type"].startswith("text/plain")
        assert "attachment" in response.headers["content-disposition"]
        assert "filename*=UTF-8''Proof.lean" in response.headers["content-disposition"]
        write(folder, 'workspace/证明"\r\nX-Bad: yes.lean')
        response = client.get(f"/api/runs/{run.id}/artifact", params={"path": 'workspace/证明"\r\nX-Bad: yes.lean'})
        assert response.status_code == 200
        assert "x-bad" not in response.headers
        assert "%0D%0A" in response.headers["content-disposition"]
        for invalid in ("../config.yaml", "workspace/../../.matharcs/codex-home/auth.json",
                        "workspace/../../.matharcs/codex-accounts/agent/auth.json", "report.md", str(source)):
            response = client.get(f"/api/runs/{run.id}/artifact", params={"path": invalid})
            assert response.status_code == 400
        assert client.get(f"/api/runs/{run.id}/artifact").status_code == 400
        assert client.get(f"/api/runs/{run.id}/artifact?path=a&path=b").status_code == 400
        assert client.get(f"/api/runs/{run.id}/artifact?path=").status_code == 400
        assert client.get("/api/runs/run-000000000000/artifact", params={"path": "workspace/formal/Proof.lean"}).status_code == 400
        assert service.store.load(run.id).candidates == []


FROZEN = "theorem add_zero' (n : Nat) : n + 0 = n := by\n  rfl\n"
ODD_NAME = 'formal/证明"\r\nX-Bad: yes.lean'


def test_http_formal_source_serves_the_frozen_submission_not_the_workspace_file(tmp_path):
    service = WebService(tmp_path)
    config = pooled(Config())
    config.formalize.lean.required = False
    engine = Orchestrator(service.store)
    run = engine.create(config, Problem(id="sample", title="Example", statement="n + 0 = n"), workflow=Workflow.FORMALIZE)
    files = [FormalFile(path=path, size=len(FROZEN.encode()), sha256=digest(FROZEN), content=FROZEN)
             for path in ("formal/Main.lean", ODD_NAME)]
    checked = engine._candidate(
        run, CandidateInput(claim="theorem add_zero' (n : Nat) : n + 0 = n", proof="Lean 4 formalization.",
                            scope="COMPLETE"),
        FormalSubmission(statement="theorem add_zero' (n : Nat) : n + 0 = n", files=files,
                         module_root="formal", declarations=["add_zero'"], receipt=dict(PASSING)),
    )
    informal = engine._candidate(run, CandidateInput(claim="n + 0 = n", proof="By definition."))
    service.store.save(run, "fixture_submission")
    folder = service.store.run_dir(run.id)
    # The agent keeps editing its workspace after submitting; the checked bytes do not move.
    write(folder, "workspace/formal/Main.lean", "theorem changed_later : True := trivial\n")
    with serving(service) as (client, _):
        path = f"/api/runs/{run.id}/formal-source"
        data = client.get(f"/api/runs/{run.id}").json()
        shown = next(item for item in data["candidates"] if item["id"] == checked.id)
        assert shown["formal"]["files"] == [
            {"path": item.path, "size": item.size, "sha256": item.sha256} for item in files]
        assert shown["formal"]["receipt"]["status"] == "KERNEL_REPLAYED"
        assert FROZEN not in client.get(f"/api/runs/{run.id}").text  # Listed, downloaded separately.
        assert next(item for item in data["candidates"] if item["id"] == informal.id)["formal"] is None
        response = client.get(path, params={"candidate": checked.id, "path": "formal/Main.lean"})
        assert response.status_code == 200 and response.text == FROZEN
        assert digest(response.text) == shown["formal"]["files"][0]["sha256"]
        assert response.headers["content-type"].startswith("text/plain")
        assert "attachment" in response.headers["content-disposition"]
        assert "filename*=UTF-8''Main.lean" in response.headers["content-disposition"]
        current = client.get(f"/api/runs/{run.id}/artifact", params={"path": "workspace/formal/Main.lean"})
        assert current.status_code == 200 and "changed_later" in current.text
        response = client.get(path, params={"candidate": checked.id, "path": ODD_NAME})
        assert response.status_code == 200 and response.text == FROZEN
        assert "x-bad" not in response.headers
        assert "%0D%0A" in response.headers["content-disposition"]
        for query in (
            {"candidate": checked.id, "path": "formal/Other.lean"},
            {"candidate": checked.id, "path": "workspace/formal/Main.lean"},
            {"candidate": checked.id, "path": "../config.yaml"},
            {"candidate": informal.id, "path": "formal/Main.lean"},
            {"candidate": "candidate-000000000000", "path": "formal/Main.lean"},
            {"candidate": checked.id}, {"path": "formal/Main.lean"}, {},
            {"candidate": checked.id, "path": "formal/Main.lean", "format": "raw"},
        ):
            assert client.get(path, params=query).status_code == 400, query
        assert client.get(f"{path}?candidate={checked.id}&path=formal/Main.lean&path=formal/Main.lean").status_code == 400
        assert client.post(path, json={}).status_code == 403
        assert client.get("/api/runs/run-000000000000/formal-source",
                          params={"candidate": checked.id, "path": "formal/Main.lean"}).status_code == 400


def test_linked_workspace_root_is_rejected(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    source = write(tmp_path, "personal/Proof.lean")
    (root / "workspace").symlink_to(source.parent, target_is_directory=True)
    assert list_formal_artifacts(root)["items"] == []
    with pytest.raises(ValueError):
        read_formal_artifact(root, "workspace/Proof.lean")


def test_parent_symlink_swapped_after_validation_is_rejected(tmp_path, monkeypatch):
    from matharcs.formalize import artifacts

    root = tmp_path / "run"
    write(root, "workspace/formal/Proof.lean")
    write(tmp_path, "personal/Proof.lean", "must not be served")
    original = artifacts._source_path

    def swapped(root, relative):
        result = original(root, relative)
        (root / "workspace/formal").rename(root / "workspace/old-formal")
        (root / "workspace/formal").symlink_to(tmp_path / "personal", target_is_directory=True)
        return result

    monkeypatch.setattr(artifacts, "_source_path", swapped)
    with pytest.raises(OSError):
        read_formal_artifact(root, "workspace/formal/Proof.lean")
