"""Scripted CLI integration fixtures, not model-quality or sandbox evaluations."""

import json
import os
import subprocess
import sys
import threading
import time
from uuid import UUID

import pytest
from agents import AGENT, TeamBackend, fake_lean, pooled
from fake_app_server import PREAMBLE

from matharcs.config import BackendConfig, Config
from matharcs.models import Level, Phase, Problem, State, Workflow
from matharcs.providers.base import BackendStatus
from matharcs.providers.codex import NativeWorkBackend
from matharcs.runtime.native import NativeRunner
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import json_text

# A stand-in for the Codex CLI. Other test modules import it and patch it by exact line
# ("args = sys.argv[1:]", "if 'Task: FIND' in prompt:"), so keep those lines and their
# indentation stable. A team supervisor is scripted for every behaviour: it plans one group
# over all seats and reviews each complete claim; `lifecycle` sends the first proof back.
FAKE_NATIVE = r"""
import json, os, re, sys, time, uuid
from pathlib import Path
args = sys.argv[1:]
if os.environ.get('MATHARCS_FAKE_ENV_LOG'):
    with Path(os.environ['MATHARCS_FAKE_ENV_LOG']).open('a') as stream:
        stream.write(json.dumps({'args':args, 'home':os.environ.get('CODEX_HOME'),
            'sqlite':os.environ.get('CODEX_SQLITE_HOME'),
            'api_key_present':'OPENAI_API_KEY' in os.environ}) + '\n')
if args == ['--version']:
    print('codex-cli fake-native-tests')
elif args[-2:] == ['login', 'status']:
    print('Logged in using ChatGPT')
elif '--help' in args:
    print('--json --output-last-message --sandbox resume --listen')
else:
    behavior = os.environ.get('MATHARCS_NATIVE_FAKE', 'progress')
    prompt = sys.stdin.read()
    fields = dict(line.split(': ', 1) for line in prompt.splitlines()
                  if line.startswith(('run_id: ', 'task_id: ')))
    session = args[-2] if 'resume' in args else os.environ.get('MATHARCS_FAKE_THREAD_ID') or str(uuid.uuid4())
    if behavior in ('wrong_session', 'search_wrong_session'):
        session = str(uuid.uuid4())
    sessions = Path(os.environ['CODEX_HOME']) / 'sessions'
    sessions.mkdir(parents=True, exist_ok=True)
    record = sessions / (session + '.jsonl')
    if not record.exists():
        record.write_text(json.dumps({'type':'event_msg','payload':{'type':'token_count',
            'info':{'total_token_usage':{'input_tokens':0,'output_tokens':0,'cached_input_tokens':0}}}}) + '\n')
    if behavior not in ('missing_session', 'search_missing_session', 'search_before_session'):
        print(json.dumps({'type':'thread.started', 'thread_id':session}), flush=True)
    if behavior.startswith('search_') and behavior != 'search_trace':
        print(json.dumps({'type':'item.completed','item':{'type':'web_search','action':{
            'queries':['completed exact conjecture search']},
            'results':[{'url':'https://example.org/completed-paper'}]}}), flush=True)
        print(json.dumps({'type':'item.started','item':{'type':'web_search','action':{
            'query':'unfinished search'}, 'results':[{'url':'https://example.org/unfinished'}]}}), flush=True)
        for status in ('failed', 'cancelled', 'incomplete', 'in_progress', 'queued'):
            print(json.dumps({'type':'item.completed','item':{'type':'web_search','status':status,'action':{
                'query':status + ' search'}, 'results':[{'url':'https://example.org/' + status}]}}), flush=True)
        print(json.dumps({'type':'item.completed','item':{'type':'agent_message',
            'text':'I searched for a fabricated query', 'search_queries':['fabricated query']}}), flush=True)
        if behavior == 'search_before_session':
            print(json.dumps({'type':'thread.started', 'thread_id':session}), flush=True)
        if behavior == 'search_session_changes':
            print(json.dumps({'type':'thread.started', 'thread_id':str(uuid.uuid4())}), flush=True)
        if behavior == 'search_partial_milestone':
            problem = {'id':'unfinished-selection', 'title':'Unfinished selection', 'statement':'Test only'}
            milestone = dict(fields, kind='selection', problem=problem, shortlist=[problem])
            submissions = Path.cwd() / 'submissions'
            submissions.mkdir(exist_ok=True)
            (submissions / (fields['task_id'] + '.json')).write_text(json.dumps(milestone))
            time.sleep(20)
        if behavior == 'search_then_slow':
            time.sleep(20)
        if behavior == 'search_then_rate':
            print(json.dumps({'type':'turn.failed','error':{'message':'429 usage limit'}}), flush=True)
            sys.exit(1)
    if behavior == 'slow':
        time.sleep(20)
    if behavior == 'visible_then_slow':
        for message in ('First complete lemma.', 'Second complete derivation.'):
            print(json.dumps({'type':'item.completed','item':{
                'type':'agent_message','text':message}}), flush=True)
        time.sleep(20)
    if behavior == 'rate':
        print(json.dumps({'type':'turn.failed','error':{'message':'429 usage limit'}}), flush=True)
        sys.exit(1)
    work = Path.cwd()
    answer = Path(args[args.index('--output-last-message')+1])

    def complete():
        event = {'type':'turn.completed'}
        if behavior != 'no_usage':
            previous = json.loads(record.read_text().splitlines()[-1])['payload']['info']['total_token_usage']
            event['usage'] = {key: previous.get(key, 0) + value for key, value in
                              {'input_tokens':19,'output_tokens':7,'cached_input_tokens':3}.items()}
            with record.open('a') as stream:
                stream.write(json.dumps({'type':'event_msg','payload':{'type':'token_count',
                             'info':{'total_token_usage':event['usage']}}}) + '\n')
        print(json.dumps(event), flush=True)

    if prompt.startswith(('Task: SOLVE global supervision', 'Task: FORMALIZE global supervision')):
        context = json.loads((work / 'supervision-context.json').read_text())
        candidates = {c['id']: c for c in json.loads((work / 'candidates.json').read_text())}
        reviews = []
        for signal in context['signals']:
            if signal['status'] != 'claimed_complete':
                continue
            candidate = candidates[signal['candidate_id']]
            accepted = not (behavior == 'lifecycle' and candidate['proof'] == 'candidate-1')
            reviews.append({'candidate_id':candidate['id'], 'candidate_sha256':candidate['sha256'],
                'verdict':'accepted' if accepted else 'needs_work',
                'original_problem_coverage':'full' if accepted else 'partial',
                'rationale':'Scripted comparison with the registered statement, not a model evaluation',
                'checks':[{'claim':candidate['claim'], 'reasoning':'Scripted check',
                           'status':'supported' if accepted else 'gap'}],
                'remaining_obligations':[] if accepted else ['Missing step']})
        seats = re.search(r'Seat cap: (\d+)', prompt)
        decision = dict(fields, rationale='Scripted capacity plan', solution_reviews=reviews,
            groups=[{'id':'research', 'agents':int(seats.group(1)) if seats else 1,
                     'objective':'Work on the registered problem'}],
            board_reviews=[{'key':node['key'], 'content_sha256':node['content_sha256'],
                            'verdict':'needs_work', 'rationale':'The scripted supervisor checks no theorem'}
                           for node in context['board']['nodes']
                           if node['key'] in context['required_board_reviews']],
            summary='Scripted synthesis; nothing here is verified.')
        answer.write_text('Scripted review.\n```solve-supervision\n' + json.dumps(decision) + '\n```\n')
        complete()
        sys.exit(0)
    count_file = work / 'fake-call-count'
    count = int(count_file.read_text()) + 1 if count_file.exists() else 1
    count_file.write_text(str(count))
    checkpoint = dict(fields, kind='progress', summary='Recorded mathematical progress')
    if behavior in ('three_tasks', 'selection_after_search'):
        if 'Task: FIND' in prompt:
            problem = {'id':'fixture-problem', 'title':'Fixture discovery',
                       'statement':'A scripted test question', 'selection_reason':'Test ranking'}
            if behavior == 'selection_after_search':
                problem['literature_search'] = {'queries':['completed exact conjecture search'],
                                               'conclusion':'Retained completed search from the same session.'}
            checkpoint.update(kind='selection', problem=problem, shortlist=[problem])
        elif 'Task: ORGANIZE' in prompt:
            checkpoint.update(kind='organization', report_markdowns={
                'zh':'# 测试稿\n\n脚本生成的中文正文。', 'en':'# Fixture manuscript\n\nScripted English body.'})
        elif 'Task: FORMALIZE' in prompt:
            (work / 'formal').mkdir(exist_ok=True)
            (work / 'formal' / 'Main.lean').write_text('theorem fixture_identity (n : Nat) : n + 0 = n := by\n  rfl\n')
            checkpoint.update(kind='formalization', conclude=True, formalization={
                'statement':'theorem fixture_identity (n : Nat) : n + 0 = n', 'files':['formal/Main.lean'],
                'module_root':'formal', 'declarations':['fixture_identity'], 'scope':'COMPLETE'})
        else:
            checkpoint.update(kind='candidate', conclude=True,
                              candidate={'claim':'Fixture claim', 'proof':'Fixture proof', 'scope':'COMPLETE'})
    elif behavior in ('lifecycle', 'partial'):
        checkpoint.update(kind='candidate', conclude=behavior != 'partial',
                          candidate={'claim':'Sum of odd numbers', 'proof':f'candidate-{count}',
                                     'scope':'PARTIAL' if behavior == 'partial' else 'COMPLETE'})
    elif behavior == 'stop':
        checkpoint['kind'] = 'stop'
    elif behavior == 'malformed':
        checkpoint['task_id'] = 'stale-task'
    path = work / 'submissions' / (fields['task_id'] + '.json')
    path.parent.mkdir(exist_ok=True)
    if behavior not in ('no_milestone', 'answer_milestone'):
        path.write_text(json.dumps(checkpoint))
    answer.write_text('Full ordinary Markdown answer with mathematical derivations.\n')
    if behavior == 'answer_milestone':
        checkpoint.update(kind='candidate', conclude=True,
                          candidate={'claim':'A precise claim', 'proof':'A self-contained proof', 'scope':'COMPLETE'})
        answer.write_text('Full proof\n```matharcs\n' + json.dumps(checkpoint) + '\n```\n')
    print(json.dumps({'type':'item.completed','item':{'type':'command_execution','command':'python research.py','exit_code':0}}))
    if behavior == 'search_trace':
        print(json.dumps({'type':'item.completed','item':{'type':'web_search','action':{
            'query':'exact conjecture solution erratum'}, 'results':[{'url':'https://example.org/paper'}]}}))
    complete()
"""


def problem():
    return Problem(id="odd-sum", title="Sum of the first n odd integers",
                   statement="For every integer n ≥ 0, ∑_{k=1}^n (2k−1) = n².")


@pytest.fixture
def native_config(tmp_path, monkeypatch):
    executable = tmp_path / "native-codex"
    executable.write_text(f"#!{sys.executable}\n" + PREAMBLE + FAKE_NATIVE)
    executable.chmod(0o755)
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "progress")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "fake-codex-home"))
    config = Config()
    config.backend.codex_command = str(executable)
    config.budget.max_wall_time_minutes = 1
    config.budget.max_iterations = 2
    # Tasks run on the pool agent, a copy of this route: re-pool after editing the route.
    return pooled(config)


def commands(store, run):
    # Wall-clock file timestamps can move backwards; saved turn order is authoritative.
    root = store.run_dir(run.id)
    paths = [(root / entry["answer"]).with_name("command.json") for entry in run.native.history]
    if run.native.active_attempt:
        paths.append(root / run.native.active_attempt / "command.json")
    return [json.loads(path.read_text()) for path in dict.fromkeys(paths) if path.is_file()]


def threads(store, run):
    """How each saved turn opened its Codex conversation: a new thread, or a resumed one."""
    root = store.run_dir(run.id)
    paths = [(root / entry["answer"]).with_name("thread.json") for entry in run.native.history]
    if run.native.active_attempt:
        paths.append(root / run.native.active_attempt / "thread.json")
    return [json.loads(path.read_text()) for path in dict.fromkeys(paths) if path.is_file()]


def turns(run, role):
    return [entry for entry in run.native.history if entry["role"] == role]


def prompt_of(store, run, entry):
    return (store.run_dir(run.id) / entry["answer"]).with_name("prompt.md").read_text()


@pytest.mark.parametrize("auth", ["chatgpt", "api_key"])
def test_native_defaults_pin_model_and_preserve_native_tools(tmp_path, auth):
    config = BackendConfig(codex_auth=auth)
    assert config.mode == "codex"
    assert config.native_turn_timeout_seconds is None
    backend = NativeWorkBackend(config, root=tmp_path)
    backend.executable = "codex"
    cmd = backend.native_command(tmp_path, tmp_path / "workspace", None)
    assert 'model="gpt-6-astra"' in cmd and "app-server" in cmd
    assert 'model_reasoning_effort="max"' in cmd
    assert "--ephemeral" not in cmd and "--ignore-user-config" not in cmd
    assert "--output-schema" not in cmd and "mcp_servers={}" not in cmd
    assert "features.shell_tool=true" in cmd and 'web_search="live"' in cmd
    assert 'sandbox_mode="workspace-write"' in cmd
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd
    assert "features.apps=false" not in cmd and "features.plugins=false" not in cmd
    assert not any(c.startswith(("features.multi_agent=", "features.memories=")) for c in cmd)


def test_full_access_sandbox_only_when_configured(tmp_path):
    default = NativeWorkBackend(BackendConfig(), root=tmp_path)
    assert default.capabilities()["sandbox"] == "workspace-write"
    backend = NativeWorkBackend(BackendConfig(codex_sandbox_mode="danger-full-access"), root=tmp_path)
    backend.executable = "codex"
    cmd = backend.native_command(tmp_path, tmp_path / "workspace", None)
    assert 'sandbox_mode="danger-full-access"' in cmd
    assert 'sandbox_mode="workspace-write"' not in cmd
    assert backend.capabilities()["sandbox"] == "danger-full-access"
    with pytest.raises(ValueError):
        BackendConfig(codex_sandbox_mode="read-only")


@pytest.mark.parametrize("enabled", [True, False])
def test_configured_capabilities_and_reviewer_memory_isolation(tmp_path, enabled):
    backend = NativeWorkBackend(BackendConfig(native_multi_agent=enabled, native_memories=enabled), root=tmp_path)
    backend.executable = "codex"
    command = backend.native_command(tmp_path, tmp_path / "workspace", None)
    assert f"features.multi_agent={str(enabled).lower()}" in command
    assert f"features.memories={str(enabled).lower()}" in command
    review = backend.native_command(tmp_path, tmp_path / "review", None, reviewer=True)
    assert "features.memories=false" in review and "features.memories=true" not in review


def test_native_search_trace_is_recorded_without_certifying_the_source(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "search_trace")
    native_config.budget.max_iterations = 1
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    runtime = run.native.history[0]["runtime"]
    assert runtime["search_queries"] == ["exact conjecture solution erratum"]
    assert runtime["source_urls"] == ["https://example.org/paper"]
    assert any(o["tool"] == "native_search" for o in run.observations)
    assert not any(o.get("result", {}).get("record_kind") == "source_snapshot" for o in run.observations)


def test_native_resume_keeps_session_files_tools_and_usage(store, native_config):
    native_config.backend.model = "gpt-6-astra"
    native_config.backend.reasoning_effort = "max"
    pooled(native_config)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and run.iteration == 2
    assert run.phase == Phase.FIND
    UUID(run.native.solver_session_id)
    first, second = commands(store, run)
    for command in (first, second):
        assert 'model="gpt-6-astra"' in command and 'model_reasoning_effort="max"' in command
    opened, continued = threads(store, run)
    assert opened["method"] == "thread/start"
    assert continued == {"method": "thread/resume", "thread_id": run.native.solver_session_id}
    assert (store.run_dir(run.id) / "workspace/fake-call-count").read_text() == "2"
    assert run.usage.input_tokens == 38 and run.usage.output_tokens == 14
    assert run.native.history[-1]["runtime"]["tools_observed"] == ["command_execution"]
    assert len(list((store.run_dir(run.id) / "workspace/research-history").glob("*.md"))) == 1


def test_cumulative_codex_usage_does_not_exhaust_budget_one_turn_early(store, native_config):
    native_config.budget.max_iterations = 5
    native_config.budget.max_input_tokens = 45
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.iteration == 3 and run.usage.input_tokens == 57
    assert run.usage.output_tokens == 21 and run.usage.cached_input_tokens == 9
    assert run.native.history[-1]["runtime"]["reported_usage"]["input_tokens"] == 57
    assert run.native.history[-1]["usage"]["input_tokens"] == 19
    assert run.native.history[-1]["runtime"]["usage_scope"] == "session_cumulative_delta"
    assert "Measured input_tokens budget reached" in run.stop_reason


def test_review_needing_work_returns_to_the_same_worker_session_with_a_separate_supervisor(
    store,
    native_config,
    monkeypatch,
):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "lifecycle")
    native_config.budget.max_iterations = 8
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    # Plan, first proof, review, corrected proof, accepting review.
    assert run.iteration == 5
    assert len(run.candidates) == 2
    campaign = run.native.solve_team.campaign
    assert [review["verdict"] for review in campaign.candidate_reviews] == ["needs_work", "accepted"]
    assert run.candidates[0].level == Level.CLAIMED
    assert run.candidates[-1].level == Level.TEAM_ACCEPTED
    assert campaign.accepted_candidate_id == run.candidates[-1].id
    research, supervision = turns(run, "research"), turns(run, "supervision")
    assert len(research) == 2 and len(supervision) == 3
    assert research[0]["session_id"] == research[1]["session_id"]
    assert len({entry["session_id"] for entry in supervision}) == 1
    assert supervision[0]["session_id"] != research[0]["session_id"]
    worker = run.native.solve_team.workers["primary"]
    assert worker.session_id == research[0]["session_id"] and worker.turns == 2
    assert run.native.solve_team.supervisor_session_id == supervision[0]["session_id"]
    assert threads(store, run)[3] == {"method": "thread/resume", "thread_id": worker.session_id}
    for entry in supervision[1:]:
        prompt = prompt_of(store, run, entry)
        # The supervisor reads the exact candidate from its own files, not a pasted answer.
        assert "Full ordinary Markdown" not in prompt
        assert prompt.startswith("Task: SOLVE global supervision") and "candidates.json" in prompt


def test_interrupted_independent_checks_do_not_repeat_a_model_turn(store, native_config, monkeypatch):
    from matharcs.runtime import native

    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "three_tasks")
    engine = Orchestrator(store)
    original = native.collect_sources

    def interrupt_checks(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(native, "collect_sources", interrupt_checks)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED
    assert run.iteration == 1 and not run.native.history
    assert run.native.pending_result is not None and not run.shortlist
    monkeypatch.setattr(native, "collect_sources", original)
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED
    assert resumed.iteration == 1 and len(resumed.native.history) == 1
    assert resumed.native.pending_result is None
    assert len(commands(store, resumed)) == 1
    assert [item.id for item in resumed.shortlist] == ["fixture-problem"]


def test_reviewed_partial_candidate_does_not_end_research(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "partial")
    native_config.budget.max_iterations = 6
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    research = turns(run, "research")
    # The first partial result was reviewed and the same conversation went on working.
    assert len(research) == 2 and research[0]["session_id"] == research[1]["session_id"]
    assert [candidate.scope for candidate in run.candidates] == ["PARTIAL", "PARTIAL"]
    assert all(candidate.level == Level.CLAIMED for candidate in run.candidates)
    campaign = run.native.solve_team.campaign
    assert campaign.accepted_candidate_id is None and not campaign.candidate_reviews
    assert [signal["status"] for signal in campaign.signals] == ["partial", "partial"]
    assert run.stop_reason == "Solve concluded with partial results; the problem is not accepted as solved"
    assert run.iteration == 6


@pytest.mark.parametrize("behavior", ["malformed", "no_milestone"])
def test_incomplete_milestone_keeps_full_answer_and_continues(
    store, native_config, monkeypatch, behavior
):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", behavior)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and run.iteration == 2
    assert run.native.solver_session_id
    for entry in run.native.history:
        assert "mathematical derivations" in (store.run_dir(run.id) / entry["answer"]).read_text()
    if behavior == "malformed":
        assert "Stale" in run.native.checkpoint_error
    else:
        assert "Missing milestone" in run.native.checkpoint_error
        assert "do not repeat completed research" in prompt_of(store, run, run.native.history[1])


def test_team_worker_is_told_to_correct_its_own_incomplete_milestone(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "malformed")
    native_config.budget.max_iterations = 5
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, problem(), workflow=Workflow.SOLVE).id)
    assert run.state == State.COMPLETED, run.last_error
    research = turns(run, "research")
    assert len(research) == 2 and research[0]["session_id"] == research[1]["session_id"]
    for entry in research:
        assert "Stale" in entry["checkpoint_error"] and "milestone" not in entry
        assert "mathematical derivations" in (store.run_dir(run.id) / entry["answer"]).read_text()
    correction = prompt_of(store, run, research[1])
    assert "its milestone needs correction: Stale milestone" in correction
    # The supervisor sees an honest unsolved signal, and nothing was registered as a result.
    signals = run.native.solve_team.campaign.signals
    assert [signal["status"] for signal in signals] == ["unsolved", "unsolved"]
    assert all("Stale" in signal["summary"] for signal in signals)
    assert not run.candidates and run.stop_reason == "Solve concluded without a candidate proof"


def test_codex_explicit_answer_milestone_avoids_repeating_research(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "answer_milestone")
    native_config.budget.max_iterations = 3
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, problem(), workflow=Workflow.SOLVE).id)
    # One research turn; the plan and the review of its complete claim are the other two calls.
    assert run.state == State.COMPLETED and run.iteration == 3
    research = turns(run, "research")
    assert len(research) == 1 and research[0]["checkpoint_error"] is None
    assert research[0]["milestone"]["kind"] == "candidate"
    assert run.candidates[0].proof == "A self-contained proof"
    assert run.native.solve_team.campaign.accepted_candidate_id == run.candidates[0].id
    assert run.native.checkpoint_error is None and run.last_error is None


def test_interrupted_turn_preserves_all_visible_work_without_accepting_a_result(
    store, native_config, monkeypatch,
):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "visible_then_slow")
    native_config.backend.native_turn_timeout_seconds = 1
    pooled(native_config)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and not run.shortlist and not run.candidates
    entry = run.native.history[-1]
    assert entry["status"] == "INTERRUPTED" and "milestone" not in entry
    saved = (store.run_dir(run.id) / entry["answer"]).read_text()
    assert "First complete lemma." in saved and "Second complete derivation." in saved
    # A resumed turn keeps the conversation and finds the full saved visible work in its workspace.
    resumed = engine.resume(run.id, message="Continue the two saved derivations")
    assert resumed.native.solver_session_id == run.native.solver_session_id
    prompt = (store.run_dir(resumed.id) / resumed.prompt_path).read_text()
    assert "Additional user direction:\nContinue the two saved derivations" in prompt
    assert "research-history/" in prompt
    history = (store.run_dir(run.id) / "workspace/research-history" / f"{entry['task_id']}.md").read_text()
    assert "First complete lemma." in history and "Second complete derivation." in history
    assert threads(store, resumed)[-1]["method"] == "thread/resume"


def test_completed_native_research_can_be_extended_in_same_session(
    store, native_config, monkeypatch
):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "three_tasks")
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.COMPLETED
    session = run.native.solver_session_id
    resumed = engine.resume(run.id, message="Investigate a generalization")
    assert resumed.state == State.COMPLETED and resumed.iteration == 2
    assert resumed.native.solver_session_id == session
    assert threads(store, resumed)[-1] == {"method": "thread/resume", "thread_id": session}
    assert "Investigate a generalization" in prompt_of(store, resumed, resumed.native.history[-1])


def test_native_rate_limit_is_not_retried_or_switched(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "rate")
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.RATE_LIMITED and run.iteration == 1
    assert run.native.solver_session_id and run.usage.unknown_calls == 1
    assert run.mode == "codex" and len(commands(store, run)) == 1


def test_native_unknown_usage_stops_token_limited_run(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "no_usage")
    native_config.budget.max_input_tokens = 100
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and run.iteration == 1
    assert "unknown" in run.stop_reason


def test_stop_records_native_session_before_completion(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "slow")
    engine = Orchestrator(store)
    run = engine.create(native_config, workflow=Workflow.FIND)
    thread = threading.Thread(target=engine.drive, args=(run.id,))
    thread.start()
    deadline = time.monotonic() + 4
    while not store.load(run.id).native.solver_session_id:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    engine.stop(run.id)
    thread.join(timeout=4)
    assert not thread.is_alive()
    stopped = store.load(run.id)
    assert stopped.state == State.CANCELLED and stopped.native.solver_session_id
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "three_tasks")
    resumed = engine.resume(run.id)
    assert resumed.state == State.COMPLETED
    assert resumed.native.solver_session_id == stopped.native.solver_session_id


def test_receipt_recovery_does_not_repeat_native_model_call(store, native_config, monkeypatch):
    native_config.budget.max_iterations = 1
    original = NativeRunner.queue
    interrupted = []

    def crash_once(self, run, receipt):
        if not interrupted:
            interrupted.append(True)
            raise KeyboardInterrupt
        return original(self, run, receipt)

    monkeypatch.setattr(NativeRunner, "queue", crash_once)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.state == State.PAUSED and run.native.active_attempt
    run = engine.resume(run.id)
    assert run.iteration == 1 and len(run.native.history) == 1
    assert len(commands(store, run)) == 1
    assert run.usage.input_tokens == 19


@pytest.mark.parametrize("behavior", ["missing_session", "wrong_session"])
def test_no_silent_replacement_of_native_sessions(tmp_path, native_config, monkeypatch, behavior):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", behavior)
    backend = NativeWorkBackend(native_config.backend, root=tmp_path)
    session = "11111111-1111-4111-8111-111111111111" if behavior == "wrong_session" else None
    if session:
        folder = backend.identity.home / "sessions"
        folder.mkdir(parents=True)
        (folder / f"rollout-{session}.jsonl").write_text("{}\n")
    result = backend.invoke_native(
        "run_id: run-123456789012\ntask_id: task-example\n",
        tmp_path / "attempt",
        tmp_path / "work",
        3,
        session_id=session,
    )
    assert result.status in (BackendStatus.FAILED, BackendStatus.INTERRUPTED)
    assert "session" in result.error.lower()


@pytest.mark.parametrize("workflow", [Workflow.SOLVE, Workflow.FIND])
def test_workspace_symlink_cannot_redirect_harness_writes(store, workflow):
    backend = TeamBackend()
    engine = Orchestrator(store, backend)
    run = engine.create(pooled(Config()), problem() if workflow == Workflow.SOLVE else None, workflow=workflow)
    workspace = store.run_dir(run.id) / "workspace"
    workspace.mkdir()
    outside = store.root / "untouched.json"
    outside.write_text("keep")
    # The first file the harness projects for a Solve worker, and for a Find assistant.
    name = "problem.json" if workflow == Workflow.SOLVE else "milestone.schema.json"
    (workspace / name).symlink_to(outside)
    run = engine.drive(run.id)
    assert run.state == State.FAILED
    assert outside.read_text() == "keep"
    # No agent ever worked in the redirected workspace.
    assert [call["author"] for call in backend.calls] == (["supervisor"] if workflow == Workflow.SOLVE else [])


def test_runtime_metadata_reports_actual_settings_only_from_matching_session(tmp_path, monkeypatch):
    backend = NativeWorkBackend(BackendConfig(), root=tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "unrelated-home"))
    folder = backend.identity.home / "sessions"
    folder.mkdir(parents=True)
    session = "11111111-1111-4111-8111-111111111111"
    (folder / f"rollout-{session}.jsonl").write_text(
        json.dumps(
            {
                "type": "turn_context",
                "payload": {
                    "model": "actually-selected-model",
                    "effort": "high",
                    "sandbox_policy": {"type": "workspace-write"},
                    "private": "Do not copy unrelated payload fields",
                },
            }
        )
        + "\n"
    )
    runtime = backend.session_runtime(session)
    assert runtime["model"] == "actually-selected-model"
    assert runtime["reasoning_effort"] == "high"
    assert "private" not in runtime
    assert backend.session_runtime("22222222-2222-4222-8222-222222222222") == {}


def test_native_turn_limit_preserves_a_resumable_session(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "slow")
    native_config.backend.native_turn_timeout_seconds = 0.4
    pooled(native_config)
    engine = Orchestrator(store)
    started = time.monotonic()
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert time.monotonic() - started < 3
    assert run.state == State.PAUSED and run.native.solver_session_id
    assert run.usage.unknown_calls == 1


def test_recovery_stops_only_its_identified_orphan_process(tmp_path):
    directory = tmp_path / "attempt"
    directory.mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(20)", str(directory / "answer.md")],
        start_new_session=True,
    )
    try:
        started = NativeWorkBackend.process_start(child.pid)
        assert started
        # A stale identity must never kill a newly reused PID.
        (directory / "process.json").write_text(json_text({"pid": child.pid, "start": "wrong"}))
        NativeWorkBackend.stop_orphan(directory)
        assert child.poll() is None
        (directory / "process.json").write_text(json_text({"pid": child.pid, "start": started}))
        NativeWorkBackend.stop_orphan(directory)
        child.wait(timeout=3)
        assert child.returncode != 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_new_direction_survives_recovery_of_older_completion(store, native_config, monkeypatch):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "three_tasks")
    original = NativeRunner.queue
    interrupted = []

    def crash_once(self, run, receipt):
        if not interrupted:
            interrupted.append(True)
            raise KeyboardInterrupt
        return original(self, run, receipt)

    monkeypatch.setattr(NativeRunner, "queue", crash_once)
    engine = Orchestrator(store)
    run = engine.drive(engine.create(native_config, workflow=Workflow.FIND).id)
    assert run.native.active_attempt
    run = engine.resume(run.id, message="NEW_DIRECTION_AFTER_CRASH")
    assert run.state == State.COMPLETED and run.iteration == 2
    assert len(commands(store, run)) == 2  # Old receipt replayed; only the new direction invoked.
    assert "NEW_DIRECTION_AFTER_CRASH" in prompt_of(store, run, run.native.history[-1])
    assert "NEW_DIRECTION_AFTER_CRASH" not in prompt_of(store, run, run.native.history[0])


@pytest.mark.parametrize("workflow", list(Workflow))
def test_every_workflow_runs_codex_in_the_isolated_account(store, native_config, monkeypatch, workflow):
    monkeypatch.setenv("MATHARCS_NATIVE_FAKE", "three_tasks")
    local_home = store.root / "local-codex"
    local_home.mkdir()
    credential = local_home / "auth.json"
    credential.write_text('{"fixture":"separate account"}')
    before = credential.read_bytes()
    log = store.root / "child-environments.jsonl"
    monkeypatch.setenv("CODEX_HOME", str(local_home))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-forward")
    monkeypatch.setenv("MATHARCS_FAKE_ENV_LOG", str(log))
    native_config.budget.max_iterations = 3
    engine = Orchestrator(store)
    if workflow == Workflow.FIND:
        created = engine.create(native_config, workflow=workflow)
    elif workflow == Workflow.SOLVE:
        created = engine.create(native_config, problem(), workflow=workflow)
    elif workflow == Workflow.FORMALIZE:
        fake_lean(monkeypatch)  # The controller's check is scripted; the formalizer is the CLI.
        created = engine.formalize(native_config, problem=problem(), proof="By induction on n.")
    else:
        from matharcs.organize import pdf

        def no_renderer(*args, **kwargs):
            raise pdf.PDFRenderError("PDF rendering is outside this fixture.")

        monkeypatch.setattr(pdf, "render_pdf", no_renderer)
        scripted = Orchestrator(store, TeamBackend())  # A saved result to write up; no CLI call.
        source = scripted.drive(scripted.create(native_config, problem(), workflow=Workflow.SOLVE).id)
        created = engine.organize(native_config, source.id)
    run = engine.drive(created.id)
    # A team spends a plan and a review around its one research turn.
    calls = 3 if workflow.team else 1
    assert run.state == State.COMPLETED, run.last_error
    assert run.iteration == calls and len(commands(store, run)) == calls
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    isolated_home = store.root / ".matharcs" / "codex-accounts" / AGENT
    # Version, login status and help probes precede each execution.
    assert len(entries) == 4 * calls
    assert all(entry["home"] == str(isolated_home) for entry in entries)
    # The pool agent has its own login; the workspace's original one is never created or used.
    assert not os.path.lexists(store.root / ".matharcs" / "codex-home")
    assert all(not entry["api_key_present"] for entry in entries)
    assert list((isolated_home / "sessions").glob("*.jsonl"))
    assert not (local_home / "sessions").exists()
    assert credential.read_bytes() == before
    assert os.environ["CODEX_HOME"] == str(local_home)
    assert all('cli_auth_credentials_store="file"' in command for command in commands(store, run))
    campaign = run.native.solve_team.campaign
    if workflow == Workflow.FIND:
        assert run.shortlist[0].id == "fixture-problem"
        assert store.load_problem("fixture-problem") == run.problem
        assert not run.candidates
    elif workflow == Workflow.SOLVE:
        assert run.candidates[0].level == Level.TEAM_ACCEPTED and run.candidates[0].formal is None
        assert campaign.accepted_candidate_id == run.candidates[0].id
        assert run.native.solver_session_id is None  # Each worker keeps its own conversation.
        assert UUID(run.native.solve_team.workers["primary"].session_id)
    elif workflow == Workflow.FORMALIZE:
        assert run.candidates[0].level == Level.KERNEL_CHECKED
        assert [item.path for item in run.candidates[0].formal.files] == ["formal/Main.lean"]
        assert campaign.accepted_candidate_id == run.candidates[0].id
    else:
        assert set(run.organization_report.translations) == {"en"} and run.organization_report.markdown
        # An editorial session never inherits another conversation's memories.
        assert "features.memories=false" in commands(store, run)[0]
    if workflow != Workflow.ORGANIZE:
        assert not any(c.startswith("features.memories=") for command in commands(store, run) for c in command)


def test_old_shared_session_is_not_resumed_or_copied(tmp_path, native_config, monkeypatch):
    session = "11111111-1111-4111-8111-111111111111"
    local_home = tmp_path / "local-codex"
    sessions = local_home / "sessions"
    sessions.mkdir(parents=True)
    record = sessions / f"rollout-{session}.jsonl"
    record.write_text('{"fixture":"shared session stays separate"}\n')
    before = record.read_bytes()
    monkeypatch.setenv("CODEX_HOME", str(local_home))
    backend = NativeWorkBackend(native_config.backend, root=tmp_path)
    result = backend.invoke_native(
        "Saved research", tmp_path / "attempt", tmp_path / "research", 3, session_id=session,
    )
    assert result.status == BackendStatus.UNSUPPORTED
    assert not result.invoked
    assert "isolated account" in result.error
    assert not (backend.identity.home / "sessions").exists()
    assert not (tmp_path / "attempt").exists()
    assert record.read_bytes() == before


def test_default_sandbox_mode_stays_out_of_the_serialized_route():
    from matharcs.solve.routes import route_fingerprint

    default = BackendConfig()
    assert "codex_sandbox_mode" not in default.model_dump(mode="json")
    full = BackendConfig(codex_sandbox_mode="danger-full-access")
    assert full.model_dump(mode="json")["codex_sandbox_mode"] == "danger-full-access"
    assert route_fingerprint(default) != route_fingerprint(full)
