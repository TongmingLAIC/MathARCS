"""Language-specific exports retain source fidelity and independent PDF status."""

import hashlib
import io
import json
import zipfile

import pytest
from test_organization import formalized as formalized
from test_organization import reviewed as reviewed

from matharcs.models import Phase, State, digest
from matharcs.organize import brief
from matharcs.organize import workflow as organization
from matharcs.organize.downloads import read_report, summary
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import json_text


@pytest.fixture
def bilingual(store, formalized, monkeypatch):
    """A finished manuscript of a Formalize task (and its linked Solve task) with both PDFs."""
    config, engine, solver, formal = formalized
    before = json_text(formal), json_text(solver)
    run = engine.organize(config, formal.id, language="zh")
    organization.accept(run, {"zh": "# 中文报告\n\n尚有证明缺口。", "en": "# English report\n\nThe proof gap remains."})
    run.state, run.phase = State.COMPLETED, Phase.REPORT
    store.save(run, "bilingual_fixture")

    def render(markdown, destination, **kwargs):
        payload = b"%PDF-1.4\n" + hashlib.sha256(markdown.encode()).digest()
        destination.write_bytes(payload)
        return {"warnings": []}

    monkeypatch.setattr("matharcs.organize.pdf.render_pdf", render)
    run = engine.export_organized(run.id)
    assert (json_text(store.load(formal.id)), json_text(store.load(solver.id))) == before
    return run


def test_bilingual_bundle_and_manifest_bind_each_version(store, bilingual):
    metadata = summary(store, bilingual)
    assert metadata["bilingual_complete"] and set(metadata["languages"]) == {"zh", "en"}
    assert all(item["pdf_available"] for item in metadata["reports"].values())
    assert all(item["evidence_statement"] for item in metadata["reports"].values())
    assert metadata["language"] == "zh" and metadata["source_run_id"] == bilingual.organization_context.source_run_id
    documents = organization.report_documents(bilingual)
    candidate = bilingual.candidates[0]
    with zipfile.ZipFile(io.BytesIO(read_report(store, bilingual.id, "bundle"))) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        for language, document in documents.items():
            name = f"report.{language}.md"
            assert archive.read(name).decode() == document.markdown
            assert manifest["reports"][language]["markdown"] == name
            assert manifest["reports"][language]["sha256"] == hashlib.sha256(archive.read(name)).hexdigest()
            assert manifest["reports"][language]["pdf"] == f"report.{language}.pdf"
            assert archive.read(f"report.{language}.pdf") == read_report(store, bilingual.id, "pdf", language)
            assert manifest["reports"][language]["pdf_details"]["sha256"] == hashlib.sha256(
                archive.read(f"report.{language}.pdf")).hexdigest()
            assert manifest["reports"][language]["evidence_statement"]["sha256"] == digest(
                brief.render(bilingual, language))
            # Both languages open with the same recorded facts about the same candidate.
            report = archive.read(name).decode()
            assert report.startswith(brief.MARKER) and candidate.id in report and "KERNEL_REPLAYED" in report
        assert manifest["report"] == manifest["reports"]["zh"]  # The task's primary language.
        assert "report.md" not in archive.namelist() and "report.pdf" not in archive.namelist()
        assert archive.read("report.en.pdf") != archive.read("report.zh.pdf")
        assert "Lean kernel checked the submitted sources" in archive.read("report.en.md").decode()
        assert "Lean 内核已检验所提交的源码" in archive.read("report.zh.md").decode()


def test_download_selects_a_saved_language_and_a_supported_format(store, bilingual, formalized):
    documents = organization.report_documents(bilingual)
    assert read_report(store, bilingual.id, "markdown") == documents["zh"].markdown.encode()
    assert read_report(store, bilingual.id, "markdown", "en") == documents["en"].markdown.encode()
    assert read_report(store, bilingual.id, "pdf") == read_report(store, bilingual.id, "pdf", "zh")
    for format, language, message in (
        ("markdown", "fr", "Language must be zh or en"), ("pdf", "../en", "Language must be zh or en"),
        ("markdown", "", "Language must be zh or en"), ("html", None, "Format must be"),
        ("../report.en.md", None, "Format must be"), ("bundle", "en", "omit language"),
        ("public_bundle", "zh", "omit language"),
    ):
        with pytest.raises(ValueError, match=message):
            read_report(store, bilingual.id, format, language)
    # Neither a source task nor a manuscript that was never written has a download.
    config, engine, _, formal = formalized
    unwritten = engine.organize(config, formal.id)
    for run_id in (formal.id, unwritten.id):
        with pytest.raises(ValueError, match="no organized manuscript yet"):
            read_report(store, run_id, "markdown")
    assert summary(store, formal) is None
    pending = summary(store, unwritten)
    assert pending["languages"] == [] and not pending["bilingual_complete"]
    assert not (pending["markdown_available"] or pending["pdf_available"] or pending["bundle_available"]
                or pending["public_bundle_available"] or pending["handoff_available"])
    assert pending["evidence"] == unwritten.organization_context.evidence


@pytest.mark.parametrize("tamper", ["translated_markdown", "translated_pdf", "translated_pdf_link"])
def test_bilingual_export_refuses_tampering_in_either_language(store, bilingual, tmp_path, tamper):
    if tamper == "translated_markdown":
        bilingual.organization_report.translations["en"].markdown += "Altered conclusion"
        store.save(bilingual, "tampered_translation")
    else:
        path = store.run_dir(bilingual.id) / "organized/report.en.pdf"
        if tamper == "translated_pdf":
            path.write_bytes(b"%PDF-1.4\nchanged")
        else:
            path.unlink()
            private = tmp_path / "outside.pdf"
            private.write_bytes(b"%PDF-1.4\nprivate")
            path.symlink_to(private)
    for format in ("bundle", "markdown" if tamper == "translated_markdown" else "pdf"):
        with pytest.raises(ValueError, match="integrity|unreadable"):
            read_report(store, bilingual.id, format, None if format == "bundle" else "en")


@pytest.mark.parametrize("tamper", ["primary_markdown", "primary_pdf"])
def test_bilingual_export_refuses_tampering_of_the_primary_language(store, bilingual, tamper):
    if tamper == "primary_markdown":
        bilingual.organization_report.markdown = bilingual.organization_report.markdown.replace(
            "Lean 内核已检验所提交的源码", "已由专家确认")
        store.save(bilingual, "tampered_primary")
    else:
        (store.run_dir(bilingual.id) / "organized/report.zh.pdf").write_bytes(b"%PDF-1.4\nchanged")
    formats = ("bundle", "public_bundle", "markdown") if tamper == "primary_markdown" else ("bundle", "pdf")
    for format in formats:
        with pytest.raises(ValueError, match="integrity"):
            read_report(store, bilingual.id, format, None if "bundle" in format else "zh")


def test_pdf_failure_in_one_language_preserves_other_report_and_retry_is_local(store, bilingual, monkeypatch):
    def render(markdown, destination, **kwargs):
        if "# English report" in markdown:
            raise RuntimeError("PRIVATE_RENDERER_DIAGNOSTIC")
        destination.write_bytes(b"%PDF-1.4\nChinese")
        return {}

    monkeypatch.setattr("matharcs.organize.pdf.render_pdf", render)
    monkeypatch.setattr(Orchestrator, "drive", lambda *args: pytest.fail("Local retry must not call a model"))
    before = {language: doc.markdown_sha256 for language, doc in organization.report_documents(bilingual).items()}
    run = Orchestrator(store).export_organized(bilingual.id)
    metadata = summary(store, run)
    assert metadata["reports"]["zh"]["pdf_available"]
    assert not metadata["reports"]["en"]["pdf_available"]
    assert metadata["reports"]["en"]["pdf_status"] == "failed"
    assert "PRIVATE_" not in json.dumps(metadata)
    assert before == {language: doc.markdown_sha256 for language, doc in organization.report_documents(run).items()}
    assert b"English report" in read_report(store, run.id, "markdown", "en")
    with pytest.raises(ValueError, match="not ready"):
        read_report(store, run.id, "pdf", "en")
    with zipfile.ZipFile(io.BytesIO(read_report(store, run.id, "bundle"))) as archive:
        assert {"report.zh.md", "report.en.md", "report.zh.pdf"} <= set(archive.namelist())
        assert "report.en.pdf" not in archive.namelist()
        assert json.loads(archive.read("manifest.json"))["reports"]["en"]["pdf"] is None


def test_export_is_refused_while_the_organization_task_is_still_working(store, formalized):
    config, engine, _, formal = formalized
    run = engine.organize(config, formal.id)
    with pytest.raises(ValueError, match="no organized manuscript to export"):
        engine.export_organized(run.id)
    with pytest.raises(ValueError, match="no organized manuscript to export"):
        engine.export_organized(formal.id)
    organization.accept(run, {"zh": "# 中文报告", "en": "# English report"})
    run.native.active_attempt = "tasks/task-000000000001/attempt-000000000001"
    store.save(run, "fixture_active")
    with pytest.raises(ValueError, match="Wait for the organization task to finish"):
        engine.export_organized(run.id)
