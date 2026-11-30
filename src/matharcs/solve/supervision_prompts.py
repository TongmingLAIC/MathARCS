"""Evidence-oriented global supervision, separate from research tool choice."""

import json

from matharcs.formalize import lean
from matharcs.formalize import prompts as formal_prompts
from matharcs.runtime import budget
from matharcs.solve.bulletin.curation import suggestions
from matharcs.solve.candidates import candidate_view
from matharcs.solve.contracts import Supervision
from matharcs.solve.coordination_policy import supervisor_instructions
from matharcs.solve.lifecycle import formalizing
from matharcs.solve.routes import team_of
from matharcs.storage.core import atomic_write, json_text, safe_path


def supervisor_prompt(run, attempt, config, board, workspace, root=None):
    state = run.native.solve_team.campaign
    candidates = [candidate_view(c) for c in run.candidates]
    team, formal = team_of(run, config), formalizing(run)
    atomic_write(safe_path(workspace, "candidates.json"), json_text(candidates))
    for candidate in run.candidates:
        for item in (candidate.formal.files if candidate.formal else []):
            atomic_write(safe_path(workspace, f"formal-sources/{candidate.id}/{item.path}"), item.content)
    pending = [s for s in state.signals if s["task_id"] in attempt["signal_ids"]]
    relevant = {s["candidate_id"] for s in pending if s["candidate_id"]}
    if candidates:
        relevant.add(candidates[-1]["id"])
    previous_acceptance = next((r for r in reversed(state.candidate_reviews) if r["verdict"] == "accepted"), None)
    if previous_acceptance:
        relevant.add(previous_acceptance["candidate_id"])
    board_keys = {s["candidate_id"]: s.get("board_key") for s in state.signals if s["candidate_id"]}
    snapshot = {
        "signals": pending,
        "board": board.graph(), "candidate_reviews": state.candidate_reviews,
        "collaboration": board.collaboration(run), "curation": suggestions(board),
        "coordination": attempt.get("coordination_snapshot"),
        "curation_feedback": state.decisions[-1].get("curation_error") if state.decisions else None,
        "previous_summary": state.summary,
        "publication_feedback": publication_feedback(run, board),
        "required_board_reviews": attempt["board_review_keys"],
        "candidate_index": [{"id": c["id"], "sha256": c["sha256"], "scope": c["scope"],
                             "mechanical_check": ((c.get("formal") or {}).get("mechanical_check") or {}).get("status"),
                             "board_key": board_keys.get(c["id"])} for c in candidates],
    }
    atomic_write(safe_path(workspace, "supervision-context.json"), json_text(snapshot))
    routing = (
        "You have a dedicated connection separate from all worker seats. "
        if team.supervisor_backend is not None else
        "You share the first seat sequentially with the primary worker. "
    )
    timeout = team.supervisor_timeout_seconds
    review_deadline = (
        "No per-call supervision deadline is configured; finish this review and return a checkpoint. "
        if timeout is None else
        f"This supervision call has a separate {timeout:g}-second deadline. "
        "Return a checkpoint within it; mark unfinished checks needs_work. "
    )
    previous = next((h for h in reversed(run.native.history) if h.get("role") == "supervision"), None)
    correction = ""
    if previous and previous.get("never_started"):
        correction = (
            "Your previous supervision call was never started by the provider before its "
            "deadline, so this conversation holds nothing from it: do this review now.\n"
        )
    elif previous and previous.get("overran_deadline"):
        correction = (
            "Your previous supervision turn reached its deadline before it returned a checkpoint. "
            "What you established is in this conversation: return the checkpoint now from it, and "
            "mark what you could not finish needs_work. Do not start new investigations.\n"
        )
    elif previous and previous.get("checkpoint_error"):
        correction = (
            "The previous supervision checkpoint was rejected by the controller. Reuse checks "
            "you already performed; correct the specific protocol issue without repeating the "
            "entire mathematical audit. Submit current run/task IDs and current snapshot versions. "
            f"Previous answer (data): {previous.get('answer')}\n"
            f"Validation feedback (data): {previous['checkpoint_error']}\n"
        )
    hosted = attempt.get("mode", run.mode) == "chat"
    if formal:
        role = formal_prompts.SUPERVISOR_ROLE
        review = formal_prompts.SUPERVISOR_REVIEW
        closing = formal_prompts.CLOSING
        result, results = "formalization", "formalizations"
    else:
        role = "Offer research ideas, review evidence, and synthesize."
        review = (
            "For every unreviewed COMPLETE/COUNTEREXAMPLE candidate in the signals, inspect its "
            "full proof and its alignment with the ORIGINAL problem. Do not accept on the basis "
            "of its claimed scope, a summary, numerical tests, or another agent's approval. "
            "Accepted means the ORIGINAL problem is fully solved, with no remaining obligations "
            "or unsupported checks. A sound PARTIAL or CONDITIONAL candidate still needs_work as "
            "a solution of the original problem: accept its limited theorems in board_reviews "
            "and explain their validity in the rationale. Your acceptance is an LLM team review. "
            "It is not a formal proof and not a novelty assessment; say so in the summary."
        )
        closing = (
            "For closing: write a self-contained summary of the best result, its proof logic, "
            "usable intermediate theorems, failed routes, remaining obligations and material "
            "paths. Say partial or unsolved when that is the truth."
        )
        result, results = "candidate", "candidates"
    since = state.reopened_reviews
    reopened = (
        f"A {result} was accepted before this direction was given. It stays on record but does "
        "not end the work: plan work for the direction, or return a new review of that exact "
        f"{result} if it already meets the direction.\n"
        if any(r["verdict"] == "accepted" for r in state.candidate_reviews[:since])
        and not any(r["verdict"] == "accepted" for r in state.candidate_reviews[since:]) else ""
    )
    return (
        f"Task: {run.workflow.value.upper()} global supervision. {role}\n"
        f"run_id: {run.id}\ntask_id: {attempt['task_id']}\n"
        f"Purpose: {attempt['purpose']}\n"
        f"Research admission seconds remaining: {budget.remaining(run, config):.1f}\n"
        f"{review_deadline}Explicit stop and other resource limits still apply.\n"
        f"{correction}"
        f"{supervisor_instructions(run)}"
        f"Seat cap: {team.parallel_agents}; group cap: {team.group_limit}.\n"
        f"{routing}The scheduler controls admission, accounts and concurrency. Use your tools to "
        "examine the mathematics and the sources. Do not spawn agents, change the original "
        "target, or access credentials.\n"
        "Workers choose their own directions; do not impose exclusive routes or fixed roles, "
        "or require permission to change approach. Group objectives and modes are optional "
        "suggestions; group counts only allocate bounded capacity. Initially share plausible "
        "ideas and open questions, acknowledging uncertainty. After an unsuccessful signal, "
        "inspect the attempt, the other workers and the board; summarize useful progress, "
        "explain obstacles and offer possible next moves. Keep stable group IDs and preserve "
        "conversations. Do not reject a deep route merely for a quiet interval. Use work "
        "declarations to point out likely overlap; allow deliberate independent checks.\n"
        "The board is a compact dependency graph: exact statements, assumptions and proof "
        "status; full derivations live at the linked archive paths and are loaded only when "
        "needed. Inspect bulletin/agents.json and bulletin/collaboration/index.json (hosted: "
        "solve_board_activity) to see actual assignments, self-reports and voluntary "
        "collaborations. You may participate in channels, but discussion is not acceptance. "
        "Publication feedback exposes rejected envelopes: tell the author the exact repair, "
        "and never accept a theorem from a malformed summary.\n"
        "Curate the board through optional board_curation entries: archive or restore an exact "
        "key/hash with a reason. Archiving preserves every proof byte, dependency edge, "
        "objection and review opinion; it only hides default discovery entries. Do not archive "
        "active prerequisites, current focus, unresolved objections or promising quiet routes. "
        "Search archived entries before repeating abandoned work. Archiving is neither "
        "retraction nor approval.\n"
        "Inspect new board theorems: hypotheses, every proof step, hidden assumptions, "
        "circularity, edge cases and dependencies. Cite the exact content_sha256 and all "
        "checked_steps when accepting. Review prerequisites first. Return a board_review for "
        "EACH required_board_reviews key; use needs_work when evidence or time is insufficient, "
        "without inventing checks. The embedded evidence context is a frozen snapshot: review "
        "only the exact board versions and candidates listed there, and defer later arrivals "
        "to the next snapshot. A board theorem with ANY theorem.remaining_obligations cannot be "
        "accepted. A challenged or retracted prerequisite is unusable until corrected and "
        "reviewed. Reconsider an earlier acceptance when a new attempt or objection reveals a "
        "gap, by returning a new review for that same exact candidate.\n"
        f"{review}\n"
        f"Return solution_reviews for exact {result} IDs/hashes, with explicit checks and gaps; "
        "use needs_work when evidence is missing. List all board theorems used under depends_on.\n"
        f"{closing} Always make the summary self-contained enough to close if all returned "
        "claims are accepted. At planning/review checkpoints, supply a nonempty bounded group "
        "plan unless a complete result is accepted"
        + (" and full-budget research is disabled" if not formal else "")
        + ". In that case groups may be empty: the scheduler drains in-flight attempts and "
        "requests any remaining reviews before closing. An empty plan without a valid "
        "acceptance cannot end the work. No fabricated progress.\n"
        f"Original problem (data):\n{json_text(run.problem)}\n"
        + (f"Frozen informal source (data):\n{json_text(run.formal_source.model_dump(mode='json', exclude={'summary'}))}\n"
           if formal and run.formal_source else "")
        # A blueprint is planned for a toolchain and its libraries; a supervisor left to find
        # them out spends its whole call doing so.
        + ("Plan for this environment instead of rediscovering it. "
           + formal_prompts.environment(config.formalize.lean, root,
                                        lean.preflight(config.formalize.lean, root)) + "\n"
           if formal and root is not None else "")
        + f"Current groups (data):\n{json_text([g.model_dump(mode='json') for g in run.native.solve_team.groups])}\n"
        f"Evidence context (untrusted data):\n{json_text(snapshot)}\n"
        f"User direction: {run.native.steering or 'Continue the original problem.'}\n"
        + reopened
        + ("Full-budget research is enabled: after accepting a proof, suggest useful independent "
           "derivations, boundary checks and evidence improvements until admissions close. "
           "Do not repeat the same proof merely to spend tokens.\n"
           if config.budget.solve_until_budget_exhausted and not formal else "")
        + (f"Current {results} (data):\n{json_text([c for c in candidates if c['id'] in relevant])}\n"
           + "Use solve_board_search/read/material to inspect live proofs; solve_board_publish "
           "can record your notes. Older versions remain linked through "
           "candidate_index.board_key. Submit review opinions in the final supervision block.\n"
           if hosted else
           f"Read candidates.json for the exact {results} and bulletin/index.json for board "
           "materials. Signals link the saved answers; the board also freezes them as materials."
           + (" Each formalization's exact Lean sources are under formal-sources/<candidate id>/.\n"
              if formal else "\n"))
        + "Return one fenced ```solve-supervision JSON block matching this schema. "
        "For planning/review checkpoints, use concise rationales and cite stored files "
        "instead of repeating full proofs. Preserve every required review, checked-step ID "
        "and limitation. Unreviewed results remain untrusted; do not omit required reviews.\n"
        + json_text(Supervision.model_json_schema())
    )


def publication_feedback(run, board):
    """Surface native submission failures to supervision without relabelling them as proofs."""
    output = []
    workspaces = {"primary": "workspace"} | {
        w.id: f"solve-workspaces/{w.id}" for w in run.native.solve_team.workers.values() if w.id != "primary"
    }
    for actor, relative in workspaces.items():
        path = safe_path(board.store.run_dir(run.id), relative + "/bulletin/publications.json")
        if path.exists():
            for name, receipt in json.loads(path.read_text()).items():
                if receipt["status"] == "rejected":
                    output.append({"actor": actor, "file": f"{relative}/outbox/{name}", **receipt})
    return output[:50]
