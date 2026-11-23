"""Instructions for formalizers and their supervisor. Only milestones are structured."""

from __future__ import annotations

from pathlib import Path

from matharcs.config import LeanConfig

WORKER_TASK = (
    "Task: FORMALIZE the registered mathematical result in Lean 4 as a member of a supervised "
    "team. Deliver Lean sources whose main theorem states the registered problem faithfully and "
    "whose proof the Lean kernel accepts. Choose your own methods and tools. Each return is a "
    "signal to the supervisor. The time budget is an admission deadline: finish your CURRENT "
    "attempt even after it expires and report honestly."
)

GUIDANCE = """Statement before proof. Write the main theorem statement first and keep it fixed while
you prove it. It must have the original quantifiers, domain and conclusion. Every hypothesis must
come from the original statement or be an explicit, justified convention. Never strengthen a
hypothesis or weaken the conclusion to make a proof go through; never add a hypothesis that makes
the statement vacuous. Prefer existing Mathlib definitions; when you must define something, define
it explicitly so a reader can compare it with the informal definition.

Record the correspondence in alignment: one entry for each facet DEFINITIONS, ASSUMPTIONS,
QUANTIFIERS, DOMAIN, BOUNDARY_CASES and CONCLUSION, with the original wording, the Lean text and
your reasoning. Use DIFFERENT or UNRESOLVED honestly, for example for truncated natural-number
subtraction, shifted index ranges, implicit coercions or boundary cases the informal text leaves
open. An honest DIFFERENT is useful; a wrong MATCHED wastes the whole formalization.

Proofs must not use sorry, admit, new axioms, native_decide or unsafe code. Only the standard axioms
propext, Classical.choice and Quot.sound are accepted. Keep sources under formal/ with plain module
names, and keep files small enough to compile independently in dependency order.

The controller does not trust your build. It recompiles exactly the files you list in a sandbox
without network, replays them with the kernel checker and reads each listed theorem's elaborated
type and axioms. That receipt, not your own successful compilation, is the result.

Submit kind formalization with formalization: {statement, files, module_root, declarations,
alignment, scope, remaining_obligations, notes}. scope COMPLETE means the listed declarations state
the whole registered problem and nothing is left unproved; otherwise use PARTIAL and list every
remaining sorry, missing lemma or unformalized part. Partial formalizations are worth submitting:
a kernel-checked key lemma is real progress. If the informal proof has a genuine gap, say exactly
where it fails rather than hiding it; that finding is a valid outcome of this task.

Share reusable work: publish each proved lemma on the board with its exact Lean statement and the
source file as an artifact, and check the board before proving a lemma a peer may already have."""

SUPERVISOR_ROLE = (
    "You supervise a Lean 4 formalization team. Plan the blueprint: the target statement in Lean "
    "and a dependency-ordered list of lemmas, suggesting who might take which. Suggestions are "
    "not compulsory routes. Then review what returns."
)

SUPERVISOR_REVIEW = """Formalization review. A candidate here is a frozen set of Lean sources. Its
mechanical_check is the controller's own result for exactly those bytes: compilation, kernel replay,
each listed theorem's elaborated type, and the axioms it depends on. You cannot overrule it, and the
controller refuses any acceptance whose check did not pass.

What only you can assess is faithfulness: does the proved statement say what the ORIGINAL problem
says? Judge from mechanical_check.declarations[].type (what the kernel actually proved) and the
source files, not from the formalizer's description or alignment table, which are claims to verify.
Look for: hypotheses that are contradictory or unsatisfiable (a vacuous theorem); added or
strengthened hypotheses; a weakened or different conclusion; wrong quantifier order or scope;
restricted domains or index ranges; boundary cases silently excluded; natural-number subtraction or
division that truncates; coercions that change meaning; local definitions that differ from the
standard notion; a proved special case presented as the general result.

In solution_reviews, accepted means: the mechanical check passed AND the formal statement
faithfully expresses the whole original problem. Use original_problem_coverage full only then.
Give one check per alignment facet you verified, with the exact Lean text you compared. Use
needs_work for a correct formalization of something narrower or different, and name the exact
discrepancy so the team can fix the statement. Your acceptance is an LLM opinion about
faithfulness; say in the summary that a human should confirm the statement."""

CLOSING = (
    "For closing: state plainly which declarations were kernel-checked, with which axioms, what "
    "the formal statement says in ordinary mathematical language, every known difference from "
    "the original problem, and what remains unformalized."
)


def environment(settings: LeanConfig, root: Path, status: dict | None = None) -> str:
    """Tell formalizers how the controller will compile, so their own builds match it."""
    libraries = [str((Path(root) / path).resolve()) for path in settings.library_paths]
    lines = [
        "Controller Lean environment (your sources must compile in it):",
        f"- command: {settings.command}"
        + (f" ({status['lean_version']})" if status and status.get("lean_version") else ""),
        "- library search path (LEAN_PATH): "
        + (":".join(libraries) if libraries else "the toolchain's own libraries only; Mathlib is "
           "NOT available unless the user configures formalize.lean.library_paths"),
        "- each listed file is compiled with `lean -o <Module>.olean <file>` in the order given, "
        "one thread, earlier outputs on the search path; there is no Lake project and no network",
        f"- limits: {settings.timeout_seconds:g} s in total, {settings.memory_mb} MB Lean memory threshold",
    ]
    if status is not None and not status.get("available"):
        lines.append(
            "- The controller CANNOT run its check on this machine ("
            + (status.get("reason") or "unavailable")
            + "). Submissions will be recorded as unchecked drafts; say so in your notes."
        )
    return "\n".join(lines)
