"""Responses HTTP contract tests use scripted responses, never real model quota."""

import json
import re
import time

import httpx
import pytest
import yaml
from agents import AGENT, pooled
from pydantic import ValidationError
from typer.testing import CliRunner

from matharcs.cli import app
from matharcs.config import Config
from matharcs.models import Level, OpenStatus, Problem, Run, State, Workflow
from matharcs.providers.base import BackendStatus
from matharcs.providers.chat import ChatBackend
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.solve.attempts import CONVERSATION_TOKENS
from matharcs.storage.core import Store

WORKFLOWS = [Workflow.FIND, Workflow.SOLVE]
# A lone assistant fails outright; a team pauses with the error so every member's work is kept.
FAILURE = {Workflow.FIND: State.FAILED, Workflow.SOLVE: State.PAUSED}
# One Find turn; Solve is the supervisor's plan, one research turn and the review of its claim.
CALLS = {Workflow.FIND: 1, Workflow.SOLVE: 3}


def problem():
    return Problem(
        id="odd-sum",
        title="Sum of the first n odd integers",
        statement="For every integer n ≥ 0, ∑_{k=1}^n (2k−1) = n².",
    )


def start(engine, config, workflow):
    """Find takes selection criteria; Solve takes a registered problem."""
    return engine.create(
        config, None if workflow == Workflow.FIND else problem(), workflow=workflow
    )


def unresolved(run):
    """The hosted call whose outcome is still unknown: the assistant's, or a team member's."""
    return run.native.active_attempt or run.native.solve_team.active_attempts


def identifiers(prompt):
    return dict(re.findall(r"^(run_id|task_id): (.+)$", prompt, re.MULTILINE))


def supervising(prompt):
    return bool(re.search(r"^Task: SOLVE global supervision", prompt, re.MULTILINE))


def embedded(prompt, heading):
    """JSON data the harness inlined into a hosted prompt after ``heading``."""
    return json.JSONDecoder().raw_decode(prompt.split(heading + "\n", 1)[1])[0]


def milestone(prompt):
    fields = identifiers(prompt)
    if "Task: FIND" in prompt:
        problem = {
            "id": "test-open-problem",
            "title": "Scripted discovery fixture",
            "statement": "A precisely stated test problem",
            "status": "OPEN",
            "source_url": "https://example.org/problem",
            "status_evidence": ["https://example.org/problem", "https://example.net/paper"],
            "selection_reason": "A small test case, not a real open problem",
            "difficulty_estimate": "Small fixture",
            "verification_feasibility": "Check algebra",
        }
        return dict(
            fields,
            kind="selection",
            summary="Compared problems",
            problem=problem,
            shortlist=[
                problem,
                dict(
                    problem,
                    id="second-test-problem",
                    statement="A different test question in the same source",
                ),
            ],
        )
    return dict(
        fields,
        kind="candidate",
        conclude=True,
        candidate={"claim": "A precise test claim", "proof": "A scripted test proof", "scope": "COMPLETE"},
    )


def supervision(prompt, verdict="accepted"):
    """The team supervisor: seat one researcher and review every complete claim it is shown."""
    context = embedded(prompt, "Evidence context (untrusted data):")
    candidates = {c["id"]: c for c in embedded(prompt, "Current candidates (data):")}
    accepted = verdict == "accepted"
    reviews = [
        {
            "candidate_id": candidate["id"],
            "candidate_sha256": candidate["sha256"],
            "verdict": verdict,
            "original_problem_coverage": "full" if accepted else "partial",
            "rationale": "Scripted comparison with the registered problem, not model quality",
            "checks": [{"claim": candidate["claim"], "reasoning": "Fixture algebra",
                        "status": "supported" if accepted else "gap"}],
            "remaining_obligations": [] if accepted else ["Fixture gap"],
        }
        for candidate in (
            candidates[signal["candidate_id"]]
            for signal in context["signals"] if signal["status"] == "claimed_complete"
        )
    ]
    return dict(
        identifiers(prompt),
        rationale="Scripted plan",
        groups=[{"id": "algebra", "agents": 1, "objective": "Prove the identity."}],
        solution_reviews=reviews,
        summary="Scripted synthesis; a team review is not a formal verification",
    )


def answer(prompt, checkpoint=None, verdict="accepted"):
    if checkpoint is None and supervising(prompt):
        return "# Supervision\n\n```solve-supervision\n" + json.dumps(supervision(prompt, verdict)) + "\n```\n"
    return (
        "# Full mathematical answer\n\n```matharcs\n"
        + json.dumps(checkpoint or milestone(prompt))
        + "\n```\n"
    )


def response(identifier, prompt, *, status="completed", checkpoint=None, verdict="accepted"):
    return {
        "id": identifier,
        "status": status,
        "model": "configured-test-model",
        "output": [
            {
                "type": "web_search_call",
                "status": "completed",
                "action": {
                    "type": "search",
                    "query": "fixture prior theorem erratum",
                    "sources": [
                        {"url": "https://example.org/problem"},
                        {"url": "https://example.net/paper"},
                    ],
                },
            },
            {"type": "code_interpreter_call", "code": "print(1 + 1)"},
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": answer(prompt, checkpoint, verdict)},
                ],
            },
        ]
        if status == "completed"
        else [],
        "usage": {
            "input_tokens": 20,
            "output_tokens": 10,
            "input_tokens_details": {"cached_tokens": 3},
        }
        if status == "completed"
        else None,
    }


@pytest.fixture
def chat_config(monkeypatch):
    monkeypatch.setenv("MATHARCS_TEST_KEY", "test-secret-never-persist")
    config = Config()
    config.backend.mode = "chat"
    config.backend.model = "configured-test-model"
    config.backend.chat.api_key_env = "MATHARCS_TEST_KEY"
    config.backend.chat.poll_interval_seconds = 0.001
    config.budget.max_iterations = 8
    # The pool's one agent, `agent`, is a Responses API agent on this route. A test that
    # changes the route seats it again (pooled), as a person edits the agent itself.
    return pooled(config)


@pytest.fixture
def api(monkeypatch):
    requests = []

    def install(handler=None):
        def serve(request):
            requests.append(request)
            if handler:
                return handler(request)
            data = json.loads(request.content)
            return httpx.Response(200, json=response(f"resp_test_{len(requests)}", data["input"]))

        monkeypatch.setattr(
            ChatBackend,
            "_client",
            lambda self: httpx.Client(
                base_url=self.config.chat.base_url + "/",
                headers={"Authorization": "Bearer test-secret-never-persist"},
                transport=httpx.MockTransport(serve),
            ),
        )
        return requests

    return install


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_find_and_solve_use_automatic_chat_api(store, chat_config, api, workflow):
    requests = api()
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    assert run.state == State.COMPLETED and run.iteration == CALLS[workflow]
    assert len(requests) == CALLS[workflow] and {r.method for r in requests} == {"POST"}
    payloads = [json.loads(r.content) for r in requests]
    for payload in payloads:
        assert payload["background"] and payload["store"]
        hosted = [tool for tool in payload["tools"] if tool["type"] != "function"]
        assert {tool["type"] for tool in hosted} == {"web_search", "code_interpreter"}
        # Only a team member additionally gets the run's own shared-board functions.
        local = [tool["name"] for tool in payload["tools"] if tool["type"] == "function"]
        assert bool(local) == (workflow == Workflow.SOLVE)
        assert all(name.startswith("solve_board_") for name in local)
        assert "max_tool_calls" not in payload and "max_output_tokens" not in payload
    assert run.usage.input_tokens == 20 * CALLS[workflow] and run.usage.unknown_calls == 0
    assert run.native.history[0]["runtime"]["tools_observed"] == [
        "code_interpreter_call",
        "web_search_call",
    ]
    if workflow == Workflow.FIND:
        assert len(run.shortlist) == 2 and not run.candidates
        assert run.problem.status == OpenStatus.UNKNOWN
        assert run.problem.evidence_assessment.observed_queries == ["fixture prior theorem erratum"]
        assert store.load_problem(run.shortlist[1].id).selection_reason
        assert (store.run_dir(run.id) / "literature/selection.json").exists()
        assert run.native.solver_response_id == "resp_test_1"
    else:
        team = run.native.solve_team
        # A supervisor's acceptance is a team review of this exact version, never a formal check.
        assert run.candidates[0].level == Level.TEAM_ACCEPTED and run.candidates[0].formal is None
        assert team.campaign.accepted_candidate_id == run.candidates[0].id
        # The review runs in the supervisor's own conversation, never in the researcher's.
        assert run.native.solver_response_id is None
        assert team.workers["primary"].response_id == "resp_test_2"
        assert team.supervisor_response_id == "resp_test_3"
    for path in store.run_dir(run.id).rglob("*"):
        if path.is_file():
            assert b"test-secret-never-persist" not in path.read_bytes()


def test_openai_responses_default_model_and_effort_reach_request(store, monkeypatch, api):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-default-test-key")
    monkeypatch.setenv("OPENAI_MODEL", "environment-model-must-not-override-default")
    # A config.yaml agent that sets only its kind: the model and effort are the defaults.
    config = Config.model_validate({"agents": [{"id": AGENT, "backend": {"mode": "chat"}}]})
    requests = api()
    engine = Orchestrator(store)
    run = engine.drive(engine.create(config, problem=problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED and len(requests) == CALLS[Workflow.SOLVE]
    for request in requests:
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-6-astra"
        assert payload["reasoning"]["effort"] == "max"


def test_solve_chains_each_conversation_but_reviews_in_a_separate_one(store, chat_config, api):
    verdicts = iter(["needs_work", "accepted"])

    def serve(request):
        prompt = json.loads(request.content)["input"]
        # The plan has no signal to review; each later supervision reviews one returned claim.
        reviewing = supervising(prompt) and embedded(prompt, "Evidence context (untrusted data):")["signals"]
        verdict = next(verdicts) if reviewing else "accepted"
        return httpx.Response(200, json=response(f"resp_test_{len(requests)}", prompt, verdict=verdict))

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, problem(), workflow=Workflow.SOLVE).id)
    # Plan, research, review (needs work), research again, review (accepted).
    assert run.state == State.COMPLETED and run.iteration == 5
    payloads = [json.loads(r.content) for r in requests]
    assert [supervising(p["input"]) for p in payloads] == [True, False, True, False, True]
    assert "previous_response_id" not in payloads[0]
    assert "previous_response_id" not in payloads[1]
    assert payloads[2]["previous_response_id"] == "resp_test_1"
    assert payloads[3]["previous_response_id"] == "resp_test_2"
    assert payloads[4]["previous_response_id"] == "resp_test_3"
    team = run.native.solve_team
    assert team.workers["primary"].response_id == "resp_test_4"
    assert team.supervisor_response_id == "resp_test_5"
    assert [c.level for c in run.candidates] == [Level.CLAIMED, Level.TEAM_ACCEPTED]
    assert [r["verdict"] for r in team.campaign.candidate_reviews] == ["needs_work", "accepted"]


@pytest.mark.parametrize(
    "effort,mode,expected",
    [
        (None, None, {}),
        ("max", None, {"effort": "max"}),
        (None, "pro", {"mode": "pro"}),
        ("max", "pro", {"effort": "max", "mode": "pro"}),
        ("max", "standard", {"effort": "max", "mode": "standard"}),
    ],
)
def test_chat_reasoning_controls_are_independent(store, chat_config, api, effort, mode, expected):
    chat_config.backend.model = "gpt-6-astra"
    chat_config.backend.reasoning_effort = effort
    chat_config.backend.chat.reasoning_mode = mode
    pooled(chat_config)
    observed = {"effort": effort or "medium", "mode": mode or "standard"}

    def serve(request):
        payload = json.loads(request.content)
        value = response(f"resp_reasoning_{len(requests)}", payload["input"])
        value.update(model="gpt-6-astra", reasoning=observed)
        return httpx.Response(200, json=value)

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED and len(requests) == CALLS[Workflow.SOLVE]
    for request in requests:
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-6-astra"
        assert payload.get("reasoning", {}) == expected
        if not expected:
            assert "reasoning" not in payload
        hosted = {tool["type"] for tool in payload["tools"]} - {"function"}
        assert hosted == {"web_search", "code_interpreter"}
    for entry in run.native.history:
        assert entry["runtime"]["reasoning_effort"] == observed["effort"]
        assert entry["runtime"]["reasoning_mode"] == observed["mode"]
    persisted = store.load(run.id)
    assert persisted.config["backend"]["chat"]["reasoning_mode"] == mode
    assert persisted.config["backend"]["reasoning_effort"] == effort


def test_requested_pro_does_not_fabricate_observed_mode(store, chat_config, api):
    chat_config.backend.chat.reasoning_mode = "pro"
    pooled(chat_config)
    api()  # This fixture does not report effective reasoning settings.
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, problem(), workflow=Workflow.SOLVE).id)
    assert all(entry["runtime"]["reasoning_mode"] is None for entry in run.native.history)
    # The record keeps the request and the observation apart: the frozen configuration
    # says what was asked for, the saved turns say what the API reported.
    root = store.run_dir(run.id)
    assert "`config.yaml`" in (root / "report.md").read_text()
    frozen = yaml.safe_load((root / "config.yaml").read_text())
    assert frozen["backend"]["chat"]["reasoning_mode"] == "pro"
    assert frozen["solve"]["agent_slots"][0]["backend"]["chat"]["reasoning_mode"] == "pro"
    saved = json.loads((root / "metadata.json").read_text())
    assert [entry["runtime"]["reasoning_mode"] for entry in saved["native"]["history"]] == [None] * 3


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_chat_token_budget_uses_reported_values(store, chat_config, api, workflow):
    def serve(request):
        prompt = json.loads(request.content)["input"]
        checkpoint = None if supervising(prompt) else dict(identifiers(prompt), kind="progress")
        return httpx.Response(200, json=response("resp_progress", prompt, checkpoint=checkpoint))

    requests = api(serve)
    chat_config.budget.max_input_tokens = 15
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    assert run.state == State.PAUSED and len(requests) == 1
    assert run.usage.input_tokens == 20 and "Measured input_tokens" in run.stop_reason


@pytest.mark.parametrize("workflow", WORKFLOWS)
@pytest.mark.parametrize("status", [400, 401, 429])
def test_api_errors_are_not_retried_or_switched(store, chat_config, api, status, workflow):
    requests = api(lambda req: httpx.Response(status, json={"error": "test-secret-never-persist"}))
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    assert run.state == (State.RATE_LIMITED if status == 429 else FAILURE[workflow])
    assert len(requests) == 1
    assert run.mode == "chat" and str(status) in run.last_error
    assert "test-secret-never-persist" not in run.last_error


def test_a_refusal_is_explained_in_the_providers_words_without_echoing_the_key(store, chat_config, api):
    """Only a standard error object's message and code are kept: bounded, and never the key."""
    api(lambda req: httpx.Response(404, json={"debug": "arbitrary-body-never-persist", "error": {
        "message": "The model `m` does not exist or you do not have access to it.\n"
                   "Key test-secret-never-persist was used. " + "x" * 3000,
        "type": "invalid_request_error", "param": None, "code": "model_not_found"}}))
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, Workflow.FIND).id)
    assert run.state == State.FAILED
    assert run.last_error.startswith(
        "Chat API HTTP 404: The model `m` does not exist or you do not have access to it. Key [key] was used. xxx")
    assert run.last_error.endswith("x (model_not_found)") and len(run.last_error) < 700
    saved = "".join(path.read_text(errors="ignore") for path in store.run_dir(run.id).rglob("*") if path.is_file())
    assert "The model `m` does not exist" in saved
    assert "test-secret-never-persist" not in saved and "arbitrary-body-never-persist" not in saved


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_pending_response_recovers_without_duplicate_creation(store, chat_config, api, workflow):
    saved = {}
    failure = [True]

    def serve(request):
        if request.method == "POST":
            prompt = json.loads(request.content)["input"]
            if saved:  # Only the first creation is left unresolved.
                return httpx.Response(200, json=response(f"resp_later_{len(requests)}", prompt))
            saved["prompt"] = prompt
            return httpx.Response(200, json=response("resp_recover", prompt, status="queued"))
        if failure[0]:
            failure[0] = False
            # A read that is not merely slow or dropped leaves the call to recovery.
            return httpx.Response(200, json=["not a response object"])
        return httpx.Response(200, json=response("resp_recover", saved["prompt"]))

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    assert run.state == FAILURE[workflow] and unresolved(run)
    assert run.iteration == 0 and run.usage.input_tokens is None
    run = engine.resume(run.id)
    assert run.state == State.COMPLETED and run.iteration == CALLS[workflow]
    assert run.usage.input_tokens == 20 * CALLS[workflow] and not unresolved(run)
    # The unresolved call is retrieved, never created again; a team then simply carries on.
    assert [r.method for r in requests] == ["POST", "GET", "GET"] + ["POST"] * (CALLS[workflow] - 1)


@pytest.mark.parametrize("error_type,ambiguous", [
    (httpx.ConnectError, False), (httpx.ConnectTimeout, False), (httpx.PoolTimeout, False),
    (httpx.ReadTimeout, True), (httpx.WriteError, True), (httpx.RemoteProtocolError, True),
])
def test_creation_failure_recovery_preserves_unknown_outcomes(
    tmp_path, chat_config, api, error_type, ambiguous,
):
    from dataclasses import asdict

    def fail(request):
        raise error_type("synthetic network failure", request=request)

    requests = api(fail)
    backend = ChatBackend(chat_config.backend)
    directory = tmp_path / "attempt"
    result = backend.invoke_native("research", directory, tmp_path, 20)
    assert result.pending == result.invoked == ambiguous
    assert len(requests) == 1
    # Recover an old receipt whose pre-connection failure was marked pending.
    legacy = asdict(result)
    legacy.update(pending=True, invoked=True, runtime={})
    (directory / "receipt.json").write_text(json.dumps({"result": legacy}))
    recovered = backend.recover_native(directory, 20)
    assert recovered.pending == ambiguous
    assert not recovered.invoked
    assert recovered.runtime.get("creation_status") == (None if ambiguous else "not_submitted")
    assert len(requests) == 1  # Recovery never resends the creation POST.


@pytest.mark.parametrize("conflicting_artifact", ["session.json", "tool-continuations", "tool-responses"])
def test_preconnection_receipt_with_continuation_evidence_stays_unknown(
    tmp_path, chat_config, api, conflicting_artifact,
):
    requests = api()
    (tmp_path / "request.json").write_text("{}")
    (tmp_path / "receipt.json").write_text(json.dumps({"result": {
        "status": "FAILED", "pending": True,
        "error": "Chat API ConnectError; artifacts preserved; no automatic retry",
    }}))
    (tmp_path / conflicting_artifact).touch()
    result = ChatBackend(chat_config.backend).recover_native(tmp_path, 20)
    assert result.pending and not requests


@pytest.mark.parametrize("workflow", WORKFLOWS)
@pytest.mark.parametrize("failure", [
    lambda request: (_ for _ in ()).throw(httpx.ConnectError("poll connection failed", request=request)),
    lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("poll read timed out", request=request)),
    lambda request: httpx.Response(503, json={"error": {"message": "busy"}}),
], ids=["connect", "read_timeout", "busy"])
def test_a_failed_read_of_a_submitted_response_is_read_again(store, chat_config, api, workflow, failure):
    saved = {}
    failures = [True]

    def serve(request):
        if request.method == "POST":
            prompt = json.loads(request.content)["input"]
            if saved:
                return httpx.Response(200, json=response(f"resp_later_{len(requests)}", prompt))
            saved["prompt"] = prompt
            return httpx.Response(200, json=response("resp_connected", prompt, status="queued"))
        if failures.pop() if failures else False:
            return failure(request)
        return httpx.Response(200, json=response("resp_connected", saved["prompt"]))

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    # Reading creates no work: the read is retried within the call, never the creation.
    assert run.state == State.COMPLETED and run.iteration == CALLS[workflow] and not unresolved(run)
    assert [r.method for r in requests] == ["POST", "GET", "GET"] + ["POST"] * (CALLS[workflow] - 1)
    logged = list(store.run_dir(run.id).glob("tasks/*/*/retrieval-errors.jsonl"))
    assert len(logged) == 1 and len(logged[0].read_text().splitlines()) == 1


def test_a_refused_read_is_not_retried(tmp_path, chat_config, api):
    def serve(request):
        if request.method == "POST":
            return httpx.Response(200, json=response("resp_gone", "x", status="queued"))
        return httpx.Response(404, json={"error": {"message": "No response found"}})

    requests = api(serve)
    result = ChatBackend(chat_config.backend).invoke_native("research", tmp_path / "attempt", tmp_path, 20)
    assert result.status == BackendStatus.FAILED and result.pending
    assert [r.method for r in requests] == ["POST", "GET"]


def test_reads_that_keep_failing_end_at_the_calls_deadline(tmp_path, chat_config, api):
    def serve(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json=response("resp_stuck", "x", status="cancelled"))
        if request.method == "POST":
            return httpx.Response(200, json=response("resp_stuck", "x", status="queued"))
        raise httpx.ReadTimeout("poll read timed out", request=request)

    requests = api(serve)
    started = time.monotonic()
    result = ChatBackend(chat_config.backend).invoke_native("research", tmp_path / "attempt", tmp_path, 3)
    assert time.monotonic() - started < 6
    assert result.status != BackendStatus.COMPLETED
    assert requests[-1].url.path.endswith("/cancel")
    # Every read failed, so nothing shows the provider began it.
    assert result.runtime.get("never_started")


@pytest.mark.parametrize("began", [False, True])
def test_a_supervision_call_the_provider_never_began_is_simply_asked_again(store, chat_config, api, began):
    """A call left queued past its deadline did no work: the team goes on, and the next
    supervision prompt asks for the review itself rather than for a lost checkpoint."""
    chat_config.solve.supervisor_timeout_seconds = 1.5
    prompts = []

    def serve(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json=response("resp_stuck", prompts[0], status="cancelled"))
        if request.method == "GET":
            return httpx.Response(200, json=response(
                "resp_stuck", prompts[0], status="in_progress" if began else "queued"))
        prompts.append(json.loads(request.content)["input"])
        if len(prompts) == 1:
            return httpx.Response(200, json=response("resp_stuck", prompts[0], status="queued"))
        return httpx.Response(200, json=response(f"resp_{len(prompts)}", prompts[-1]))

    api(serve)
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    first = run.native.history[0]
    assert first["role"] == "supervision" and first["overran_deadline"] is True
    assert bool(first.get("never_started")) == (not began)
    retry = next(p for p in prompts[1:] if "Task: SOLVE global supervision" in str(p))
    assert ("never started by the provider" in str(retry)) == (not began)
    assert ("reached its deadline before it returned a checkpoint" in str(retry)) == began


def test_a_supervision_call_read_back_on_resume_that_reaches_its_deadline_does_not_pause(store, chat_config, api):
    chat_config.solve.supervisor_timeout_seconds = 1.5
    prompts, reads = [], []

    def serve(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json=response("resp_stuck", prompts[0], status="cancelled"))
        if request.method == "GET":
            reads.append(request)
            if len(reads) == 1:  # An unusable answer leaves the call to recovery.
                return httpx.Response(200, json=["not a response object"])
            return httpx.Response(200, json=response("resp_stuck", prompts[0], status="queued"))
        prompts.append(json.loads(request.content)["input"])
        if len(prompts) == 1:
            return httpx.Response(200, json=response("resp_stuck", prompts[0], status="queued"))
        return httpx.Response(200, json=response(f"resp_{len(prompts)}", prompts[-1]))

    api(serve)
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, Workflow.SOLVE).id)
    assert run.state == State.PAUSED and unresolved(run)
    run = engine.resume(run.id)
    assert run.state == State.COMPLETED, run.last_error
    first = run.native.history[0]
    assert first["overran_deadline"] is True and first["never_started"] is True


def test_ctrl_c_cancels_remote_work(store, chat_config, api):
    saved = {}

    def serve(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(
                200, json=response("resp_cancel", saved["prompt"], status="cancelled")
            )
        if request.method == "GET":
            raise KeyboardInterrupt
        saved["prompt"] = json.loads(request.content)["input"]
        return httpx.Response(200, json=response("resp_cancel", saved["prompt"], status="queued"))

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and not run.native.active_attempt
    assert requests[-1].url.path.endswith("/cancel")


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_missing_key_and_forbidden_api_billing_fail_without_network(
    store, chat_config, api, monkeypatch, workflow,
):
    requests = api()
    monkeypatch.delenv("MATHARCS_TEST_KEY")
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    assert run.state == FAILURE[workflow] and run.iteration == 0
    assert "MATHARCS_TEST_KEY" in run.last_error
    chat_config.budget.allow_api_billing = False
    with pytest.raises(ValueError, match="forbids"):
        start(engine, chat_config, workflow)
    assert not requests


def test_legacy_zero_cost_limit_still_forbids_api_billing(store, chat_config):
    legacy = chat_config.model_dump(mode="json")
    del legacy["budget"]["allow_api_billing"]
    legacy["budget"]["max_external_cost_usd"] = 0
    migrated = Config.model_validate(legacy)
    assert migrated.budget.allow_api_billing is False
    with pytest.raises(ValueError, match="forbids"):
        Orchestrator(store).create(migrated, problem(), workflow=Workflow.SOLVE)


def test_old_manual_checkpoint_does_not_become_paid_chat(store, api):
    # MathARCS 0.1 saved manual handoffs as mode "chat", without an interface version.
    old = {
        "id": "run-123456789012",
        "mode": "chat",
        "execution": "native",
        "config": {"backend": {"mode": "chat"}},
    }
    with pytest.raises(ValidationError):
        Run.model_validate(old)
    with store.connect() as db:
        db.execute(
            "INSERT INTO runs VALUES (?, ?, ?)",
            (old["id"], "2025-01-01T00:00:00+00:00", json.dumps(old)),
        )
    requests = api()
    assert store.list_runs() == [] and store.legacy_run_count() == 1
    engine = Orchestrator(store)
    for operation in (engine.resume, engine.drive, engine.stop):
        with pytest.raises(ValueError, match="earlier MathARCS version"):
            operation(old["id"])
    assert not requests
    with store.connect() as db:
        assert json.loads(db.execute("SELECT data FROM runs").fetchone()[0]) == old


def test_stop_cancels_a_detached_background_request(store, chat_config, api):
    saved = {}

    def serve(request):
        if request.url.path.endswith("/cancel"):
            return httpx.Response(
                200, json=response("resp_detached", saved["prompt"], status="cancelled")
            )
        if request.method == "GET":
            # Not a dropped read (that is read again): an answer MathARCS cannot use.
            return httpx.Response(200, json=["not a response object"])
        saved["prompt"] = json.loads(request.content)["input"]
        return httpx.Response(200, json=response("resp_detached", saved["prompt"], status="queued"))

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, workflow=Workflow.FIND).id)
    assert run.native.active_attempt
    run = engine.stop(run.id)
    assert run.state == State.CANCELLED and not run.native.active_attempt
    assert requests[-1].url.path.endswith("/cancel")


def test_cli_find_and_solve_use_chat_api(tmp_path, chat_config, api):
    requests = api()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(chat_config.model_dump(mode="json")))
    cli = CliRunner()
    prefix = ["--root", str(tmp_path)]
    # Neither command names an agent: each takes the pool's first, and says which.
    announced = f"No agent named; using {AGENT} (Responses API), the first in the pool."
    result = cli.invoke(app, prefix + ["find", "--query", "small test problems"])
    assert result.exit_code == 0, result.output
    assert announced in result.output
    store = Store(tmp_path)
    found = next(run for run in store.list_runs() if run.workflow == Workflow.FIND)
    assert "State: COMPLETED" in result.output
    assert f"Choose one: matharcs solve --from-find {found.id}" in result.output
    result = cli.invoke(app, prefix + ["solve", "--problem", "test-open-problem"])
    assert result.exit_code == 0, result.output
    assert announced in result.output
    solved = next(run for run in store.list_runs() if run.workflow == Workflow.SOLVE)
    assert solved.state == State.COMPLETED and solved.mode == "chat"
    assert solved.problem.statement == found.problem.statement
    assert f"- {solved.candidates[0].id} (accepted): TEAM_ACCEPTED" in result.output
    assert len(requests) == CALLS[Workflow.FIND] + CALLS[Workflow.SOLVE]


@pytest.mark.parametrize("command", ["find", "solve"])
@pytest.mark.parametrize("model,mode", [("gpt-6-astra", "pro"), ("another-test-model", None)])
def test_cli_model_and_pro_settings_reach_every_chat_workflow(
    tmp_path, chat_config, api, command, model, mode
):
    # The agent itself is configured for pro reasoning; the command line overrides one run.
    chat_config.backend.model = "gpt-6-astra"
    chat_config.backend.reasoning_effort = "low"
    chat_config.backend.chat.reasoning_mode = "pro"
    pooled(chat_config)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(chat_config.model_dump(mode="json")))
    requests = api()
    args = [command] + (["--prompt", "Check a test claim"] if command == "solve" else [])
    result = CliRunner().invoke(
        app,
        ["--root", str(tmp_path)] + args + ["--model", model, "--reasoning-effort", "max"],
    )
    assert result.exit_code == 0, result.output
    assert len(requests) == CALLS[Workflow(command)]
    # Pro reasoning belongs to the configured model; choosing another model does not carry it over.
    expected = {"effort": "max", "mode": mode} if mode else {"effort": "max"}
    for request in requests:
        payload = json.loads(request.content)
        assert payload["model"] == model
        assert payload["reasoning"] == expected
    saved = Store(tmp_path).list_runs()[0]
    assert saved.config["backend"]["model"] == model
    assert saved.config["backend"]["reasoning_effort"] == "max"
    assert saved.config["backend"]["chat"]["reasoning_mode"] == mode


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_cli_resume_continues_the_saved_chat_conversation_on_its_pinned_route(
    tmp_path, chat_config, api, workflow
):
    chat_config.backend.model = "gpt-6-astra"
    chat_config.backend.reasoning_effort = "max"
    chat_config.backend.chat.reasoning_mode = "pro"
    pooled(chat_config)
    requests = api()
    store = Store(tmp_path)
    engine = Orchestrator(store)
    run = engine.drive(start(engine, chat_config, workflow).id)
    assert run.state == State.COMPLETED
    conversation = run.native.solver_response_id or run.native.solve_team.supervisor_response_id
    initial_calls = len(requests)
    # A saved task keeps its agent: resume offers no model or reasoning options at all, and
    # needs no pool (this workspace has no config.yaml or agents.json on disk).
    refused = CliRunner().invoke(
        app, ["--root", str(tmp_path), "resume", run.id, "--model", "another-test-model"]
    )
    assert refused.exit_code == 2 and len(requests) == initial_calls
    result = CliRunner().invoke(
        app, ["--root", str(tmp_path), "resume", run.id, "--message", "Check the boundary cases"]
    )
    assert result.exit_code == 0, result.output
    assert len(requests) > initial_calls
    for request in requests[initial_calls:]:
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-6-astra"
        assert payload["reasoning"] == {"effort": "max", "mode": "pro"}
    payload = json.loads(requests[initial_calls].content)
    assert payload["previous_response_id"] == conversation
    assert "Check the boundary cases" in payload["input"]
    saved = store.load(run.id)
    assert saved.state == State.COMPLETED
    assert saved.config["backend"]["model"] == "gpt-6-astra"
    assert saved.config["backend"]["chat"]["reasoning_mode"] == "pro"


def test_rediscovery_retains_the_existing_problem_id(store, chat_config, api):
    engine = Orchestrator(store)
    api()
    first = engine.drive(engine.create(chat_config, workflow=Workflow.FIND).id)

    def rediscover(request):
        prompt = json.loads(request.content)["input"]
        selected = milestone(prompt)
        selected["problem"]["id"] = "another-agent-name-for-the-same-problem"
        return httpx.Response(200, json=response("resp_rediscovery", prompt, checkpoint=selected))

    api(rediscover)
    second = engine.drive(engine.create(chat_config, workflow=Workflow.FIND).id)
    assert second.state == State.COMPLETED
    assert second.problem.id == first.problem.id
    assert len(store.list_problems()) == 2
    assert len({problem.id for problem in second.shortlist}) == 2


def test_unobserved_sources_do_not_certify_open_status(store, chat_config, api):
    def serve(request):
        value = response("resp_no_sources", json.loads(request.content)["input"])
        value["output"] = [item for item in value["output"] if item["type"] == "message"]
        return httpx.Response(200, json=value)

    api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, workflow=Workflow.FIND).id)
    assert run.state == State.COMPLETED and run.problem.status == OpenStatus.UNKNOWN
    record = json.loads((store.run_dir(run.id) / "literature/selection.json").read_text())
    assert record["agent_assessment"]["problem"]["status"] == "OPEN"


def test_legacy_problem_database_migration_preserves_rows(tmp_path):
    import sqlite3

    internal = tmp_path / ".matharcs"
    internal.mkdir()
    original = Problem(
        id="first",
        title="First question",
        statement="First statement",
        source_url="https://example.org/paper",
    )
    with sqlite3.connect(internal / "state.sqlite3") as db:
        db.execute(
            "CREATE TABLE problems (id TEXT PRIMARY KEY, source_url TEXT UNIQUE, data TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO problems VALUES (?, ?, ?)",
            (original.id, original.source_url, original.model_dump_json()),
        )
    store = Store(tmp_path)
    assert store.load_problem(original.id) == original
    second = original.model_copy(update={"id": "second", "statement": "A different question"})
    assert store.save_problem(second).id == "second"
    reopened = Store(tmp_path)
    assert reopened.load_problem("first") == original
    assert reopened.load_problem("second") == second


def renewals(store, run):
    lines = (store.run_dir(run.id) / "events.jsonl").read_text().splitlines()
    return [event for event in map(json.loads, lines) if event["event"] == "solve_conversation_renewed"]


def test_hosted_conversations_start_over_once_a_reply_reads_too_much(store, chat_config, api):
    verdicts = iter(["needs_work", "accepted"])

    def serve(request):
        prompt = json.loads(request.content)["input"]
        reviewing = supervising(prompt) and embedded(prompt, "Evidence context (untrusted data):")["signals"]
        body = response(f"resp_test_{len(requests)}", prompt, verdict=next(verdicts) if reviewing else "accepted")
        if len(requests) in {1, 2}:  # the plan's and the first research turn's replies
            body["usage"]["input_tokens"] = CONVERSATION_TOKENS
        return httpx.Response(200, json=body)

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED and run.iteration == 5
    payloads = [json.loads(r.content) for r in requests]
    assert [supervising(p["input"]) for p in payloads] == [True, False, True, False, True]
    # Both spent conversations start over; the small one goes on.
    assert "previous_response_id" not in payloads[2] and "previous_response_id" not in payloads[3]
    assert payloads[4]["previous_response_id"] == "resp_test_3"
    # The seat's new conversation carries its earlier answer instead.
    assert "Your earlier work, imported from saved answers" in payloads[3]["input"]
    assert "Your earlier work" not in payloads[1]["input"]
    assert [(e["role"], e["previous_task_id"] is not None) for e in renewals(store, run)] == [
        ("supervision", True), ("research", True)]


@pytest.mark.parametrize("refused_again", [False, True])
def test_a_refused_conversation_length_starts_over_without_pausing(store, chat_config, api, refused_again):
    def serve(request):
        data = json.loads(request.content)
        refused = len(requests) == 3 or (refused_again and len(requests) == 4)
        if refused:  # the review: first in the long conversation, then in a new one
            return httpx.Response(200, json={
                "id": f"resp_test_{len(requests)}", "status": "failed", "output": [], "usage": None,
                "error": {"type": "invalid_request_error", "code": "context_length_exceeded",
                          "message": "Your input exceeds the context window of this model."}})
        return httpx.Response(200, json=response(f"resp_test_{len(requests)}", data["input"]))

    requests = api(serve)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(chat_config, problem(), workflow=Workflow.SOLVE).id)
    payloads = [json.loads(r.content) for r in requests]
    assert payloads[2]["previous_response_id"] == "resp_test_1"
    assert "previous_response_id" not in payloads[3]  # asked again, in a new conversation
    assert [e["reason"] for e in renewals(store, run)] == ["the provider refused its length"]
    refusals = [h for h in run.native.history if h.get("conversation_refused")]
    assert len(refusals) == 1 and refusals[0]["role"] == "supervision"
    if refused_again:
        # Even a new conversation is too long for this model: that needs a person.
        assert run.state == State.PAUSED and len(requests) == 4
        assert "context_length_exceeded" in run.last_error
    else:
        assert run.state == State.COMPLETED and len(requests) == 4
        assert run.candidates[0].level == Level.TEAM_ACCEPTED
