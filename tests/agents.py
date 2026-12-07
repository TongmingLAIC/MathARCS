"""Deterministic stand-ins for agents and for the Lean check. No model is ever called."""

import json
import re
import threading

from matharcs.config import Agent, Config
from matharcs.providers.base import BackendResult, BackendStatus

# The pool agent of a test configuration; seats are agent, agent-2, ... and workers slot-agent-N.
AGENT = "agent"


def pooled(config: Config, *ids: str) -> Config:
    """Seat a test configuration's own route in its pool.

    Each id (default: one, AGENT) becomes an ordinary config.yaml agent on a deep copy of
    ``config.backend``; the copy keeps the validator from writing the id into the template.
    Replaces ``config.agents`` and returns the config. Copies do not follow later route edits:
    call it again after changing ``config.backend``. Never use it on a run's pinned config.
    """
    config.agents = [Agent(id=identifier, backend=config.backend.model_copy(deep=True))
                     for identifier in ids or (AGENT,)]
    return config

STATEMENT = "For every natural n, n + 0 = n."
LEAN = "theorem add_zero' (n : Nat) : n + 0 = n := by\n  rfl\n"
PASSING = {"status": "KERNEL_REPLAYED", "lean_version": "Lean (version 4.0.0-test)",
           "declarations": [{"name": "add_zero'", "module": "Main",
                             "type": "forall (n : Nat), Eq (HAdd.hAdd n 0) n", "axioms": []}],
           "steps": [], "source_scan": {"placeholders": [], "truncated": False},
           "statement_alignment": "NOT_CERTIFIED"}
FAILING = {"status": "ERROR", "reason": "compile-0 did not complete successfully", "declarations": [],
           "steps": [], "source_scan": {"placeholders": [], "truncated": False},
           "statement_alignment": "NOT_CERTIFIED"}


def fake_lean(monkeypatch, receipts=None, *, available=True):
    """Replace the controller's Lean check; ``receipts`` are returned in order, then PASSING."""
    from matharcs.formalize import lean

    queue, calls = list(receipts or []), []

    def check(store, run_id, settings, submission, **kwargs):
        calls.append(submission)
        receipt = dict(queue.pop(0) if queue else PASSING)
        receipt["submission_sha256"] = lean.submission_hash(submission)
        return receipt

    monkeypatch.setattr(lean, "check_submission", check)
    monkeypatch.setattr(lean, "preflight", lambda settings, root: {
        "available": available, "lean_version": PASSING["lean_version"] if available else None,
        "libraries": 0, "missing": [] if available else ["lean"],
        "reason": None if available else "The independent Lean check needs lean on PATH."})
    return calls


def block(tag, payload):
    return f"```{tag}\n" + json.dumps(payload) + "\n```\n"


class TeamBackend:
    """A scripted supervisor and scripted workers for Solve and Formalize campaigns."""

    def __init__(self, *, complete=True, verdict="accepted", agents=1, research=None,
                 supervision=None, lean_source=LEAN):
        self.calls, self.research_turns = [], 0
        self.complete, self.verdict, self.agents = complete, verdict, agents
        self.research, self.supervision, self.lean_source = research, supervision, lean_source
        self.lock = threading.Lock()

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        ids = dict(re.findall(r"(?m)^(run_id|task_id): (.+)$", prompt))
        supervising = bool(re.search(r"(?m)^Task: (SOLVE|FORMALIZE) global supervision", prompt))
        formal = "Task: FORMALIZE" in prompt
        author = "supervisor" if supervising else "primary" if workspace.name == "workspace" else workspace.name
        with self.lock:
            self.calls.append({"author": author, "session": kwargs.get("session_id"), "prompt": prompt,
                               "directory": directory, "workspace": workspace, "timeout": timeout})
            if not supervising:
                self.research_turns += 1
            turn = self.research_turns
        kwargs["on_session"]("session-" + author)
        if supervising:
            context = json.loads((workspace / "supervision-context.json").read_text())
            candidates = {c["id"]: c for c in json.loads((workspace / "candidates.json").read_text())}
            reviews = []
            for signal in context["signals"]:
                if signal["status"] != "claimed_complete":
                    continue
                c = candidates[signal["candidate_id"]]
                accepted = self.verdict == "accepted"
                reviews.append({
                    "candidate_id": c["id"], "candidate_sha256": c["sha256"], "verdict": self.verdict,
                    "original_problem_coverage": "full" if accepted else "partial",
                    "rationale": "Compared quantifier, domain and conclusion with the problem.",
                    "checks": [{"claim": c["claim"], "reasoning": "Definitional.",
                                "status": "supported" if accepted else "gap"}],
                    "remaining_obligations": [] if accepted else ["State the boundary case"]})
            # agents="all" plans every seat of whatever team this run has.
            cap = int(re.search(r"Seat cap: (\d+)", prompt)[1])
            planned = cap if self.agents == "all" else self.agents
            payload = {**ids, "rationale": "Use the definition.",
                       "groups": [{"id": "algebra", "agents": planned, "objective": "Prove the identity."}],
                       "solution_reviews": reviews, "board_reviews": [],
                       "summary": "Target inspected; a human should confirm the statement."}
            for node in context["board"]["nodes"]:
                if node["key"] in context["required_board_reviews"]:
                    payload["board_reviews"].append({
                        "key": node["key"], "content_sha256": node["content_sha256"],
                        "verdict": "accepted", "rationale": "Checked.", "checked_steps": ["definition"]})
            if self.supervision:
                self.supervision(self, payload, context, kwargs)
            text = block("solve-supervision", payload)
        else:
            if self.research:
                self.research(self, author, workspace, kwargs, turn)
            scope = "COMPLETE" if self.complete else "PARTIAL"
            obligations = [] if self.complete else ["Remaining case"]
            if formal:
                (workspace / "formal").mkdir(exist_ok=True)
                (workspace / "formal" / "Main.lean").write_text(self.lean_source)
                payload = {**ids, "kind": "formalization", "conclude": self.complete,
                           "summary": f"Formalization attempt {turn}.",
                           "formalization": {
                               "statement": "theorem add_zero' (n : Nat) : n + 0 = n",
                               "files": ["formal/Main.lean"], "module_root": "formal",
                               "declarations": ["add_zero'"], "scope": scope,
                               "remaining_obligations": obligations,
                               "alignment": [{"facet": "CONCLUSION", "original": "n + 0 = n",
                                              "formal": "n + 0 = n", "assessment": "MATCHED",
                                              "reasoning": "Identical."}]}}
            else:
                payload = {**ids, "kind": "candidate", "conclude": self.complete,
                           "summary": f"Attempt {turn} returned.",
                           "candidate": {"claim": STATEMENT, "proof": f"By definition. Version {turn}.",
                                         "scope": scope, "remaining_obligations": obligations}}
            text = block("matharcs", payload)
        return BackendResult(BackendStatus.COMPLETED, text=text, invoked=True,
                             usage={"input_tokens": 10, "output_tokens": 2})


class AssistantBackend:
    """One scripted assistant turn for Find or Organize."""

    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def invoke_native(self, prompt, directory, workspace, timeout, **kwargs):
        ids = dict(re.findall(r"(?m)^(run_id|task_id): (.+)$", prompt))
        self.calls.append({"prompt": prompt, "workspace": workspace, "reviewer": kwargs.get("reviewer")})
        kwargs["on_session"]("session-assistant")
        payload = self.payload(self, workspace) if callable(self.payload) else self.payload
        return BackendResult(BackendStatus.COMPLETED, text=block("matharcs", {**ids, **payload}),
                             invoked=True, usage={"input_tokens": 5, "output_tokens": 1})
