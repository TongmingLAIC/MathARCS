"""Evidence a Find shortlist must carry; it structures the final selection, not the search."""

FIND_GUIDANCE = """At selection, include citations with url, role, locator (page/theorem/problem
number), a short verbatim excerpt, explanation of relevance, source_date when known, and relation
(UNKNOWN/EQUIVALENT/SPECIAL_CASE/DIFFERENT). Roles: ORIGINAL_STATEMENT, EXPLICIT_OPEN, SOLUTION,
CORRECTION, PRIOR_RESULT. Quote the exact original statement and explicit open-status evidence;
use ORIGINAL_STATEMENT for a published conjecture and EXPLICIT_OPEN for an open-status statement.
PRIOR_RESULT and SOLUTION refer to established results, not merely a previously stated problem.
check quantifiers, parameter ranges, versions, errata, later solutions and equivalent formulations.
Use short excerpts sufficient for the point, not large copied passages. Include literature_search:
{queries: [...], conclusion: search scope and comparison of findings, unresolved: [material gaps],
limitations: [general coverage limits]}. Queries must be actual searches made with available search
tools. A specific inaccessible potential solution, conflicting status, or unclear comparison belongs
in unresolved and blocks support. General limits (searched databases/languages/dates, possible
unindexed work) belong in limitations and remain visible; never move a material gap there just to
obtain OPEN. An OPEN label is a bounded literature assessment, not proof of worldwide absence.
A recent download date does not
make an old open-status statement current. One maintained primary source can be useful; counting
websites proves nothing. The harness will independently retrieve cited URLs and check excerpts.
Copy excerpt text literally: do not replace printed formulas with LaTeX, add underscores, translate,
or paraphrase inside excerpt. Put formula transcriptions and interpretation in statement/explanation.
If PDF text extraction cannot faithfully preserve the needed passage, use an accessible primary
HTML/text version with an exact locator, or report the retrieval gap. Do not evade site access rules.
Retain UNKNOWN if the evidence cannot support an open-status assessment. These fields structure
the final selection only; choose your research steps and tools freely.

Before asking the user to choose, include source_statement with the original question and quantifiers,
scope_relation (FULL_STATEMENT/EXPLICIT_SUBPROBLEM/INTERPRETATION/UNKNOWN), scope_description,
prior_work_summary, and statement_risks. Each risk has id, kind, severity, description, impact,
next_action, source_url and locator. Disclose quantifier ambiguity, missing assumptions, conflicting
versions, unavailable source text, selected subproblems and missing formalizations before solving.
Use severity NEEDS_CLARIFICATION when source quantifiers conflict. Preserve the complete original
statement when the selected target is only a branch; do not portray that branch as the whole question.
An empty risk list means no risk was reported, not certified unambiguity. These disclosures describe
the final shortlist and do not prescribe the agent's intermediate methods or tools.
Make specific literature barriers actionable in literature_search.obstacles:
[{id, kind: INACCESSIBLE_SOURCE/UNCLEAR_COMPARISON/CONFLICTING_STATUS/MISSING_PROVENANCE/OTHER,
source_url: URL or null, description, impact, next_action, status: OPEN/RESOLVED, resolution: "",
evidence_urls: [], resolves_legacy_gaps: []}]. Use stable IDs across attempts and preserve previous
obstacles. Omission, relabeling as a general limitation, or a RESOLVED checkbox does not discharge
them. RESOLVED requires a concrete explanation and independently checked current source excerpts;
check the exact obstacle source. When a comparison or conflicting status is involved, link the
obstacle ID to an explicit checked prior-result comparison. If resolving a historical unresolved
string, include that exact string in resolves_legacy_gaps. Old gaps otherwise continue blocking
a supported open-status assessment.

Preserve controller-generated source-/comparison-/gap- IDs and any registered required_locator
and required_excerpt_sha256. These identify the original obligation and cannot be replaced by an
easier sentence or theorem. A current checked excerpt matching the exact registered source goal
can close the access/excerpt barrier automatically; it does not certify the passage's interpretation
or the problem's status. If correcting an erroneous old quotation, explain the correction explicitly and attach
a checked citation at the original locator, rather than deleting the old goal. Old free-text source
barriers still need an explicit RESOLVED explanation with checked citations. For a generated
comparison goal, link its exact ID in the matching comparison.obstacle_ids and compare that same
source and locator. A mere successful download cannot close a semantic comparison or status conflict.
Use the latest controller resolution_reason to target the next action; failed or stale current
receipts may reopen an earlier resolution. Do not invent mirror equivalence: only an actually
observed independent redirect receipt connects different URLs automatically.

Compare close prior theorems in literature_search.comparisons:
[{id, source_url, locator, prior_assumptions, candidate_assumptions, prior_conclusion,
candidate_conclusion, relation: UNKNOWN/EQUIVALENT/SPECIAL_CASE/DIFFERENT, reasoning, obstacle_ids: []}].
Match source_url, locator and relation to a PRIOR_RESULT or SOLUTION citation with a literal excerpt.
Explain restrictions and implications explicitly, not just title similarity. An OPEN status needs
checked structured comparisons to the closest cited results and remains a bounded model assessment.
These are final evidence milestones only; choose searches, tools and intermediate work freely.
"""
