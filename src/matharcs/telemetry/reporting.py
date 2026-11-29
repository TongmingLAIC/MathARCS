"""The experiment record of one run: inputs, team, usage and outcome, in plain Markdown."""

import json

from matharcs.config import Config
from matharcs.models import Level, Run, Workflow
from matharcs.organize.brief import LEVELS, text
from matharcs.providers.pool import team_summary
from matharcs.storage.core import Store, atomic_write, json_text
from matharcs.telemetry.metrics import candidate_authors, run_metrics


def safe_link(label, url) -> str:
    url = str(url or "")
    if url.startswith(("http://", "https://")) and not any(c in url for c in " <>()\n\r"):
        return f"[{text(label)}]({url})"
    return text(label)


def source_assessment(assessment) -> str:
    if not assessment.policy_version:
        return "Evidence policy: not assessed (user-supplied record)."
    lines = [f"Evidence policy: `{assessment.policy_version}` · Checked: {assessment.assessed_at}"]
    lines += [f"- Gap: {reason}" for reason in assessment.reasons]
    lines += [f"- Search limitation (reported): {item}" for item in assessment.limitations]
    for citation in assessment.checked_citations:
        lines.append(
            f"- {citation['role']} · {citation['url']} · {citation['locator']} · "
            f"excerpt matched: {citation['verified_excerpt']} · "
            f"SHA-256: `{citation.get('sha256') or 'unavailable'}`"
        )
    for obstacle in assessment.obstacles:
        lines.append(
            f"- Obstacle {text(obstacle.get('id', ''))}: **{text(obstacle.get('status', 'OPEN'))}** · "
            f"{text(obstacle.get('description', ''))} · Next: {text(obstacle.get('next_action', ''))}"
        )
    lines += [f"- Observed search: {query}" for query in assessment.observed_queries]
    lines.append("Excerpt matching verifies retrieved text, not its interpretation or search completeness.")
    return "\n\n".join(lines)


def _effort(route: dict) -> str:
    """Requested settings only; what a provider actually used is in the saved turns."""
    effort = route["reasoning_effort"] or "default"
    return f"{effort} · mode {route['reasoning_mode']}" if route.get("reasoning_mode") else effort


def _team(run: Run) -> list[str]:
    summary = team_summary(Config.model_validate(run.config), run.workflow)
    if "seats" not in summary:
        return [f"Assistant: `{summary['agent']}` · {summary['mode']} · model `{summary['model'] or 'provider default'}`"
                f" · effort `{_effort(summary)}`"]
    lines = ["| Seat | Pool agent | Transport | Model | Effort |", "|---|---|---|---|---|"]
    lines += [f"| `{seat['id']}` | `{seat['agent'] or 'inline'}` | {seat['mode']} | "
              f"{seat['model'] or 'provider default'} | {_effort(seat)} |"
              for seat in summary["seats"]]
    route = summary["supervisor_route"]
    return ["\n".join(lines), (
        f"Supervisor: dedicated agent `{summary['supervisor'] or 'inline'}` ({route['mode']}, "
        f"model `{route['model'] or 'provider default'}`)" if route else
        "Supervisor: seat 1's agent, in a separate conversation between its own research turns"
    )]


def _candidates(run: Run) -> list[str]:
    campaign = run.native.solve_team.campaign
    reviews = {}
    for review in campaign.candidate_reviews:
        reviews[review["candidate_id"]] = review
    sections, authors = [], candidate_authors(run)
    for candidate in reversed(run.candidates):
        accepted = candidate.id == campaign.accepted_candidate_id
        sections.append(f"### {candidate.id}{' — accepted version' if accepted else ''}")
        if candidate.id in authors:
            sections.append("Submitted by seat `{seat}` · group `{group}`".format(**authors[candidate.id]))
        sections.append(
            f"Evidence level: **{candidate.level.value}** ({LEVELS[candidate.level.value][1]}) · "
            f"claimed scope: {candidate.scope} · SHA-256: `{candidate.sha256}`"
        )
        if candidate.remaining_obligations:
            sections.append("Remaining obligations:\n" + "\n".join(
                f"- {item}" for item in candidate.remaining_obligations))
        if candidate.formal:
            receipt = candidate.formal.receipt or {}
            sections.append(
                f"Controller Lean check: **{receipt.get('status', 'NOT_RUN')}**"
                + (f" — {receipt['reason']}" if receipt.get("reason") else "")
                + (f" · {receipt['lean_version']}" if receipt.get("lean_version") else "")
            )
            for item in receipt.get("declarations", []):
                sections.append(f"- `{item.get('name')}` : `{item.get('type')}` · axioms: "
                                f"{', '.join(item.get('axioms', [])) or 'none'}")
            sections.append("Lean statement:\n\n```lean\n" + candidate.formal.statement + "\n```")
            if candidate.formal.alignment:
                rows = ["| Facet | Original | Formal | Author's assessment |", "|---|---|---|---|"]
                rows += [f"| {a.facet} | {text(a.original)} | {text(a.formal)} | {a.assessment} |"
                         for a in candidate.formal.alignment]
                sections.append("Statement correspondence claimed by the formalizer:\n\n" + "\n".join(rows))
            sections.append("Sources: " + ", ".join(f"`{f.path}`" for f in candidate.formal.files))
        else:
            sections.append(f"**Claim.** {candidate.claim}")
            sections.append("<details><summary>Proof as submitted</summary>\n\n"
                            + candidate.proof + "\n\n</details>")
        review = reviews.get(candidate.id)
        if review:
            sections.append(
                f"Supervisor review: **{review['verdict']}** · coverage of the original problem: "
                f"{review['original_problem_coverage']}\n\n{review['rationale']}"
            )
            if review.get("remaining_obligations"):
                sections.append("\n".join(f"- {item}" for item in review["remaining_obligations"]))
    return sections


def report(store: Store, run: Run):
    metrics = run_metrics(run)
    atomic_write(store.run_dir(run.id) / "metrics.json", json_text(metrics))
    problem = run.problem
    usage = run.usage
    sections = [
        "# MathARCS experiment record",
        f"Run `{run.id}` · workflow **{run.workflow.value}** · state **{run.state.value}**",
        f"**Outcome.** {run.outcome}" if run.outcome else "",
        f"**Why it stopped.** {run.stop_reason}" if run.stop_reason and run.stop_reason != run.outcome else "",
        f"**Last error.** {run.last_error}" if run.last_error and run.last_error != run.stop_reason else "",
        "## Problem",
        f"### {problem.title}\n\n{problem.statement}" if problem else "No problem registered.",
        f"Source: {problem.source_url}" if problem and problem.source_url else "",
        "## Agents",
        *_team(run),
        "## Budget and usage",
        f"Active time: {run.elapsed_seconds / 60:.1f} min of "
        f"{run.config.get('budget', {}).get('max_wall_time_minutes')} min · model calls: {run.iteration}"
        f" of {run.config.get('budget', {}).get('max_iterations')} · tokens in/out: "
        f"{usage.input_tokens if usage.input_tokens is not None else 'unknown'} / "
        f"{usage.output_tokens if usage.output_tokens is not None else 'unknown'}"
        + (f" · {usage.unknown_calls} call(s) without reported usage" if usage.unknown_calls else ""),
    ]
    if run.discovery_context:
        context = run.discovery_context
        sections += ["## Input: problem chosen from Find",
                     f"Find task `{context.source_run_id}` · captured {context.captured_at} · "
                     f"{len(context.files)} frozen files · problem SHA-256 `{context.problem_sha256}`",
                     *[f"- Omitted: {item}" for item in context.omitted]]
    if run.formal_source:
        source = run.formal_source
        sections += ["## Input: informal proof to formalize",
                     (f"Candidate `{source.candidate_id}` of Solve task `{source.source_run_id}`, "
                      f"left at level {source.source_level} by that task"
                      if source.source_run_id else "Proof supplied by the user")
                     + f" · SHA-256 `{source.candidate_sha256}`",
                     f"**Claim.** {source.claim}"]
    if run.workflow == Workflow.FIND:
        sections += ["## Shortlist", "Ranking is a heuristic, not a probability of success."
                     if run.shortlist else "No shortlist has been recorded yet."]
        for number, item in enumerate(run.shortlist, 1):
            sections.append(
                f"### {number}. {item.title} (`{item.id}`, {item.status})\n\n{item.statement}\n\n"
                f"Why: {item.selection_reason or 'not stated'}\n\n"
                f"Difficulty: {item.difficulty_estimate} · Lean feasibility: {item.lean_feasibility}\n\n"
                f"Source: {safe_link(item.source_url, item.source_url) if item.source_url else 'not established'}"
            )
            sections.append(source_assessment(item.evidence_assessment))
        if run.shortlist:
            sections.append("Choose one with `matharcs solve --from-find "
                            f"{run.id} --problem <id>`; Find never starts solving by itself.")
    elif run.workflow == Workflow.ORGANIZE:
        context, document = run.organization_context, run.organization_report
        sections += ["## Manuscript",
                     f"Written from source task `{context.source_run_id}`, revision {context.source_revision}. "
                     "Writing adds no verification and raises no evidence level."]
        if document:
            from matharcs.organize.workflow import report_documents, report_filename

            for language, item in report_documents(run).items():
                label = "中文" if language == "zh" else "English"
                sections.append(f"- [{label} Markdown](organized/{report_filename(run, language, 'md')})"
                                + (f" · [{label} PDF](organized/{report_filename(run, language, 'pdf')})"
                                   if item.pdf_status == "ready" else f" · PDF: {item.pdf_error or item.pdf_status}"))
            sections.append("[Source manifest](organized/manifest.json)")
        else:
            sections.append("The manuscript has not been produced yet.")
    else:
        campaign = run.native.solve_team.campaign
        formal = run.workflow == Workflow.FORMALIZE
        sections += ["## Results"]
        if formal:
            checked = sum(c.level == Level.KERNEL_CHECKED for c in run.candidates)
            sections.append(f"{len(run.candidates)} formalization(s) submitted; {checked} kernel-checked.")
        if campaign.summary:
            sections += ["### Supervisor synthesis", campaign.summary]
        sections += _candidates(run) or ["No result has been submitted yet."]
        if campaign.summary_path:
            sections.append(f"[Team summary]({campaign.summary_path}) · board: `workspace/bulletin/`")
    sent = run.native.solve_team.operator_messages
    if sent:
        delivered = sum(bool(message.get("delivered")) for message in sent)
        sections += ["## Human messages",
                     f"{delivered} message(s) from the person running this experiment reached its agents "
                     "during the run, so its results were not produced without human input."]
        for message in sent:
            how = message.get("delivered") or {}
            reached = {"steer": "steered into the running turn", "prompt": "placed in the next prompt"}.get(
                how.get("how"), "not delivered")
            sections.append(f"- `{message['seat']}` · {message['at']} · {reached}"
                            + (f" (`{how['turn']}`)" if how.get("turn") else "") + f"\n\n  > {message['text']}")
    sections += [
        "## Reproducibility",
        "```json\n" + json.dumps({"budget": run.config.get("budget"), "environment": run.environment},
                                 indent=2) + "\n```",
        "Full frozen configuration: `config.yaml`. Events: `events.jsonl`. Metrics: `metrics.json`.",
        "## What this record establishes",
        "An agent's claim and a supervisor's acceptance are model outputs and can be wrong. A "
        "passing controller Lean check is a machine fact about the formal statement only; a "
        "reader must still confirm that statement says what the problem says. Novelty is not "
        "assessed by this platform.",
    ]
    path = store.run_dir(run.id) / "report.md"
    atomic_write(path, "\n\n".join(section for section in sections if section) + "\n")
    return path
