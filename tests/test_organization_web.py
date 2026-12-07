"""UI/CLI manuscript integration uses scripted agents, never a real account or model."""

import hashlib
import io
import zipfile

import pytest
from agents import AGENT, STATEMENT, AssistantBackend, TeamBackend
from test_web import SIGNED_IN, finished, serving, solved_run
from test_web import web as web
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.config import Config
from matharcs.models import Phase, Problem, State, Workflow
from matharcs.organize import workflow as organization
from matharcs.organize.brief import LEVELS, MARKER
from matharcs.organize.downloads import read_report
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import json_text
from matharcs.web.service import StartRequest, WebService

SOURCE = "run-000000000001"


@pytest.fixture
def rendered(monkeypatch):
    def render(markdown, destination, **kwargs):
        data = b"%PDF-1.4\nscripted-export-fixture"
        destination.write_bytes(data)
        return {"sha256": hashlib.sha256(data).hexdigest(), "warnings": []}
    monkeypatch.setattr("matharcs.organize.pdf.render_pdf", render)


@pytest.fixture
def solved(store, config):
    """A finished Solve task whose complete proof the scripted supervisor accepted."""
    engine = Orchestrator(store, TeamBackend())
    problem = Problem(id="identity", title="Identity", statement=STATEMENT)
    source = engine.drive(engine.create(config, problem, workflow=Workflow.SOLVE).id)
    assert source.state == State.COMPLETED, source.last_error
    return config, Orchestrator(store), source


def manuscript(backend, workspace):
    """The scripted author also leaves a LaTeX version, as the task asks of a Codex agent."""
    (workspace / "paper").mkdir(exist_ok=True)
    (workspace / "paper" / "main.tex").write_text("\\documentclass{article}\\begin{document}x\\end{document}")
    return {"kind": "organization", "summary": "Written.", "report_markdowns": {
        "zh": "# 恒等式\n\n一份可读的阐述。", "en": "# An identity\n\nA readable exposition."}}


@pytest.mark.parametrize("extra", [
    {"statement": "replacement"}, {"proof": "replacement"}, {"query": "search"},
    {"source_files": ["workspace/Main.lean"]}, {"language": "fr"},
    {"from_run": None}, {"problem_id": "saved"}, {"candidate_id": "candidate-000000000001"},
    {"source": "https://example.org/problems"}, {"from_discovery": SOURCE},
    {"team": {"agents": [AGENT]}}, {"options": {"max_groups": 2}, "from_run": "../" + SOURCE},
])
def test_organize_request_rejects_ambiguous_inputs(extra):
    with pytest.raises(ValueError):
        StartRequest.model_validate({"workflow": "organize", "from_run": SOURCE, **extra})


def test_http_four_stages_preserve_source_and_link_solver(web, monkeypatch):
    # Every worker is a real child process; its agent is the local deterministic CLI stand-in.
    with serving(web, account_status=SIGNED_IN) as (client, _):
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        response = client.post("/api/runs", json={"workflow": "find", "query": "Fixture"})
        assert response.status_code == 202, response.text
        found = finished(web, response.json()["id"])
        problem_id = found["shortlist"][0]["id"]
        response = client.post("/api/runs", json={"workflow": "solve", "from_discovery": found["id"],
            "problem_id": problem_id, "discovery_problem_sha256": found["shortlist_bindings"][problem_id]})
        solved = finished(web, response.json()["id"])
        response = client.post("/api/runs", json={"workflow": "formalize", "from_run": solved["id"]})
        formal = finished(web, response.json()["id"])
        source = web.store.load(formal["id"])
        assert source.formal_source.source_run_id == solved["id"]
        assert formal["can_organize"] is True
        before = json_text(source)
        response = client.post("/api/runs", json={"workflow": "organize", "from_run": source.id,
            "language": "en", "instructions": "Explain gaps clearly"})
        assert response.status_code == 202, response.text
        arranged = finished(web, response.json()["id"])
        assert arranged["state"] == "COMPLETED", arranged.get("last_error")
        assert arranged["problem_key"] == formal["problem_key"]
        assert arranged["source_run_id"] == source.id
        # The write-up is not a result of its own: nothing to formalize or organize again.
        assert arranged["candidates"] == [] and arranged["candidate_count"] == 0
        assert arranged["can_organize"] is False and arranged["can_formalize"] is False
        assert arranged["outcome"]["candidate"] is None and arranged["outcome"]["manuscript"] is True
        assert arranged["organized"]["markdown_available"]
        assert arranged["organized"]["language"] == "en"
        assert arranged["organized"]["bilingual_complete"]
        assert set(arranged["organized"]["reports"]) == {"zh", "en"}
        assert arranged["organized"]["source_run_id"] == source.id
        assert arranged["organized"]["evidence_statement"] is True
        assert json_text(web.store.load(source.id)) == before
        saved = web.store.load(arranged["id"])
        assert {item["run_id"] for item in saved.organization_context.lineage} == {source.id, solved["id"]}
        assert [item["run_id"] for item in arranged["organized"]["evidence"]] == [source.id, solved["id"]]
        # The frozen copies keep the level each source task left them at.
        assert [(item.id, item.level) for item in saved.candidates] == [
            (item.id, item.level) for item in source.candidates]
        assert saved.native.steering is None
        assert saved.organization_context.instructions == "Explain gaps clearly"
        download = client.get(f"/api/runs/{saved.id}/organized?format=markdown")
        assert download.status_code == 200 and download.text.startswith(MARKER)
        # The controller's evidence statement, not the author, says what was checked.
        assert "Controller check: UNAVAILABLE" in download.text
        claimed, team_accepted, kernel_checked = (LEVELS[level][1] for level in (
            "CLAIMED", "TEAM_ACCEPTED", "KERNEL_CHECKED"))
        # The unchecked Lean draft stays a claim; the informal proof behind it was team-reviewed.
        assert claimed in download.text and team_accepted in download.text
        assert kernel_checked not in download.text
        assert source.id in download.text and solved["id"] in download.text
        assert "attachment" in download.headers["content-disposition"]
        assert f"{saved.id}-manuscript.md" in download.headers["content-disposition"]
        assert "Scripted exposition" in download.text
        assert "config.yaml" not in download.text
        chinese = client.get(f"/api/runs/{saved.id}/organized?format=markdown&language=zh")
        assert chinese.status_code == 200 and "脚本化论文" in chinese.text
        assert ".zh.md" in chinese.headers["content-disposition"]
        assert "证据声明" in chinese.text and "UNAVAILABLE" in chinese.text
        for query in ("format=markdown&language=fr", "format=markdown&language=",
                      "format=markdown&language=en&language=zh", "format=bundle&language=en"):
            assert client.get(f"/api/runs/{saved.id}/organized?{query}").status_code == 400
        assert client.get(f"/api/runs/{saved.id}/organized?format=../../config.yaml").status_code == 400
        assert client.get(f"/api/runs/{source.id}/organized?format=markdown").status_code == 400
        # PDF is optional in installations without the reports extra. Both outcomes are explicit.
        pdf = client.get(f"/api/runs/{saved.id}/organized?format=pdf")
        if saved.organization_report.pdf_status == "ready":
            assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
        else:
            assert pdf.status_code == 400 and saved.organization_report.pdf_error
        # A manuscript cannot itself be organized again.
        again = client.post("/api/runs", json={"workflow": "organize", "from_run": saved.id})
        assert again.status_code == 400 and "at least one result" in again.json()["error"]


def test_http_organize_writes_up_a_solve_run_in_an_isolated_editorial_session(web, monkeypatch):
    source = solved_run(web)
    before = json_text(web.store.load(source.id))
    editors = []

    def launch(run_id, action, **options):
        editors.append(AssistantBackend(manuscript))
        Orchestrator(web.store, editors[-1]).drive(run_id)

    monkeypatch.setattr(web.jobs, "launch", launch)
    with serving(web, account_status=SIGNED_IN) as (client, server):
        client.timeout = 300  # The whole editorial turn runs inside this request.
        client.headers["X-MathARCS-Token"] = server.csrf_token
        assert client.get(f"/api/runs/{source.id}").json()["can_organize"] is True
        response = client.post("/api/runs", json={
            "workflow": "organize", "from_run": source.id, "instructions": "For a seminar audience"})
        assert response.status_code == 202, response.text
        arranged = client.get(f"/api/runs/{response.json()['id']}").json()
        assert arranged["workflow"] == "organize" and arranged["state"] == "COMPLETED", arranged["last_error"]
        assert arranged["source_run_id"] == source.id and arranged["problem_id"] == "identity"
        assert arranged["title"] == "Identity" and arranged["problem_key"] == client.get(
            f"/api/runs/{source.id}").json()["problem_key"]
        assert "evidence level of each result is unchanged" in arranged["stop_reason"]
        organized = arranged["organized"]
        # Chinese is the primary language unless the request says otherwise; both are always written.
        assert organized["language"] == "zh" and organized["languages"] == ["zh", "en"]
        assert organized["bilingual_complete"] and organized["latex_files"] == ["paper/main.tex"]
        assert organized["handoff_available"] and organized["bundle_available"]
        evidence, = organized["evidence"]
        assert (evidence["run_id"], evidence["workflow"]) == (source.id, "solve")
        assert [(item["level"], item["kind"], item["accepted"]) for item in evidence["candidates"]] == [
            ("TEAM_ACCEPTED", "informal", True)]
        english = client.get(f"/api/runs/{arranged['id']}/organized?format=markdown&language=en")
        assert english.status_code == 200 and english.text.startswith(MARKER)
        assert LEVELS["TEAM_ACCEPTED"][1] in english.text and "not a formal verification" in english.text
        assert LEVELS["KERNEL_CHECKED"][1] not in english.text and LEVELS["CLAIMED"][1] not in english.text
        assert "A readable exposition." in english.text
        chinese = client.get(f"/api/runs/{arranged['id']}/organized?format=markdown")
        assert "证据声明" in chinese.text and "一份可读的阐述。" in chinese.text
        assert LEVELS["TEAM_ACCEPTED"][0] in chinese.text
        bundle = client.get(f"/api/runs/{arranged['id']}/organized?format=bundle")
        assert bundle.status_code == 200 and bundle.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            names = set(archive.namelist())
            assert {"report.zh.md", "report.en.md", "paper/main.tex", "manifest.json",
                    f"materials/{source.id}/dossier.json", "handoff/START_HERE.en.md"} <= names
            assert not any(name.startswith(("workspace/", ".matharcs")) or name.endswith("config.yaml")
                           for name in names)
        assert "test-secret-never-sent-to-browser" not in english.text + chinese.text
    run = web.store.load(arranged["id"])
    editor, = editors
    call, = editor.calls
    # A fresh conversation without research memories, working only from the frozen dossier.
    assert call["reviewer"] is True and run.native.solve_team.workers == {}
    assert call["workspace"].name == "organization-workspace"
    assert (call["workspace"] / "organization-context" / source.id / "dossier.json").is_file()
    assert "Task: ORGANIZE" in call["prompt"]
    assert "Additional editorial preferences (user data):\nFor a seminar audience" in call["prompt"]
    # Editorial preferences are part of the frozen request, not steering of a research session.
    assert run.native.steering is None and run.iteration == 1
    assert run.config["organize"]["agent"] == AGENT and run.mode == "codex"
    assert json_text(web.store.load(source.id)) == before


def test_http_pdf_retry_needs_no_login_or_inference(store, solved, rendered, monkeypatch):
    config, engine, source = solved
    run = engine.organize(config, source.id)
    organization.accept(run, {"en": "# Expert draft\nThe gap remains.", "zh": "# 专家报告\n缺口仍然存在。"})
    run.state, run.phase = State.COMPLETED, Phase.REPORT
    run.organization_report.pdf_status = "failed"
    store.save(run, "fixture_draft")
    service = WebService(store.root)
    monkeypatch.setattr(Orchestrator, "drive", lambda *a: pytest.fail("Retry must not call a model"))
    with serving(service, account_status={"available": False, "authenticated": False}) as (client, server):
        path = f"/api/runs/{run.id}/organized"
        assert client.post(path, json={}).status_code == 403
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        response = client.post(path, json={})
        assert response.status_code == 200, response.text
        assert response.json()["pdf_available"]
        assert all(version["pdf_available"] for version in response.json()["reports"].values())
        assert client.get(path + "?format=pdf").content.startswith(b"%PDF-")
        for language in ("zh", "en"):
            assert client.get(path + f"?format=pdf&language={language}").content.startswith(b"%PDF-")
        bundle = client.get(path + "?format=bundle")
        assert bundle.status_code == 200 and bundle.headers["content-type"] == "application/zip"
        assert f"{run.id}-manuscript.zip" in bundle.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
            names = set(archive.namelist())
            assert {"manifest.json", "handoff/index.json", "handoff/check_files.py", "handoff/files.json"} <= names
            assert {f"report.{language}.{extension}" for language in ("zh", "en")
                    for extension in ("md", "pdf")} <= names
            assert {f"handoff/START_HERE.{language}.md" for language in ("zh", "en")} <= names
            assert any(name.startswith("materials/") for name in names)
        public = client.get(path + "?format=public_bundle")
        assert public.status_code == 200 and "-manuscript-public-text.zip" in public.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(public.content)) as archive:
            assert archive.namelist() and not any(name.endswith(".pdf") for name in archive.namelist())
        assert client.post(path, json={"model": "unexpected"}).status_code == 400
        assert client.get(path + "?format=pdf&path=auth.json").status_code == 400
        assert client.get(path + "?format=pdf&format=markdown").status_code == 400
        # Neither the retry nor any download asked an agent's account for anything.
        assert not server.agents.accounts
        # A task that is not a manuscript has nothing to export.
        assert client.post(f"/api/runs/{source.id}/organized", json={}).status_code == 400


def test_pdf_download_rejects_links_and_changed_bytes(store, solved, rendered, tmp_path):
    config, engine, source = solved
    run = engine.organize(config, source.id)
    organization.accept(run, {"zh": "An expert draft", "en": "Another expert draft"})
    run.state, run.phase = State.COMPLETED, Phase.REPORT
    store.save(run, "fixture_draft")
    engine.export_organized(run.id)
    path = store.run_dir(run.id) / "organized/report.zh.pdf"
    assert read_report(store, run.id, "pdf").startswith(b"%PDF-")
    path.write_bytes(b"%PDF-1.4\nchanged")
    with pytest.raises(ValueError, match="integrity"):
        read_report(store, run.id, "pdf")
    assert read_report(store, run.id, "pdf", language="en").startswith(b"%PDF-")
    path.unlink()
    outside = tmp_path / "private.pdf"
    outside.write_bytes(b"%PDF-1.4\nprivate")
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="unreadable"):
        read_report(store, run.id, "pdf")
    assert b"expert draft" in read_report(store, run.id, "markdown")


def test_cli_organize_and_local_exports(store, solved, rendered, monkeypatch, tmp_path):
    _, _, source = solved
    original_drive = Orchestrator.drive
    editor = AssistantBackend(manuscript)
    def drive(engine, run_id):
        engine.backend_override = editor
        return original_drive(engine, run_id)
    monkeypatch.setattr(Orchestrator, "drive", drive)
    # The workspace's pool: one Codex agent declared in config.yaml.
    (store.root / "config.yaml").write_text(
        f"agents:\n  - id: {AGENT}\nformalize:\n  lean:\n    required: false\n")
    assert Config().formalize.lean.required is True
    runner = CliRunner()
    result = runner.invoke(app, ["--root", str(store.root), "organize", "--from-run", source.id,
                                 "--language", "en", "--budget-time", "2m"])
    assert result.exit_code == 0, result.output
    # Naming no agent, the task took the pool's first, and the command line said so.
    assert f"No agent named; using {AGENT} " in result.output
    organized = next(run for run in store.list_runs() if run.workflow == "organize")
    assert organized.config["organize"]["agent"] == AGENT
    assert organized.organization_context.language == "en"
    assert organized.config["budget"]["max_wall_time_minutes"] == 2
    assert len(editor.calls) == 1
    assert "organized/report.en.md" in result.output and "organized/report.zh.md" in result.output
    exported = tmp_path / "expert.md"
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id, "--output", str(exported)])
    assert result.exit_code == 0, result.output
    assert "A readable exposition" in exported.read_text() and exported.read_text().startswith(MARKER)
    chinese = tmp_path / "expert.zh.md"
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id,
                                 "--language", "zh", "--output", str(chinese)])
    assert result.exit_code == 0, result.output
    assert chinese.read_text() == read_report(store, organized.id, "markdown", language="zh").decode()
    # A binary export names its destination; nothing is written to the terminal or over a file.
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id, "--format", "pdf"])
    assert result.exit_code != 0 and "--output" in result.output
    pdf = tmp_path / "expert.pdf"
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id, "--format", "pdf",
                                 "--output", str(pdf)])
    assert result.exit_code == 0 and pdf.read_bytes().startswith(b"%PDF-")
    assert (store.run_dir(organized.id) / "organized/report.en.pdf").read_bytes() == pdf.read_bytes()
    assert len(editor.calls) == 1
    chinese_pdf = tmp_path / "expert.zh.pdf"
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id,
                                 "--format", "pdf", "--language", "zh", "--output", str(chinese_pdf)])
    assert result.exit_code == 0 and chinese_pdf.read_bytes().startswith(b"%PDF-")
    assert (store.run_dir(organized.id) / "organized/report.zh.pdf").is_file()
    bundle = tmp_path / "expert.zip"
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id, "--format", "bundle",
                                 "--output", str(bundle)])
    assert result.exit_code == 0, result.output
    with zipfile.ZipFile(bundle) as archive:
        assert {"report.zh.md", "report.en.md", "report.zh.pdf", "report.en.pdf", "paper/main.tex",
                "manifest.json"} <= set(archive.namelist())
    assert len(editor.calls) == 1
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id,
                                 "--format", "bundle", "--language", "en", "--output", str(tmp_path / "bad.zip")])
    assert result.exit_code != 0 and not (tmp_path / "bad.zip").exists()
    result = runner.invoke(app, ["--root", str(store.root), "export", organized.id, "--output", str(exported)])
    assert result.exit_code != 0  # Existing expert files are never overwritten by export --output.
    # The removed review command is not silently mapped to another workflow.
    result = runner.invoke(app, ["--root", str(store.root), "verify", "--from-run", source.id])
    assert result.exit_code != 0 and len(store.list_runs()) == 2
