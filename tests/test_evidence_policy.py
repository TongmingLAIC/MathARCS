"""Negative controls: URLs, search claims and agreeable source labels are insufficient."""

import json

import pytest
from agents import pooled

from matharcs.config import Config
from matharcs.find.literature import collect_sources, snapshot
from matharcs.find.policy import assess_problem, normalized
from matharcs.models import (
    CandidateInput,
    Citation,
    Level,
    LiteratureSearch,
    PriorResultComparison,
    Problem,
    Workflow,
    digest,
    now,
)
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.tooling.sources import WebTools


def citations():
    return [
        Citation(url="https://example.org/problem", role="ORIGINAL_STATEMENT",
                 locator="Question 1", excerpt="For every n, P(n)?", explanation="Exact original statement."),
        Citation(url="https://example.org/problem", role="EXPLICIT_OPEN",
                 locator="Status", excerpt="Question 1 remains open.", explanation="Maintained status label."),
    ]


def records(cites=None):
    cites = cites or citations()
    return [{
        "record_kind": "source_snapshot", "status": "OK", "requested_url": c.url,
        "url": c.url, "retrieved_at": now(), "artifact": "literature/source.txt", "sha256": "a" * 64,
        "excerpt_hashes": [digest(normalized(x.excerpt)) for x in cites if x.url == c.url],
    } for c in cites] + [{"status": "OK", "query": "P(n) solution erratum equivalent theorem", "retrieved_at": now()}]


def problem():
    return Problem(id="test", title="Question", statement="For every n, P(n)?", status="OPEN",
                   source_url="https://example.org/problem", citations=citations(),
                   literature_search=LiteratureSearch(
                       queries=["P(n) solution erratum equivalent theorem"],
                       conclusion="Compared original question and later search results; limited assessment.",
                   ))


def comparison(citation):
    return PriorResultComparison(
        id="prior-even", source_url=citation.url, locator=citation.locator,
        prior_assumptions="n is an even natural number", candidate_assumptions="n is any natural number",
        prior_conclusion="P(n) holds for even n", candidate_conclusion="P(n) holds for every n",
        relation="DIFFERENT", reasoning="The cited theorem says nothing about odd n; its domain is strictly narrower.",
    )


def find_run(store, config=None):
    """Sources are retrieved for the shortlist of a Find task.

    The pool agent is seated after the caller's edits, so the route the task pins carries them.
    """
    return Orchestrator(store).create(pooled(config or Config()), workflow=Workflow.FIND)


def test_one_checked_primary_source_can_support_a_limited_open_assessment():
    checked = assess_problem(problem(), records())
    assert checked.status == "OPEN"
    assert checked.evidence_assessment.supported
    assert len(checked.status_evidence) == 1  # Counting domains is not the policy.


def test_general_search_limits_remain_visible_without_claiming_exhaustiveness():
    from matharcs.telemetry.reporting import source_assessment

    p = problem()
    p.literature_search.limitations = ["English-language indexed sources checked; unindexed work may exist."]
    checked = assess_problem(p, records())
    assert checked.status == "OPEN"
    assert checked.evidence_assessment.supported
    assert checked.evidence_assessment.limitations == p.literature_search.limitations
    assert p.literature_search.limitations[0] in source_assessment(checked.evidence_assessment)


@pytest.mark.parametrize("missing", ["quote", "search", "specific_gap"])
def test_declaring_search_limits_never_overrides_missing_evidence(missing):
    p, observed = problem(), records()
    p.literature_search.limitations = ["Search is not exhaustive."]
    if missing == "quote":
        p.citations[1].excerpt = "The model's paraphrase, absent from the source"
    elif missing == "search":
        observed = observed[:-1]
    else:
        p.literature_search.unresolved = ["A possible later solution has not been read."]
    checked = assess_problem(p, observed)
    assert checked.status == "UNKNOWN"
    assert checked.evidence_assessment.reasons
    assert checked.evidence_assessment.limitations == ["Search is not exhaustive."]


def test_uncompared_prior_result_blocks_open_even_without_a_declared_gap():
    p = problem()
    p.literature_search.limitations = ["Some equivalent terminology may be missing."]
    p.citations.append(Citation(
        url="https://example.org/related", role="PRIOR_RESULT", locator="Theorem 3",
        excerpt="A related theorem.", explanation="Its implication for this question is unclear.",
        relation="UNKNOWN",
    ))
    checked = assess_problem(p, records(p.citations))
    assert checked.status == "UNKNOWN"
    assert any("unresolved relationship" in reason for reason in checked.evidence_assessment.reasons)


def test_old_unresolved_gaps_are_not_reclassified_as_general_limits():
    p = problem()
    p.literature_search = LiteratureSearch.model_validate({
        "queries": p.literature_search.queries, "conclusion": "Previous limited search.",
        "unresolved": ["Unindexed work may exist."],
    })
    checked = assess_problem(p, records())
    assert checked.status == "UNKNOWN"
    assert not checked.evidence_assessment.limitations
    assert checked.evidence_assessment.reasons == ["Unresolved literature gap: Unindexed work may exist."]


def test_primary_source_redirect_and_fragment_do_not_erase_verified_evidence():
    p = problem()
    p.source_url = "https://example.org/current#question-1"
    observed = records()
    for item in observed[:-1]:
        item["url"] = "https://example.org/current"
    assert assess_problem(p, observed).status == "OPEN"
    p.source_url = "https://example.org/current?v=2"
    assert assess_problem(p, observed).status == "UNKNOWN"  # A different version was not retrieved.


@pytest.mark.parametrize("change", ["metadata", "quote", "old", "future", "no_search", "old_search", "gap"])
def test_open_status_requires_current_traceable_content_and_search(change):
    p, observed = problem(), records()
    if change == "metadata":
        for r in observed:
            r.pop("record_kind", None)
    elif change == "quote":
        p.citations[1].excerpt = "Fabricated open status"
    elif change in {"old", "future"}:
        for r in observed:
            r["retrieved_at"] = "2000-01-01T00:00:00+00:00" if change == "old" else "2999-01-01T00:00:00+00:00"
    elif change == "no_search":
        observed = observed[:-1]
    elif change == "old_search":
        observed[-1]["retrieved_at"] = "2000-01-01T00:00:00+00:00"
    else:
        p.literature_search.unresolved = ["Potential solution full text unavailable"]
    checked = assess_problem(p, observed)
    assert checked.status == "UNKNOWN"
    assert checked.evidence_assessment.reasons


def test_checked_later_solution_conflicts_with_open_label():
    p = problem()
    p.citations.append(Citation(url="https://example.org/solution", role="SOLUTION", locator="Theorem 1",
                                excerpt="P(n) holds for all n.", explanation="Same quantifiers and hypotheses.",
                                relation="EQUIVALENT"))
    checked = assess_problem(p, records(p.citations))
    assert checked.status == "DISPUTED"
    assert not checked.evidence_assessment.supported


def test_equivalent_prior_theorem_cannot_be_hidden_by_a_different_source_role():
    p = problem()
    p.citations.append(Citation(url="https://example.org/prior", role="PRIOR_RESULT", locator="Theorem 1",
                                excerpt="The general theorem implies P(n).", explanation="Restrict the general result.",
                                relation="SPECIAL_CASE"))
    assert assess_problem(p, records(p.citations)).status == "DISPUTED"


def test_checked_solution_to_a_different_problem_does_not_block_open_assessment():
    p = problem()
    p.citations.append(Citation(url="https://example.org/other", role="SOLUTION", locator="Theorem 2",
                                excerpt="An answer under an extra assumption.", explanation="The extra hypothesis excludes this question.",
                                relation="DIFFERENT"))
    assert assess_problem(p, records(p.citations)).status == "OPEN"


def test_source_receipt_is_generated_from_actual_text(tmp_path, monkeypatch):
    config = Config()
    web = WebTools(tmp_path, config.tools)
    monkeypatch.setattr(web, "download", lambda *a, **k: (
        b"<main>Question 1 remains open.</main>", "https://example.org/redirected", "text/html"))
    record = snapshot(web, "https://example.org/problem", ["Question 1 remains open.", "A fake theorem"], tmp_path)
    assert record["requested_url"] != record["url"]
    assert record["excerpt_hashes"] == [digest("Question 1 remains open.")]
    assert (tmp_path / record["artifact"]).is_file()


@pytest.mark.parametrize("setting", ["agent_network", "find_fetch_sources"])
def test_disabled_fetch_is_an_explicit_gap_and_never_uses_agent_receipt(store, monkeypatch, setting):
    config = Config()
    if setting == "agent_network":
        config.backend.native_network_access = False
    else:
        config.find.fetch_sources = False
    run = find_run(store, config)
    monkeypatch.setattr(WebTools, "download", lambda *a, **kw: pytest.fail("network must be disabled"))
    collect_sources(store, run, citations())
    assert len(run.observations) == 1
    assert run.observations[0]["result"]["status"] == "UNAVAILABLE"
    assert "disabled" in run.observations[0]["result"]["reason"]


def test_source_count_limit_of_find_is_an_explicit_gap(store, monkeypatch):
    config = Config()
    config.find.max_sources = 1
    run = find_run(store, config)
    calls = []

    def download(self, url, **kwargs):
        calls.append(url)
        return b"<main>For every n, P(n)? Question 1 remains open.</main>", url, "text/html"

    monkeypatch.setattr(WebTools, "download", download)
    later = Citation(url="https://example.org/later", role="PRIOR_RESULT", locator="Theorem 1",
                     excerpt="A later theorem.", explanation="Possibly related.")
    collect_sources(store, run, [*citations(), later])
    assert calls == ["https://example.org/problem"]
    results = {o["result"]["requested_url"]: o["result"] for o in run.observations}
    assert results["https://example.org/problem"]["status"] == "OK"
    assert results["https://example.org/later"]["status"] == "UNAVAILABLE"
    assert "count limit" in results["https://example.org/later"]["reason"]


def test_matching_published_conjectures_are_not_classified_as_existing_solutions():
    p = problem()
    prior = Citation(url="https://example.org/prior", role="PRIOR_RESULT", locator="Theorem 2",
                     excerpt="Result for even n.", explanation="Only the even case is proved.",
                     relation="DIFFERENT")
    # The published question is the same question; that is not a published answer to it.
    p.citations = [*(c.model_copy(update={"relation": "EQUIVALENT"}) for c in citations()), prior]
    p.literature_search.comparisons = [comparison(prior)]
    checked = assess_problem(p, records(p.citations))
    assert checked.status == "OPEN"
    assert checked.evidence_assessment.supported
    assert len(checked.evidence_assessment.checked_citations) == 3
    assert [c["supported"] for c in checked.evidence_assessment.comparisons] == [True]
    # The same comparison without its checked theorem is an open obligation, not support.
    p.citations.pop()
    unchecked = assess_problem(p, records(p.citations))
    assert unchecked.status == "UNKNOWN"
    assert any("comparison prior-even" in reason for reason in unchecked.evidence_assessment.reasons)


def test_source_receipt_recovery_checks_the_archived_bytes(store, monkeypatch):
    run = find_run(store)
    run.task_id = "task-recovery"
    calls = []

    def download(self, url, **kwargs):
        calls.append(url)
        return b"<main>For every n, P(n)? Question 1 remains open.</main>", url, "text/html"

    monkeypatch.setattr(WebTools, "download", download)
    collect_sources(store, run, citations())
    original = run.observations[0]["result"]
    collect_sources(store, run, citations())
    assert len(calls) == 1
    (store.run_dir(run.id) / original["artifact"]).write_text("tampered bytes")
    collect_sources(store, run, citations())
    assert len(calls) == 2


def test_failed_refetch_does_not_leave_a_tampered_snapshot_accepted(store, monkeypatch):
    run = find_run(store)
    run.task_id = "task-corrupt-cache"
    monkeypatch.setattr(WebTools, "download", lambda *a, **kw: (
        b"For every n, P(n)? Question 1 remains open.", "https://example.org/problem", "text/plain"))
    collect_sources(store, run, citations())
    (store.run_dir(run.id) / run.observations[0]["result"]["artifact"]).write_text("tampered")

    def unavailable(*args, **kwargs):
        raise ValueError("Source no longer available")

    monkeypatch.setattr(WebTools, "download", unavailable)
    collect_sources(store, run, citations())
    assessment = assess_problem(problem(), [o["result"] for o in run.observations])
    assert assessment.status == "UNKNOWN"
    assert all(not c["verified_excerpt"] for c in assessment.evidence_assessment.checked_citations)


def test_pdf_extraction_failure_keeps_the_source_hash_and_diagnostic_path(tmp_path, monkeypatch):
    web = WebTools(tmp_path, Config().tools)
    monkeypatch.setattr(web, "download", lambda *a, **kw: (b"%PDF-fixture", "https://example.org/p.pdf", "application/pdf"))
    monkeypatch.setattr("matharcs.find.literature.python_exec", lambda *a: {"status": "TIMEOUT", "stdout": ""})
    result = snapshot(web, "https://example.org/p.pdf", ["Theorem"], tmp_path)
    assert result["status"] == "UNAVAILABLE"
    assert result["sha256"] == digest("%PDF-fixture")
    assert (tmp_path / result["artifact"]).is_file()
    assert result["parser_artifact"] and "TIMEOUT" in result["reason"]


def test_scope_is_immutable_and_new_evidence_is_saved_in_projection(store):
    engine = Orchestrator(store)
    run = engine.create(pooled(Config()), problem(), workflow=Workflow.SOLVE)
    saved = engine.candidates.add(run, CandidateInput(claim="Claim", proof="Proof", scope="PARTIAL"))
    path = engine.candidates.path(run, saved)
    original = path.read_text()
    # A later opinion about this version lives in the checkpoint, never in the submitted file.
    saved.level = Level.REJECTED
    store.save(run, "candidate_reviewed")
    assert engine.candidates.check(run) is saved
    assert path.read_text() == original and json.loads(original)["scope"] == "PARTIAL"
    assert store.load(run.id).candidates[-1].level == Level.REJECTED
    changed = json.loads(original)
    changed["scope"] = "COMPLETE"
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="modified"):
        engine.candidates.check(run)
