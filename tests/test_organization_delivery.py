"""Reader handoffs authenticate original bytes; public exports are labeled derivatives."""

import hashlib
import io
import json
import subprocess
import sys
import threading
import zipfile
from contextlib import contextmanager
from urllib.parse import unquote

import httpx
import pytest
from bs4 import BeautifulSoup
from test_organization import add_formal_candidate
from test_organization import formalized as formalized
from test_organization import reviewed as reviewed
from test_organization_bilingual import bilingual as bilingual
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.models import Level, Phase, State
from matharcs.organize import brief
from matharcs.organize import delivery as reader_delivery
from matharcs.organize import workflow as organization
from matharcs.organize.downloads import read_report, summary
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import atomic_write, json_text
from matharcs.web.server import LocalServer
from matharcs.web.service import WebService

HANDOFF = {"handoff/START_HERE.zh.md", "handoff/START_HERE.en.md", "handoff/index.json",
           "handoff/check_files.py", "handoff/files.json"}


@contextmanager
def serving(service):
    """A local server on a free port. Downloads and re-exports need no agent account."""
    server = LocalServer(service, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
            yield client, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def check_files(directory):
    return subprocess.run([sys.executable, "handoff/check_files.py"], cwd=directory,
                          capture_output=True, text=True)


def unpack(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.fixture
def arranged(store, reviewed):
    """A saved manuscript whose source task also holds private state and no PDF yet."""
    config, engine, source = reviewed
    root = store.run_dir(source.id)
    atomic_write(root / "workspace/proof/Main.lean", "-- Frozen proof source\n")
    atomic_write(root / "workspace/proof/.env", "PRIVATE_CREDENTIAL_SENTINEL")
    source.config["backend"]["codex_profile"] = "PRIVATE_CONFIG_SENTINEL"
    source.environment["private"] = "PRIVATE_ENVIRONMENT_SENTINEL"
    store.save(source, "fixture_private_config")
    run = engine.organize(config, source.id, language="en")
    organization.accept(run, {"zh": "# 论述\n\n缺失的引理仍未解决。", "en": "# Exposition\n\nThe missing lemma remains open."})
    run.state, run.phase = State.COMPLETED, Phase.REPORT
    for document in organization.report_documents(run).values():
        document.pdf_status, document.pdf_error = "failed", "Optional renderer is unavailable"
    store.save(run, "fixture_report")
    return run


def test_existing_report_gets_local_handoff_without_model_or_markdown_changes(store, bilingual, monkeypatch):
    old = {language: doc.markdown_sha256 for language, doc in organization.report_documents(bilingual).items()}
    snapshot = json_text(bilingual.organization_context)
    monkeypatch.setattr(Orchestrator, "drive", lambda *a: pytest.fail("No model call for derived handoff"))
    updated = Orchestrator(store).export_organized(bilingual.id)
    assert old == {language: doc.markdown_sha256 for language, doc in organization.report_documents(updated).items()}
    assert snapshot == json_text(updated.organization_context)
    base = store.run_dir(updated.id) / "organized"
    assert all((base / name).is_file() for name in HANDOFF)
    context = updated.organization_context
    materials = sorted(item.path for item in context.files)
    lean = [path for path in materials if path.endswith(".lean")]
    assert len(lean) == 2 and all("/formal-sources/" in path for path in lean)
    for language, order, sources, everything, integrity in (
        ("zh", "## 建议的检查顺序", "## Lean 源码", "## 全部材料", "## 完整性检查"),
        ("en", "## Suggested order of checking", "## Lean sources", "## All materials", "## Integrity check"),
    ):
        entry = (base / f"handoff/START_HERE.{language}.md").read_text()
        # The reader meets the controller's evidence statement before any advice or file list.
        statement = brief.render(updated, language).strip()
        assert statement in entry
        assert entry.index(statement) < entry.index(order) < entry.index(sources) < entry.index(everything)
        assert entry.index(everything) < entry.index(integrity)
        assert "`report.zh.md`" in entry and "`report.en.md`" in entry
        assert "`python handoff/check_files.py`" in entry
        for path in materials:
            assert f"](../materials/{path})" in entry
        assert all(entry.count(f"](../materials/{path})") == 2 for path in lean)
    assert "不验证数学，也不认证新颖性" in (base / "handoff/START_HERE.zh.md").read_text()
    assert "verifies bytes, not mathematics or novelty" in (base / "handoff/START_HERE.en.md").read_text()
    index = json.loads((base / "handoff/index.json").read_text())
    assert index["version"] == reader_delivery.VERSION == "reader-handoff-v4"
    assert (index["source_run_id"], index["source_sha256"], index["problem_sha256"]) == (
        context.source_run_id, context.source_sha256, context.problem_sha256)
    assert index["evidence"] == context.evidence
    assert index["evidence"][0]["candidates"][0]["check"]["status"] == "KERNEL_REPLAYED"
    assert (index["materials"], index["lean_sources"]) == (materials, lean)
    assert (index["omitted"], index["limitations"]) == (context.omitted, context.limitations)
    assert "verifies nothing by itself" in index["scope"]
    described = summary(store, updated)
    assert described["public_bundle_available"] and described["handoff_available"]
    result = check_files(base)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "does not verify mathematics" in result.stdout
    dossier = base / "materials" / context.source_run_id / "dossier.json"
    original = dossier.read_bytes()
    dossier.write_bytes(original.replace(b"KERNEL_REPLAYED", b"EXPERT_APPROVED"))
    result = check_files(base)
    assert result.returncode != 0 and "integrity check failed" in result.stderr
    assert f"materials/{context.source_run_id}/dossier.json" in result.stderr
    dossier.write_bytes(original)
    (base / "handoff/index.json").unlink()
    result = check_files(base)
    assert result.returncode != 0 and "handoff/index.json" in result.stderr
    assert not summary(store, updated)["handoff_available"]


def test_handoff_is_derived_from_the_frozen_context_and_keeps_failed_checks_visible(store, formalized):
    config, engine, solver, formal = formalized
    rejected = add_formal_candidate(store, engine, formal, status="REJECTED", axioms=["sorryAx"],
                                    reason="Selected theorems depend on unapproved axioms or placeholders")
    unchecked = add_formal_candidate(store, engine, formal, status="UNAVAILABLE",
                                     reason="Lean, bubblewrap and prlimit are required; no unsandboxed fallback")
    store.save(formal, "fixture_more_submissions")
    run = engine.organize(config, formal.id)
    frozen_context = json_text(run.organization_context)
    materials = list(organization._read_files(store, run))
    handoff = reader_delivery.build(run, materials)
    assert set(handoff) == HANDOFF - {"handoff/files.json"}  # The caller lists what it actually writes.
    assert handoff == reader_delivery.build(run, materials)
    index = json.loads(handoff["handoff/index.json"])
    checks = {item["id"]: item["check"]["status"] for item in index["evidence"][0]["candidates"]}
    assert checks == {formal.candidates[0].id: "KERNEL_REPLAYED", rejected.id: "REJECTED",
                      unchecked.id: "UNAVAILABLE"}
    assert [item["level"] for item in index["evidence"][0]["candidates"]] == [
        "KERNEL_CHECKED", "CLAIMED", "CLAIMED"]
    for candidate in formal.candidates:
        for item in candidate.formal.files:
            assert f"{formal.id}/formal-sources/{candidate.id}/{item.path}" in index["lean_sources"]
    assert f"{formal.id}/{rejected.formal.receipt['artifact']}" in index["materials"]
    english, chinese = (handoff[f"handoff/START_HERE.{language}.md"].decode() for language in ("en", "zh"))
    assert english.startswith("# Start here: Fixture problem\n") and chinese.startswith("# 阅读入口: Fixture problem\n")
    for entry, label in ((english, "Controller check"), (chinese, "控制器机检")):
        assert f"{label}: REJECTED" in entry.replace("：", ": ") and "sorryAx" in entry
        assert f"{label}: UNAVAILABLE" in entry.replace("：", ": ") and "no unsandboxed fallback" in entry
        assert solver.id in entry and solver.candidates[0].id in entry
    assert english.count("Lean kernel checked the submitted sources") == 1  # Only the checked version.
    assert json_text(run.organization_context) == frozen_context
    with pytest.raises(ValueError, match="frozen organization context"):
        reader_delivery.build(formal, materials)


def test_handoff_links_are_relative_and_untrusted_names_stay_inert(store, reviewed):
    config, engine, source = reviewed
    source.problem.title = "A <b>bold</b> [title](javascript:alert(1)) ![x](https://untrusted.example/i.png) $x$"
    names = ["notes on [brackets](alert(1)).md", "100% (final) #2.md", "空格 与 中文.md"]
    unportable = "lemma 2: [bound](javascript:alert(1)).md"
    for name in [*names, unportable]:
        atomic_write(store.run_dir(source.id) / "workspace/notes" / name, "Notes")
    store.save(source, "fixture_untrusted_names")
    run = engine.organize(config, source.id)
    handoff = reader_delivery.build(run, list(organization._read_files(store, run)))
    materials = {item.path for item in run.organization_context.files}
    assert {f"{source.id}/workspace/notes/{name}" for name in names} <= materials
    # A name no archive can carry is left out with a reason, rather than breaking every bundle later.
    assert not any("lemma 2" in path for path in materials)
    assert any("lemma 2" in reason and "not portable" in reason for reason in run.organization_context.omitted)
    markdown = pytest.importorskip("markdown_it").MarkdownIt("commonmark")
    for language in ("zh", "en"):
        entry = handoff[f"handoff/START_HERE.{language}.md"].decode()
        # Read as an ordinary Markdown viewer would, with raw HTML enabled.
        soup = BeautifulSoup(markdown.render(entry), "html.parser")
        assert not soup.select("script, img, iframe, object, b")
        assert soup.select_one("h1").get_text().endswith(": " + source.problem.title)
        links = {unquote(anchor["href"]): anchor.get_text() for anchor in soup.select("a")}
        # Every link is one captured material, shown under its own literal name.
        assert links == {"../materials/" + path: path for path in materials}
        assert "%20" in entry and "%5B" in entry and "%25" in entry  # Link targets are percent-encoded.
        assert "](javascript" not in entry and "](https://untrusted.example" not in entry


def test_public_bundle_redacts_private_data_preserves_raw_and_maps_hashes(store, bilingual, tmp_path):
    private = "/home/researcher/private/path /Users/researcher/private C:\\Users\\researcher\\private "
    private += "mail@example.test 192.168.10.20 [fd00::1234] https://name:password@proxy.invalid "
    private += "sk-" + "a" * 40
    organization.accept(bilingual, {"zh": "# 报告\n" + private, "en": "# Report\n" + private})
    store.save(bilingual, "private_fixture_report")
    Orchestrator(store).export_organized(bilingual.id)
    raw = read_report(store, bilingual.id, "bundle")
    public = read_report(store, bilingual.id, "public_bundle")
    with zipfile.ZipFile(io.BytesIO(raw)) as original, zipfile.ZipFile(io.BytesIO(public)) as sanitized:
        assert "report.zh.pdf" in original.namelist()
        assert not any(name.endswith(".pdf") for name in sanitized.namelist())
        assert b"/home/researcher" in original.read("report.en.md")
        assert b"/home/researcher" not in sanitized.read("report.en.md")
        for token in [b"mail@example.test", b"192.168.10.20", b"fd00::1234", b"proxy.invalid", b"sk-" + b"a" * 40]:
            assert token not in sanitized.read("report.en.md")
        mapping = json.loads(sanitized.read("public-export.json"))
        assert mapping["original_receipts_apply_to_original_hashes_only"]
        assert any(item["path"] == "report.zh.pdf" for item in mapping["omitted"])
        report = next(item for item in mapping["files"] if item["path"] == "report.en.md")
        assert report["original_sha256"] == hashlib.sha256(original.read("report.en.md")).hexdigest()
        assert report["export_sha256"] == hashlib.sha256(sanitized.read("report.en.md")).hexdigest()
        assert report["redactions"]["home_path"] == 3 and not report["byte_identical"]
        # The evidence statement and untouched Lean sources survive the transformation unchanged.
        assert sanitized.read("report.en.md").decode().startswith(brief.render(bilingual, "en"))
        lean = [name for name in original.namelist() if name.endswith(".lean")]
        assert lean and all(sanitized.read(name) == original.read(name) for name in lean)
        assert all(item["byte_identical"] for item in mapping["files"] if item["path"].endswith(".lean"))
        assert {"PUBLIC_README.md", "public-export.json", *HANDOFF} <= set(sanitized.namelist())
        sanitized.extractall(tmp_path / "public")
    result = check_files(tmp_path / "public")
    assert result.returncode == 0, result.stderr
    # The separate raw evidence and immutable report are untouched.
    assert read_report(store, bilingual.id, "bundle") == raw


def test_public_json_is_valid_private_fields_removed_clean_lean_stays_exact():
    source = {
        "materials/receipt.json": json_text({"refresh_token": "sensitive", "email": "someone@example.test",
            "candidate_sha256": "a" * 64, "plan_type": "pro", "proof": "x + x = 2 * x"}).encode(),
        "materials/Good.lean": b"theorem sample : True := True.intro\n",
        "materials/auth.json": b'{"unknown": "secret"}',
        "materials/blob.md": b"\0binary",
        "materials/invalid.json": b"not json",
    }
    exported = reader_delivery.public_files(source)
    receipt = json.loads(exported["materials/receipt.json"])
    assert receipt["refresh_token"] == receipt["plan_type"] == "REDACTED_PRIVATE_FIELD"
    assert receipt["email"] == "REDACTED_EMAIL"
    assert receipt["candidate_sha256"] == "a" * 64
    assert receipt["proof"] == "x + x = 2 * x"
    assert exported["materials/Good.lean"] == source["materials/Good.lean"]
    assert "materials/auth.json" not in exported
    assert "materials/blob.md" not in exported and "materials/invalid.json" not in exported


def test_public_bundle_rejects_modified_frozen_materials(store, bilingual):
    item = bilingual.organization_context.files[0]
    (store.run_dir(bilingual.id) / "organization-context" / item.path).write_text("tampered")
    with pytest.raises(ValueError, match="modified|limit"):
        read_report(store, bilingual.id, "public_bundle")


def test_public_sanitized_key_collisions_are_blocked():
    value = json.dumps({"one@example.test": 1, "two@example.test": 2}).encode()
    with pytest.raises(ValueError, match="colliding sanitized JSON keys"):
        reader_delivery.public_files({"materials/keys.json": value})


def test_public_sanitized_path_collisions_are_blocked():
    files = {"materials/one@example.test.md": b"a", "materials/two@example.test.md": b"b"}
    with pytest.raises(ValueError, match="colliding sanitized paths"):
        reader_delivery.public_files(files)


def test_sanitize_counts_each_category_and_keeps_public_addresses():
    value = ("/home/alice/notes and alice@example.test at 10.0.0.7, 127.0.0.1 and 8.8.8.8; "
             "Bearer abcdefgh12345678 https://example.org/a?token=SECRETVALUE&page=2 "
             "api_key = sk-live-123456 -----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----")
    cleaned, counts = reader_delivery.sanitize(value)
    for secret in ("alice", "10.0.0.7", "127.0.0.1", "abcdefgh12345678", "SECRETVALUE", "sk-live-123456", "MIIB"):
        assert secret not in cleaned
    assert "8.8.8.8" in cleaned and "page=2" in cleaned
    assert counts["home_path"] == counts["email"] == counts["private_key"] == 1
    assert counts["private_ip"] == 2 and counts["authorization"] == 1 and counts["url_token"] == 1
    assert reader_delivery.sanitize("x + y = 2, see https://example.org/paper") == (
        "x + y = 2, see https://example.org/paper", {})


def test_file_manifest_lists_sorted_bytes_and_never_itself():
    files = {"report.zh.md": "证明".encode(), "handoff/files.json": b"stale", "materials/a.lean": b"theorem a"}
    manifest = json.loads(reader_delivery.file_manifest(files))
    assert manifest["version"] == reader_delivery.VERSION and "not a signature or a proof" in manifest["scope"]
    assert manifest["files"] == [
        {"path": path, "size": len(files[path]), "sha256": hashlib.sha256(files[path]).hexdigest()}
        for path in ("materials/a.lean", "report.zh.md")]


def test_public_http_download_and_local_handoff_refresh_need_no_account_or_model(store, bilingual, monkeypatch):
    monkeypatch.setattr(Orchestrator, "drive", lambda *a: pytest.fail("Export must not call a model"))
    before = {lang: doc.markdown_sha256 for lang, doc in organization.report_documents(bilingual).items()}
    index = store.run_dir(bilingual.id) / "organized/handoff/index.json"
    index.unlink()  # Simulate a completed report exported before handoffs existed.
    service = WebService(store.root)
    with serving(service) as (client, _):
        endpoint = f"/api/runs/{bilingual.id}/organized"
        detail = client.get(f"/api/runs/{bilingual.id}").json()
        assert not detail["organized"]["handoff_available"]
        assert detail["organized"]["public_bundle_available"]
        response = client.get(endpoint + "?format=public_bundle")
        assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
        assert f'filename="{bilingual.id}-manuscript-public-text.zip"' in response.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert {"public-export.json", "handoff/START_HERE.zh.md", "handoff/START_HERE.en.md"} <= set(archive.namelist())
            assert not any(path.endswith(".pdf") for path in archive.namelist())
        english = client.get(endpoint + "?format=markdown&language=en")
        assert english.status_code == 200 and english.text.startswith(brief.MARKER)
        assert f'filename="{bilingual.id}-manuscript.en.md"' in english.headers["content-disposition"]
        assert client.get(endpoint + "?format=pdf&language=zh").content.startswith(b"%PDF-")
        assert client.get(endpoint + "?format=bundle").content == read_report(store, bilingual.id, "bundle")
        for query in ("format=public_bundle&language=zh", "format=public_bundle&language=",
                      "format=public_bundle&language=fr", "format=public_bundle&language=en&language=zh",
                      "format=public_bundle&format=bundle", "format=public_bundle&path=auth.json",
                      "format=markdown&language=fr", "format=html", "language=en", ""):
            invalid = client.get(endpoint + "?" + query)
            assert invalid.status_code == 400
            assert isinstance(invalid.json()["error"], str) and invalid.json()["error"]
        # Same local POST action used by the frontend refresh button retains CSRF protection.
        assert client.post(endpoint, json={}).status_code == 403
        client.headers["X-MathARCS-Token"] = client.get("/api/bootstrap").json()["csrf_token"]
        refreshed = client.post(endpoint, json={})
        assert refreshed.status_code == 200 and refreshed.json()["handoff_available"]
        assert client.post(endpoint, json={"model": "unexpected"}).status_code == 400
    after = store.load(bilingual.id)
    assert before == {lang: doc.markdown_sha256 for lang, doc in organization.report_documents(after).items()}


def test_public_cli_requires_new_output_rejects_language_and_never_overwrites(store, bilingual, tmp_path, monkeypatch):
    monkeypatch.setattr(Orchestrator, "drive", lambda *a: pytest.fail("Export must not call a model"))
    runner = CliRunner()
    arguments = ["--root", str(store.root), "export", bilingual.id, "--format", "public_bundle"]
    missing = runner.invoke(app, arguments)
    assert missing.exit_code != 0 and "requires --output" in missing.output
    destination = tmp_path / "public.zip"
    invalid = runner.invoke(app, [*arguments, "--language", "en", "--output", str(destination)])
    assert invalid.exit_code != 0 and "--language applies to an Organize run's markdown or pdf" in invalid.output
    assert not destination.exists()
    exported = runner.invoke(app, [*arguments, "--output", str(destination)])
    assert exported.exit_code == 0, exported.output
    original = destination.read_bytes()
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        assert "public-export.json" in archive.namelist() and "report.en.md" in archive.namelist()
    repeated = runner.invoke(app, [*arguments, "--output", str(destination)])
    assert repeated.exit_code != 0 and destination.read_bytes() == original
    shown = runner.invoke(app, ["--root", str(store.root), "export", bilingual.id, "--language", "en"])
    assert shown.exit_code == 0 and shown.output.startswith(brief.MARKER)
    unknown = runner.invoke(app, ["--root", str(store.root), "export", bilingual.id, "--language", "fr"])
    assert unknown.exit_code != 0
    source = runner.invoke(app, ["--root", str(store.root), "export",
                                 bilingual.organization_context.source_run_id, "--format", "bundle",
                                 "--output", str(tmp_path / "source.zip")])
    assert source.exit_code != 0 and "applies to Organize runs" in source.output
    assert not (tmp_path / "source.zip").exists()


# Complete material bundles.

def test_bundle_contains_complete_manifest_bound_materials_without_private_state(store, arranged):
    # Unlisted or mutated projections must never be silently used as evidence.
    root = store.run_dir(arranged.id)
    atomic_write(root / "organized/manifest.json", '{"private": "PRIVATE_MANIFEST_SENTINEL"}')
    atomic_write(root / "organized/materials/secret.txt", "PRIVATE_EXTRA_SENTINEL")
    atomic_write(root / "organized/report.en.md", "PRIVATE_REPLACED_REPORT_SENTINEL")
    material = arranged.organization_context.files[0]
    atomic_write(root / "organized/materials" / material.path, "Changed projection")
    before = json_text(store.load(arranged.id))
    bundle = unpack(read_report(store, arranged.id, "bundle"))
    expected = {"report.zh.md", "report.en.md", "manifest.json", *HANDOFF} | {
        "materials/" + item.path for item in arranged.organization_context.files
    }
    assert set(bundle) == expected
    handoff_files = json.loads(bundle["handoff/files.json"])["files"]
    assert {item["path"] for item in handoff_files} == expected - {"handoff/files.json"}
    assert all(item["sha256"] == hashlib.sha256(bundle[item["path"]]).hexdigest() for item in handoff_files)
    manifest = json.loads(bundle["manifest.json"])
    assert manifest["report"]["pdf"] is None and manifest["report"]["markdown"] == "report.en.md"
    assert manifest["materials_prefix"] == "materials/"
    assert manifest["candidate_hashes"] == arranged.organization_context.candidate_hashes
    documents = organization.report_documents(arranged)
    assert {language: bundle[f"report.{language}.md"].decode() for language in documents} == {
        language: document.markdown for language, document in documents.items()}
    assert "an agent's own claim, not accepted by a reviewer" in bundle["report.en.md"].decode()
    full = b"\n".join(bundle.values())
    assert b"PRIVATE_" not in full
    assert b"Frozen proof source" in full
    assert b"Changed projection" not in full
    for item in arranged.organization_context.files:
        assert len(bundle["materials/" + item.path]) == item.size
        assert hashlib.sha256(bundle["materials/" + item.path]).hexdigest() == item.sha256
    assert json_text(store.load(arranged.id)) == before  # No model, database or source changes.


def test_bundle_includes_the_verified_pdf_when_available(store, arranged):
    content = b"%PDF-1.4\nfixture-bytes"
    root = store.run_dir(arranged.id)
    root.joinpath("organized").mkdir(exist_ok=True)
    root.joinpath("organized/report.en.pdf").write_bytes(content)
    arranged.organization_report.pdf_status = "ready"
    arranged.organization_report.pdf_details = {"sha256": hashlib.sha256(content).hexdigest()}
    store.save(arranged, "fixture_pdf")
    bundle = unpack(read_report(store, arranged.id, "bundle"))
    assert bundle["report.en.pdf"] == content and "report.zh.pdf" not in bundle
    manifest = json.loads(bundle["manifest.json"])
    assert manifest["report"]["pdf"] == manifest["reports"]["en"]["pdf"] == "report.en.pdf"
    assert manifest["reports"]["zh"]["pdf"] is None and manifest["reports"]["zh"]["pdf_status"] == "failed"
    assert "report.en.pdf" in {item["path"] for item in json.loads(bundle["handoff/files.json"])["files"]}


def test_bundle_carries_the_collected_latex_manuscript(store, arranged):
    root = store.run_dir(arranged.id)
    atomic_write(root / "organized/paper/main.tex", "\\documentclass{article} % /home/author/draft")
    atomic_write(root / "organized/paper/references.bib", "@article{key, title={T}}")
    atomic_write(root / "organized/paper/notes.md", "PRIVATE_NOT_A_MANUSCRIPT_SENTINEL")
    assert summary(store, arranged)["latex_files"] == ["paper/main.tex", "paper/references.bib"]
    bundle = unpack(read_report(store, arranged.id, "bundle"))
    assert bundle["paper/main.tex"].startswith(b"\\documentclass") and "paper/references.bib" in bundle
    assert "paper/notes.md" not in bundle and b"PRIVATE_" not in b"".join(bundle.values())
    listed = {item["path"] for item in json.loads(bundle["handoff/files.json"])["files"]}
    assert {"paper/main.tex", "paper/references.bib"} <= listed
    public = unpack(read_report(store, arranged.id, "public_bundle"))
    assert public["paper/references.bib"] == bundle["paper/references.bib"]
    assert b"/home/author" not in public["paper/main.tex"] and b"REDACTED_HOME_PATH" in public["paper/main.tex"]


def test_bundles_are_deterministic_and_carry_no_local_metadata(store, bilingual):
    for format in ("bundle", "public_bundle"):
        first = read_report(store, bilingual.id, format)
        assert read_report(store, bilingual.id, format) == first
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            assert archive.testzip() is None
            names = archive.namelist()
            assert len(names) == len(set(names))
            for entry in archive.infolist():
                assert entry.date_time == (1980, 1, 1, 0, 0, 0)
                assert entry.external_attr == 0o600 << 16
                assert not entry.filename.startswith("/") and ".." not in entry.filename.split("/")
    # A later local re-export reproduces the same bytes: nothing depends on when it was built.
    before = {format: read_report(store, bilingual.id, format) for format in ("bundle", "public_bundle")}
    again = Orchestrator(store).export_organized(bilingual.id)
    assert again.revision > bilingual.revision
    assert before == {format: read_report(store, again.id, format) for format in ("bundle", "public_bundle")}


@pytest.mark.parametrize("tamper", ["material", "candidate", "problem", "pdf"])
def test_bundle_rejects_modified_frozen_evidence_and_report_bytes(store, arranged, tamper):
    if tamper == "material":
        item = arranged.organization_context.files[0]
        target = store.run_dir(arranged.id) / "organization-context" / item.path
        target.write_bytes(b"Changed dossier")
    elif tamper == "candidate":
        arranged.candidates[0].level = Level.TEAM_ACCEPTED
        store.save(arranged, "fixture_tampering")
    elif tamper == "problem":
        arranged.problem.statement = "A weaker problem."
        store.save(arranged, "fixture_tampering")
    else:
        root = store.run_dir(arranged.id)
        atomic_write(root / "organized/report.en.pdf", "%PDF-1.4\nchanged")
        arranged.organization_report.pdf_status = "ready"
        arranged.organization_report.pdf_details = {"sha256": "0" * 64}
        store.save(arranged, "fixture_tampering")
    for format in ("bundle", "public_bundle"):
        with pytest.raises(ValueError, match="modified|integrity|no longer matches"):
            read_report(store, arranged.id, format)


def test_bundle_rejects_linked_materials_and_count_overflow(store, arranged, tmp_path):
    item = arranged.organization_context.files[0]
    target = store.run_dir(arranged.id) / "organization-context" / item.path
    target.unlink()
    outside = tmp_path / "private-source.txt"
    outside.write_text("PRIVATE_SENTINEL")
    target.symlink_to(outside)
    with pytest.raises((ValueError, OSError)):
        read_report(store, arranged.id, "bundle")
    arranged.organization_context.files = [item] * (organization.MAX_FILES + 1)
    store.save(arranged, "fixture_bad_manifest")
    with pytest.raises(ValueError, match="file count or size"):
        read_report(store, arranged.id, "bundle")


@pytest.mark.parametrize("path", ["../outside.md", "/absolute.md", "nested/../../outside.md", "a\\b.md", ""])
def test_bundle_never_reads_material_paths_outside_the_frozen_context(store, arranged, path):
    (store.run_dir(arranged.id) / "outside.md").write_text("PRIVATE_SENTINEL")
    item = arranged.organization_context.files[0].model_copy(update={"path": path, "size": 16})
    arranged.organization_context.files.append(item)
    store.save(arranged, "fixture_bad_path")
    for format in ("bundle", "public_bundle"):
        with pytest.raises((ValueError, OSError)):
            read_report(store, arranged.id, format)
