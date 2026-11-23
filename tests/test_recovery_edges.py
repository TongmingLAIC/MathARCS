import pytest
from agents import STATEMENT, AssistantBackend, TeamBackend

from matharcs.models import Phase, Problem, State, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.tooling.sources import WebTools

FOUND = {"id": "p1", "title": "A problem", "statement": "Prove X.", "status": "UNKNOWN"}
OUTCOME = {
    Workflow.SOLVE: "Solve concluded: the supervisor accepted a complete proof (a team review, "
                    "not a formal verification)",
    Workflow.FIND: "Discovery complete; choose a problem from the shortlist to solve",
    Workflow.ORGANIZE: "Manuscript organized; the evidence level of each result is unchanged",
}


def identity():
    return Problem(id="identity", title="Identity", statement=STATEMENT)


@pytest.mark.parametrize("workflow", list(OUTCOME))
def test_crash_during_report_generation_resumes_without_model_call(store, config, monkeypatch, workflow):
    if workflow == Workflow.SOLVE:
        backend = TeamBackend()
        engine = Orchestrator(store, backend)
        run = engine.create(config, identity(), workflow=workflow)
    elif workflow == Workflow.FIND:
        config.find.fetch_sources = False
        backend = AssistantBackend(
            {"kind": "selection", "summary": "One candidate.", "problem": FOUND, "shortlist": [FOUND]})
        engine = Orchestrator(store, backend)
        run = engine.create(config, workflow=workflow)
    else:
        from matharcs.organize import pdf

        def no_renderer(*args, **kwargs):
            raise pdf.PDFRenderError("PDF rendering is outside this fixture.")

        monkeypatch.setattr(pdf, "render_pdf", no_renderer)
        solver = Orchestrator(store, TeamBackend())
        source = solver.drive(solver.create(config, identity(), workflow=Workflow.SOLVE).id)
        backend = AssistantBackend({"kind": "organization", "summary": "Written.",
                                    "report_markdowns": {"zh": "# 恒等式\n\n正文。", "en": "# An identity\n\nBody."}})
        engine = Orchestrator(store, backend)
        run = engine.organize(config, source.id)
    original = store.save
    interrupted = []

    def fail_after_reporting_checkpoint(run, event, **kwargs):
        original(run, event, **kwargs)
        if event == "reporting" and not interrupted:
            interrupted.append(True)
            raise KeyboardInterrupt

    monkeypatch.setattr(store, "save", fail_after_reporting_checkpoint)
    run = engine.drive(run.id)
    assert run.state == State.PAUSED
    assert run.phase == Phase.REPORT
    rounds, calls = run.iteration, len(backend.calls)
    assert rounds == calls == (3 if workflow == Workflow.SOLVE else 1)
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED
    assert resumed.iteration == rounds and len(backend.calls) == calls
    # The outcome was fixed when the work ended; the interruption notice does not replace it.
    assert resumed.stop_reason == OUTCOME[workflow]
    root = store.run_dir(run.id)
    assert (root / "report.md").is_file()
    if workflow == Workflow.SOLVE:
        assert resumed.native.solve_team.campaign.accepted_candidate_id == resumed.candidates[-1].id
    elif workflow == Workflow.FIND:
        assert [item.id for item in resumed.shortlist] == ["p1"]
    else:
        # The export that was cut short is what the resume completes.
        assert (root / "organized/report.zh.md").is_file() and (root / "organized/report.en.md").is_file()
        assert "An identity" in resumed.organization_report.translations["en"].markdown


def test_arxiv_api_uses_documented_endpoint_and_retains_evidence(tmp_path, monkeypatch):
    calls = []

    def fetch(self, url, *, check_robots=True):
        calls.append((url, check_robots))
        return (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/1</id><title>Paper</title></entry></feed>',
            url,
        )

    monkeypatch.setattr(WebTools, "_request", fetch)
    from matharcs.config import ToolConfig

    result = WebTools(tmp_path, ToolConfig()).search('"additive combinatorics"', 2)
    assert calls[0][0].startswith("https://export.arxiv.org/api/query?")
    assert calls[0][1] is False  # API policy; ordinary web_fetch retains robots checks.
    assert result["results"][0]["artifact"]
    assert result["results"][0]["sha256"]
    assert (tmp_path / result["artifact"]).exists()
