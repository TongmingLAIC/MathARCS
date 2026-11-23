"""The controller's evidence statement: frozen facts, exact wording, never a raised level."""

import io
import json
import zipfile

import pytest
from bs4 import BeautifulSoup
from test_organization import pdf as pdf
from test_organization import reviewed as reviewed

from matharcs.formalize.lean import submission_hash
from matharcs.models import (
    Candidate,
    FormalFile,
    FormalizationSource,
    FormalSubmission,
    Level,
    OrganizationContext,
    OrganizationDocument,
    OrganizationReport,
    Run,
    Workflow,
    digest,
    now,
)
from matharcs.organize import brief
from matharcs.organize import workflow as organization
from matharcs.organize.brief import (
    END_MARKER,
    MARKER,
    matched_prefix,
    metadata,
    render,
    snapshot,
    text,
)
from matharcs.organize.downloads import read_report, summary
from matharcs.organize.pdf import _render_html
from matharcs.storage.core import json_text

SOLVE_ID, FORMAL_ID, PAPER_ID = "run-00000000000a", "run-00000000000b", "run-00000000000c"
LEAN = "theorem target : True := True.intro\n"
PASSING = {"status": "KERNEL_REPLAYED", "lean_version": "Lean (version 4.0.0-fixture)",
           "declarations": [{"name": "target", "module": "Main", "type": "True", "axioms": []}]}
WORDING = {
    Level.CLAIMED: ("智能体自述，未被采纳", "an agent's own claim, not accepted by a reviewer"),
    Level.TEAM_ACCEPTED: ("主管智能体审查后采纳（模型意见，非形式化验证）",
                          "accepted by the supervising agent (a model's review, not a formal verification)"),
    Level.KERNEL_CHECKED: ("Lean 内核已检验所提交的源码", "Lean kernel checked the submitted sources"),
    Level.REJECTED: ("主管智能体审查后否定", "rejected by the supervising agent"),
}


def informal(number, level=Level.CLAIMED, **fields):
    values = {"claim": f"Claim {number}", "proof": f"Proof {number}", "scope": "COMPLETE"} | fields
    return Candidate(**values, id=f"candidate-{number:012d}", sha256=digest(f"content {number}"),
                     source_iteration=0, level=level)


def formal(number, receipt, level=Level.CLAIMED, **fields):
    submission = FormalSubmission(
        statement="theorem target : True", declarations=["target"],
        files=[FormalFile(path="Main.lean", size=len(LEAN), sha256=digest(LEAN), content=LEAN)])
    # As the controller does, a receipt names the exact submission it was issued for.
    submission.receipt = None if receipt is None else {"submission_sha256": submission_hash(submission)} | receipt
    return informal(number, level, **fields).model_copy(update={"formal": submission})


def task(run_id, workflow, candidates, *, outcome=None, source=None):
    return Run(id=run_id, mode="codex", workflow=workflow, candidates=candidates,
               stop_reason=outcome, formal_source=source)


def manuscript(*tasks, language="zh"):
    """An Organize run whose frozen evidence is ``snapshot`` of each ``(run, relation, accepted id)``."""
    context = OrganizationContext(
        source_run_id=tasks[0][0].id, source_revision=1, source_sha256="a" * 64, problem_sha256="b" * 64,
        captured_at=now(), language=language, evidence=[snapshot(*item) for item in tasks])
    return Run(id=PAPER_ID, mode="codex", workflow=Workflow.ORGANIZE, organization_context=context)


def single(candidate, *, workflow=Workflow.SOLVE, accepted=None, outcome=None):
    return manuscript((task(SOLVE_ID, workflow, [candidate], outcome=outcome), "selected task", accepted))


def line_of(statement, candidate):
    return next(line for line in statement.splitlines() if line.startswith(f"- `{candidate.id}`"))


def html(markdown):
    pytest.importorskip("markdown_it")  # The optional report renderer.
    document, warnings, formulas = _render_html(markdown, "Report")
    return BeautifulSoup(document, "html.parser"), warnings, formulas


def test_snapshot_records_the_frozen_facts_of_every_candidate():
    origin = FormalizationSource(source_run_id=SOLVE_ID, candidate_id="candidate-000000000009",
                                 candidate_sha256="c" * 64, captured_at=now(), claim="Claim", proof="Proof",
                                 source_level="TEAM_ACCEPTED")
    first = informal(1, Level.REJECTED, scope="PARTIAL", remaining_obligations=["One", "Two"])
    second = formal(2, PASSING | {"reason": None, "steps": [{"argv": ["PRIVATE_ARGV"]}]}, Level.KERNEL_CHECKED)
    third = formal(3, None)
    run = task(FORMAL_ID, Workflow.FORMALIZE, [first, second, third], outcome="Finished.", source=origin)
    value = snapshot(run, "selected task", second.id)
    assert {key: value[key] for key in ("run_id", "workflow", "relation", "outcome", "accepted_candidate_id")} == {
        "run_id": FORMAL_ID, "workflow": "formalize", "relation": "selected task", "outcome": "Finished.",
        "accepted_candidate_id": second.id}
    assert value["informal_source"] == {"run_id": SOLVE_ID, "candidate_id": "candidate-000000000009",
                                        "level": "TEAM_ACCEPTED"}
    assert value["candidates"] == [
        {"id": first.id, "sha256": first.sha256, "scope": "PARTIAL", "kind": "informal",
         "level": "REJECTED", "remaining_obligations": 2, "accepted": False},
        {"id": second.id, "sha256": second.sha256, "scope": "COMPLETE", "kind": "formal",
         "level": "KERNEL_CHECKED", "remaining_obligations": 0, "accepted": True,
         "check": {"status": "KERNEL_REPLAYED", "reason": None, "lean_version": "Lean (version 4.0.0-fixture)",
                   "declarations": [{"name": "target", "axioms": []}]}},
        {"id": third.id, "sha256": third.sha256, "scope": "COMPLETE", "kind": "formal",
         "level": "CLAIMED", "remaining_obligations": 0, "accepted": False,
         "check": {"status": "NOT_RUN", "reason": None, "lean_version": None, "declarations": []}},
    ]
    # Facts only: no proof text, source bytes or sandbox details.
    dumped = json.dumps(value)
    assert json.loads(dumped) == value
    assert "Proof 1" not in dumped and "True.intro" not in dumped and "PRIVATE_ARGV" not in dumped
    assert snapshot(task(SOLVE_ID, Workflow.SOLVE, [first]), "selected task", None)["informal_source"] is None


@pytest.mark.parametrize("level", list(Level))
def test_each_level_is_rendered_with_its_own_wording_in_both_languages(level):
    candidate = informal(1, level)
    run = single(candidate)
    for index, language in enumerate(("zh", "en")):
        line = line_of(render(run, language), candidate)
        kind, scope = (("非形式证明", "声称范围 COMPLETE"), ("informal proof", "claimed scope COMPLETE"))[index]
        assert line == f"- `{candidate.id}` · {kind} · {scope} · {WORDING[level][index]}"
        assert not any(words[index] in line for other, words in WORDING.items() if other != level)


def test_every_level_has_wording_and_the_wording_never_claims_more_than_the_level():
    assert set(brief.LEVELS) == {level.value for level in Level}
    assert all(brief.LEVELS[level.value] == words for level, words in WORDING.items())
    for level in (Level.CLAIMED, Level.REJECTED, Level.TEAM_ACCEPTED):
        assert "Lean" not in "".join(WORDING[level]) and "kernel" not in WORDING[level][1]
    assert "not a formal verification" in WORDING[Level.TEAM_ACCEPTED][1]
    assert "非形式化验证" in WORDING[Level.TEAM_ACCEPTED][0]


def test_accepted_version_and_open_obligations_are_marked_on_their_own_candidate_only():
    partial = informal(1, scope="PARTIAL", remaining_obligations=["Case n = 0", "Case n = 1"])
    chosen = informal(2, Level.TEAM_ACCEPTED)
    run = manuscript((task(SOLVE_ID, Workflow.SOLVE, [partial, chosen]), "selected task", chosen.id))
    english, chinese = render(run, "en"), render(run, "zh")
    assert line_of(english, partial).endswith("claimed scope PARTIAL · an agent's own claim, not accepted by a reviewer"
                                              " · 2 obligation(s) remain open")
    assert line_of(chinese, partial).endswith("声称范围 PARTIAL · 智能体自述，未被采纳 · 尚有 2 项未完成义务")
    assert line_of(english, chosen).endswith(" · **the version this task accepted**")
    assert line_of(chinese, chosen).endswith(" · **本任务采纳的版本**")
    assert english.count("the version this task accepted") == chinese.count("本任务采纳的版本") == 1
    assert "obligation" not in line_of(english, chosen) and "义务" not in line_of(chinese, chosen)


def test_statement_lists_every_candidate_of_every_source_task():
    proof = informal(1, Level.TEAM_ACCEPTED)
    draft = formal(2, {"status": "ERROR", "reason": "compile-0 did not complete successfully"})
    checked = formal(3, PASSING, Level.KERNEL_CHECKED)
    origin = FormalizationSource(source_run_id=SOLVE_ID, candidate_id=proof.id, candidate_sha256=proof.sha256,
                                 captured_at=now(), claim="Claim 1", proof="Proof 1", source_level="TEAM_ACCEPTED")
    run = manuscript(
        (task(FORMAL_ID, Workflow.FORMALIZE, [draft, checked], outcome="Kernel-checked.", source=origin),
         "selected task", checked.id),
        (task(SOLVE_ID, Workflow.SOLVE, [informal(4, Level.REJECTED), proof], outcome="Accepted."),
         "Solve task whose proof was formalized", proof.id),
    )
    english, chinese = render(run, "en"), render(run, "zh")
    assert f"**Source task `{FORMAL_ID}` (formalize)** — Kernel-checked." in english
    assert f"**Source task `{SOLVE_ID}` (solve)** — Accepted." in english
    assert f"**来源任务 `{FORMAL_ID}`（formalize）** — Kernel-checked." in chinese
    assert f"**来源任务 `{SOLVE_ID}`（solve）** — Accepted." in chinese
    identifiers = [f"candidate-{number:012d}" for number in (2, 3, 4, 1)]
    for statement in (english, chinese):
        listed = [line.split("`")[1] for line in statement.splitlines() if line.startswith("- `candidate-")]
        assert listed == identifiers
        tasks = [line.split("`")[1] for line in statement.splitlines() if line.startswith("**") and "`run-" in line]
        assert tasks == [FORMAL_ID, SOLVE_ID]  # The selected task first, then the task it started from.
    assert (f"- Informal proof that was formalized: `{proof.id}` / `{SOLVE_ID}` "
            "(accepted by the supervising agent (a model's review, not a formal verification))") in english
    assert f"- 形式化所依据的非形式证明：`{proof.id}` / `{SOLVE_ID}`（主管智能体审查后采纳（模型意见，非形式化验证））" in chinese
    assert "Lean formalization" in line_of(english, checked) and "Lean 形式化" in line_of(chinese, checked)


def test_a_proof_supplied_by_the_user_is_named_as_such_and_stays_a_claim():
    origin = FormalizationSource(candidate_sha256="c" * 64, captured_at=now(), claim="Claim", proof="Proof")
    run = manuscript((task(FORMAL_ID, Workflow.FORMALIZE, [formal(1, PASSING, Level.KERNEL_CHECKED)],
                           source=origin), "selected task", None))
    assert ("- Informal proof that was formalized: a proof supplied by the user "
            "(an agent's own claim, not accepted by a reviewer)") in render(run, "en")
    assert "- 形式化所依据的非形式证明：用户提供的证明（智能体自述，未被采纳）" in render(run, "zh")


def test_passing_lean_check_states_toolchain_declarations_and_axioms():
    receipt = PASSING | {"declarations": [
        {"name": "target", "axioms": []}, {"name": "Main.helper", "axioms": ["propext", "Classical.choice"]}]}
    candidate = formal(1, receipt, Level.KERNEL_CHECKED)
    run = single(candidate, workflow=Workflow.FORMALIZE, accepted=candidate.id)
    english, chinese = render(run, "en").splitlines(), render(run, "zh").splitlines()
    start = english.index(line_of("\n".join(english), candidate))
    assert english[start + 1:start + 4] == [
        "  - Controller check: KERNEL_REPLAYED · Lean (version 4.0.0-fixture)",
        "  - `target` — axioms: none",
        "  - `Main.helper` — axioms: propext, Classical.choice",
    ]
    start = chinese.index(line_of("\n".join(chinese), candidate))
    assert chinese[start + 1:start + 4] == [
        "  - 控制器机检：KERNEL_REPLAYED · Lean (version 4.0.0-fixture)",
        "  - `target` — 依赖公理: 无",
        "  - `Main.helper` — 依赖公理: propext, Classical.choice",
    ]


@pytest.mark.parametrize("receipt,shown", [
    ({"status": "REJECTED", "reason": "Selected theorems depend on unapproved axioms or placeholders",
      "lean_version": "Lean (version 4.0.0-fixture)",
      "declarations": [{"name": "target", "axioms": ["sorryAx"]}]},
     "REJECTED · Lean (version 4.0.0-fixture) · Selected theorems depend on unapproved axioms or placeholders"),
    ({"status": "ERROR", "reason": "compile-0 did not complete successfully",
      "lean_version": "Lean (version 4.0.0-fixture)", "declarations": []},
     "ERROR · Lean (version 4.0.0-fixture) · compile-0 did not complete successfully"),
    ({"status": "TIMEOUT", "reason": "replay-0 did not complete successfully", "declarations": []},
     "TIMEOUT · replay-0 did not complete successfully"),
    ({"status": "UNAVAILABLE", "reason": "Lean, bubblewrap and prlimit are required; no unsandboxed fallback"},
     "UNAVAILABLE · Lean, bubblewrap and prlimit are required; no unsandboxed fallback"),
    ({"status": "CANCELLED", "reason": "The Lean check was cancelled while waiting for resources"},
     "CANCELLED · The Lean check was cancelled while waiting for resources"),
    (None, "NOT_RUN"),
])
def test_failed_or_unavailable_lean_check_is_shown_never_hidden(receipt, shown):
    candidate = formal(1, receipt, scope="COMPLETE")
    run = single(candidate, workflow=Workflow.FORMALIZE, accepted=candidate.id)
    for language, label in (("en", "Controller check: "), ("zh", "控制器机检：")):
        statement = render(run, language)
        lines = statement.splitlines()
        position = lines.index(line_of(statement, candidate))
        assert lines[position + 1] == f"  - {label}{shown}"
        # The level stays an unreviewed claim: a draft is never described as kernel-checked.
        assert WORDING[Level.CLAIMED][language == "en"] in lines[position]
        assert WORDING[Level.KERNEL_CHECKED][language == "en"] not in lines[position]
    if receipt and receipt.get("declarations"):
        assert "  - `target` — axioms: sorryAx" in render(run, "en")
        assert "  - `target` — 依赖公理: sorryAx" in render(run, "zh")


def test_task_without_a_result_is_stated_plainly():
    run = manuscript((task(SOLVE_ID, Workflow.SOLVE, [], outcome="Stopped by user"), "selected task", None))
    assert "- No result was submitted." in render(run, "en")
    assert "- 没有提交任何结果。" in render(run, "zh")


def test_statement_is_delimited_and_explains_how_to_read_the_levels():
    run = single(informal(1, Level.TEAM_ACCEPTED), accepted="candidate-000000000001", outcome="Accepted.")
    english, chinese = render(run, "en"), render(run, "zh")
    for statement in (english, chinese):
        assert statement.startswith(MARKER + "\n\n## ") and statement.endswith("\n\n" + END_MARKER + "\n\n")
        assert statement.count(MARKER) == statement.count(END_MARKER) == 1
        assert render(run, "en" if statement is english else "zh") == statement  # Deterministic.
    assert "## Evidence statement" in english and "## 证据声明" in chinese
    assert "the writing agent cannot edit it" in english and "撰稿智能体无法修改" in chinese
    assert "Presentation never raises an evidence level." in english and "不会提升任何证据等级" in chinese
    for needle in ("another model session's opinion and can be wrong", "a machine fact about the formal statement",
                   "does not show that the formal statement faithfully expresses the original problem",
                   "Novelty is outside what this platform checks"):
        assert needle in english
    for needle in ("可能出错", "不说明该形式命题忠实表达了原问题", "新颖性不在本平台的检验范围内"):
        assert needle in chinese
    # In a rendered report the two delimiters are invisible reference definitions.
    soup, warnings, formulas = html(english + "# Paper\n\nBody.\n")
    assert "matharcs-evidence-statement" not in soup.get_text()
    assert [heading.get_text() for heading in soup.select("h1, h2")] == ["Evidence statement", "Paper"]
    assert (warnings, formulas) == ([], 0)


def test_text_escapes_markdown_special_characters_on_one_line():
    # Brackets and angle brackets become entities: a backslashed bracket would open PDF math.
    assert text("a*b_c`d$e[f]g#h|i<j>k\\l") == "a\\*b\\_c\\`d\\$e&#91;f&#93;g\\#h\\|i&lt;j&gt;k\\\\l"
    assert text("  several\n\nlines\tand   spaces \r\n") == "several lines and spaces"
    assert text(7) == "7" and text("plain text, with (punctuation).") == "plain text, with (punctuation)."


def test_quoted_source_formulas_render_literally_without_changing_latex():
    statement = r"For $\forall x \in \mathbb{R}$, $x^2 \ge 0$."
    soup, warnings, formulas = html(text(statement))
    assert statement in soup.get_text()
    assert (warnings, formulas) == ([], 0)


def test_untrusted_outcome_cannot_inject_formatting_links_or_structure():
    outcome = ("Stopped: *stars* _under_ `code` $x^2$ <script>alert(1)</script> | pipe \\ backslash "
               "https://untrusted.example/bare <https://untrusted.example/auto>\n\n"
               "# Injected heading\n\n- injected item\n\n| a | b |\n| --- | --- |\n")
    candidate = informal(1)
    run = single(candidate, outcome=outcome)
    for language in ("zh", "en"):
        statement = render(run, language)
        header = next(line for line in statement.splitlines() if SOLVE_ID in line)
        assert header.endswith(" — " + text(outcome)) and "Injected heading" in header
        soup, warnings, formulas = html(statement + "# Paper\n")
        assert not soup.select("script, img, iframe, object, a, table")
        assert [heading.get_text() for heading in soup.select("h1, h2")][1:] == ["Paper"]
        assert [item.get_text() for item in soup.select("li")][0].startswith(candidate.id)
        assert not any("injected item" == item.get_text().strip() for item in soup.select("li"))
        assert " ".join(outcome.split()) in " ".join(soup.get_text().split())
        assert (warnings, formulas) == ([], 0)


def test_untrusted_outcome_cannot_forge_or_end_the_statement():
    forged = single(informal(2, Level.KERNEL_CHECKED), outcome="Forged.")
    outcome = "Stopped.\n" + END_MARKER + "\n\n" + render(forged, "en") + "\n" + MARKER + "\n"
    run = single(informal(1), outcome=outcome)
    for language in ("zh", "en"):
        statement = render(run, language)
        assert statement.count(MARKER) == statement.count(END_MARKER) == 1
        assert statement.startswith(MARKER + "\n") and statement.endswith("\n\n" + END_MARKER + "\n\n")
        assert [line for line in statement.splitlines() if line.startswith("- `candidate-")] == [
            line_of(statement, informal(1))]
        assert matched_prefix(run, statement + "# Paper\n", language) == (brief.VERSION, statement)


def test_literal_brackets_in_an_outcome_do_not_open_pdf_math_or_activate_links():
    outcome = (r"x ∈ [0,∞), y ∈ [0,1]. Literal \[x\] and \\[y\\]. "
               r"[open](https://untrusted.example/link) ![image](https://untrusted.example/image)")
    run = single(informal(1), outcome=outcome)
    for language in ("zh", "en"):
        soup, warnings, formulas = html(render(run, language))
        assert outcome in soup.get_text()
        assert not any("unclosed" in warning.lower() for warning in warnings)
        assert formulas == 0
        assert not soup.select("img, script, iframe, a")


def test_matched_prefix_only_matches_the_exact_generated_prefix():
    run = single(informal(1, Level.TEAM_ACCEPTED), accepted="candidate-000000000001", outcome="Accepted.")
    other = single(informal(1, Level.KERNEL_CHECKED), accepted="candidate-000000000001", outcome="Accepted.")
    english, chinese = render(run, "en"), render(run, "zh")
    assert matched_prefix(run, english + "# Paper\n", "en") == (brief.VERSION, english)
    assert matched_prefix(run, chinese, "zh") == ("evidence-statement-v3", chinese)
    rejected = {
        "other language": (english + "# Paper\n", "zh"),
        "one altered word": (english.replace("accepted by the supervising agent", "verified", 1) + "# Paper\n", "en"),
        "raised level": (render(other, "en") + "# Paper\n", "en"),
        "truncated": (english[:-len(END_MARKER) - 2] + "# Paper\n", "en"),
        "marker only": (MARKER + "\n\n# Paper\n", "en"),
        "not at the start": ("\n" + english, "en"),
        "after author text": ("# Paper\n\n" + english, "en"),
        "no statement": ("# Paper\n", "en"),
        "empty": ("", "en"),
    }
    for name, (markdown, language) in rejected.items():
        assert matched_prefix(run, markdown, language) is None, name


def test_metadata_binds_the_statement_to_its_version_and_frozen_source():
    run = single(informal(1), outcome="Stopped by user")
    for language in ("zh", "en"):
        prefix = render(run, language)
        document = organization.build_document(run, "# Paper\n\nBody.", language)
        assert document.markdown == prefix + "# Paper\n\nBody.\n"
        assert metadata(run, document, language) == {
            "version": "evidence-statement-v3", "sha256": digest(prefix),
            "source_sha256": "a" * 64, "placement": "report_prefix"}
        altered = document.model_copy(update={"markdown": document.markdown.replace("not accepted by a reviewer", "verified", 1)
                                              .replace("未被采纳", "已验证", 1)})
        assert altered.markdown != document.markdown and metadata(run, altered, language) is None
        bare = OrganizationDocument(markdown="# Paper\n", markdown_sha256=digest("# Paper\n"), created_at=now())
        assert metadata(run, bare, language) is None


def test_reaccepting_a_text_that_already_carries_the_statement_does_not_duplicate_it():
    run = single(informal(1, Level.TEAM_ACCEPTED), accepted="candidate-000000000001")
    organization.accept(run, {"zh": "# 正文\n\n证明待检查。", "en": "# Exposition\n\nProof needs checking."})
    texts = {language: document.markdown for language, document in organization.report_documents(run).items()}
    assert all(value.count(MARKER) == 1 and value.startswith(render(run, language))
               for language, value in texts.items())
    organization.accept(run, texts)
    assert texts == {language: document.markdown for language, document in organization.report_documents(run).items()}
    organization.accept(run, texts)
    assert all(document.markdown.count(END_MARKER) == 1 for document in organization.report_documents(run).values())


def test_a_marker_or_an_altered_statement_never_removes_the_authors_text():
    run = single(informal(1, Level.TEAM_ACCEPTED), accepted="candidate-000000000001")
    for language in ("zh", "en"):
        prefix = render(run, language)
        softened = prefix.replace("(a model's review, not a formal verification)", "").replace(
            "（模型意见，非形式化验证）", "") + "# Paper\n\nBody."
        assert softened != prefix + "# Paper\n\nBody."
        document = organization.build_document(run, softened, language)
        # The genuine statement comes first; the look-alike stays visible as the author's own text.
        assert document.markdown == prefix + softened + "\n"
        assert metadata(run, document, language)["sha256"] == digest(prefix)
        bare = organization.build_document(run, MARKER + "\n\nAuthor text after a bare marker.", language)
        assert bare.markdown == prefix + MARKER + "\n\nAuthor text after a bare marker.\n"


def test_statement_reads_the_frozen_evidence_not_later_candidate_state():
    candidate = formal(1, {"status": "ERROR", "reason": "compile-0 did not complete successfully"})
    source = task(FORMAL_ID, Workflow.FORMALIZE, [candidate], outcome="No kernel-checked formalization")
    run = manuscript((source, "selected task", None))
    run.candidates = [candidate.model_copy(deep=True)]
    before = render(run, "en"), render(run, "zh"), json_text(run.organization_context)
    run.candidates[0].level = Level.KERNEL_CHECKED
    run.candidates[0].formal.receipt = dict(PASSING)
    source.stop_reason, candidate.level = "PRIVATE_LATER_OUTCOME", Level.KERNEL_CHECKED
    assert (render(run, "en"), render(run, "zh"), json_text(run.organization_context)) == before
    assert "Lean kernel checked the submitted sources" not in line_of(before[0], candidate)
    assert "Controller check: ERROR" in before[0] and "PRIVATE_LATER" not in before[0]


# Exports carry the statement and bind it in their manifests.

def test_generated_prefix_is_idempotent_and_exports_bind_it_without_model_call(store, reviewed, pdf):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)
    original = json_text(source)
    organization.accept(run, {"zh": "# 正文\n\n证明待检查。", "en": "# Exposition\n\nProof needs checking."})
    texts = {lang: doc.markdown for lang, doc in organization.report_documents(run).items()}
    organization.accept(run, texts)
    assert texts == {lang: doc.markdown for lang, doc in organization.report_documents(run).items()}
    assert all(value.count(MARKER) == 1 for value in texts.values())
    organization.export(store, run)
    before = {lang: doc.markdown_sha256 for lang, doc in organization.report_documents(run).items()}
    organization.export(store, run)
    assert before == {lang: doc.markdown_sha256 for lang, doc in organization.report_documents(run).items()}
    assert json_text(store.load(source.id)) == original
    assert all(item["evidence_statement"] for item in summary(store, run)["reports"].values())
    assert summary(store, run)["evidence"] == run.organization_context.evidence
    with zipfile.ZipFile(io.BytesIO(read_report(store, run.id, "bundle"))) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        for language in ("zh", "en"):
            assert manifest["reports"][language]["evidence_statement"] == {
                "version": "evidence-statement-v3", "sha256": digest(render(run, language)),
                "source_sha256": run.organization_context.source_sha256, "placement": "report_prefix"}
            assert archive.read(f"report.{language}.md").decode() == texts[language]
        assert manifest["evidence"] == run.organization_context.evidence
    assert len(pdf) == 4 and all(MARKER in markdown for markdown in pdf)


def test_saved_report_without_the_statement_is_reported_honestly_and_never_rewritten(store, reviewed, pdf):
    config, engine, source = reviewed
    run = engine.organize(config, source.id)

    def saved(markdown):
        return {"markdown": markdown, "markdown_sha256": digest(markdown), "created_at": "2026-01-01"}

    run.organization_report = OrganizationReport(
        **saved("# 旧报告\n"), translations={"en": OrganizationDocument(**saved("# Earlier report\n"))})
    organization.export(store, run)
    assert run.organization_report.markdown == "# 旧报告\n"
    assert run.organization_report.translations["en"].markdown == "# Earlier report\n"
    assert (store.run_dir(run.id) / "organized/report.en.md").read_text() == "# Earlier report\n"
    assert metadata(run, run.organization_report, "zh") is None
    described = summary(store, run)
    assert not described["evidence_statement"]
    assert [item["evidence_statement"] for item in described["reports"].values()] == [False, False]
    manifest = organization.export_manifest(run)
    assert manifest["report"]["evidence_statement"] is None
    assert all(item["evidence_statement"] is None for item in manifest["reports"].values())


def test_a_passing_receipt_counts_only_for_the_bytes_it_was_issued_for():
    """A receipt copied onto other sources, or sources edited after the check, is not a kernel fact."""
    checked = formal(1, PASSING, Level.KERNEL_CHECKED)
    moved = formal(2, PASSING, Level.KERNEL_CHECKED)
    moved.formal.receipt = moved.formal.receipt | {"submission_sha256": "0" * 64}
    edited = formal(3, PASSING, Level.KERNEL_CHECKED)
    edited.formal.files[0].content = LEAN.replace("True.intro", "sorry")
    facts = snapshot(task(FORMAL_ID, Workflow.FORMALIZE, [checked, moved, edited]), "selected task", None)
    assert [item["check"]["status"] for item in facts["candidates"]] == [
        "KERNEL_REPLAYED", "RECEIPT_MISMATCH", "RECEIPT_MISMATCH"]
    assert "not issued for these source bytes" in facts["candidates"][1]["check"]["reason"]
