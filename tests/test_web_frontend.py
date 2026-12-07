"""The browser workspace: packaged assets, a strict CSP, text-only rendering, and a real-DOM smoke test."""

import json
import re
import shutil
import subprocess
import threading
import time
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from agents import AGENT, PASSING, STATEMENT, AssistantBackend, TeamBackend, fake_lean

from matharcs.config import load_config
from matharcs.models import Problem, State, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import Store
from matharcs.web.server import ASSETS, LocalServer
from matharcs.web.service import WebService
from matharcs.web.settings import INSTANCE_PROTOCOL

STATIC = Path(__file__).parents[1] / "src/matharcs/web/static"
SCRIPTS = sorted(STATIC.glob("*.js"))


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts, self.styles, self.inline = [], [], []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script":
            self.scripts.append(attrs.get("src"))
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.styles.append(attrs["href"])
        self.inline += [name for name in attrs if name == "style" or name.startswith("on")]
        if tag == "style":
            self.inline.append("<style>")


def page():
    parsed = Page()
    parsed.feed((STATIC / "index.html").read_text())
    return parsed


def test_every_referenced_asset_is_packaged_and_served():
    parsed = page()
    assert parsed.scripts[-1] == "/app.js" and parsed.scripts[0] == "/core.js"
    assert len(parsed.scripts) == len(set(parsed.scripts)) and all(parsed.scripts)
    for source in [*parsed.scripts, *parsed.styles]:
        name, content_type = ASSETS[source]
        assert (STATIC / name).is_file()
        assert content_type.startswith("text/javascript" if source.endswith(".js") else "text/css")
    # Nothing is left behind unpackaged, and nothing packaged is missing.
    assert {name for name, _ in ASSETS.values()} == {path.name for path in STATIC.iterdir() if path.is_file()}


def test_page_satisfies_the_content_security_policy_without_inline_code():
    parsed = page()
    assert parsed.inline == []  # no inline handlers, style attributes or <style> blocks
    assert None not in parsed.scripts  # no inline <script> bodies


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_scripts_render_untrusted_text_as_text_only(script):
    # Problem statements, proofs and agent output are untrusted: they must never be parsed as HTML.
    source = script.read_text()
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in source, f"{script.name} uses {forbidden}"
    assert source.lstrip().startswith('"use strict";')


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_scripts_parse(script):
    result = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_the_page_speaks_the_browser_api_of_the_server_that_serves_it():
    # A server left running by another version still serves these files; the page compares.
    declared = re.search(r"const PROTOCOL = (\d+);", (STATIC / "core.js").read_text())
    assert declared and int(declared[1]) == INSTANCE_PROTOCOL


def test_both_interface_languages_are_written_side_by_side():
    # Sentences are L("中文", "English") pairs next to their use; a one-language call is a mistake.
    for script in SCRIPTS:
        source = script.read_text()
        for match in re.finditer(r"\bL\((`(?:[^`\\]|\\.)*`|\"(?:[^\"\\]|\\.)*\")\s*\)", source):
            raise AssertionError(f"{script.name}: L() needs both languages: {match.group(0)[:80]}")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A workspace holding one scripted run of every workflow, served on a free port.

    Its pool: a Codex agent first (the one a task naming none takes), then a Responses agent."""
    fake_lean(monkeypatch)
    (tmp_path / "config.yaml").write_text("find:\n  fetch_sources: false\n")
    (tmp_path / ".matharcs").mkdir()
    (tmp_path / ".matharcs" / "agents.json").write_text(json.dumps({"agents": [
        {"id": AGENT, "backend": {"mode": "codex"}},
        {"id": "api", "label": "<img src=x onerror=alert(1)>", "backend": {"mode": "chat"}}]}))
    store, config = Store(tmp_path), load_config(tmp_path)
    item = {"id": "p1", "title": "Shortlisted <b>problem</b>", "statement": "Prove X.", "status": "UNKNOWN"}
    finder = Orchestrator(store, AssistantBackend(
        {"kind": "selection", "summary": "one", "problem": item, "shortlist": [item]}))
    found = finder.drive(finder.create(config, workflow=Workflow.FIND, discovery_request="number theory").id)
    team = Orchestrator(store, TeamBackend())
    solved = team.drive(team.create(config, Problem(id="identity", title="Identity", statement=STATEMENT),
                                    workflow=Workflow.SOLVE, agents=[AGENT, AGENT]).id)
    formal = team.drive(team.formalize(config, from_run=solved.id).id)
    writer = Orchestrator(store, AssistantBackend({"kind": "organization", "summary": "done",
                                                  "report_markdowns": {"zh": "# 标题\n\n正文。", "en": "# Title\n\nBody."}}))
    paper = writer.drive(writer.organize(config, formal.id).id)
    server = LocalServer(WebService(tmp_path), port=0)
    # The page asks for each Codex login and for the model list; never start a real Codex CLI.
    monkeypatch.setattr(server.agents, "operate", lambda backend, action="status", **kwargs: {
        "available": True, "authenticated": False, "account": None, "login": None, "error": None})
    # A connection test is a real request: here the provider's answer is scripted.
    monkeypatch.setattr(server.agents, "probe", lambda backend, root, config: {
        "ok": backend.mode == "codex", "seconds": 0.3, "model": backend.model,
        "error": None if backend.mode == "codex" else "The provider refused <b>this</b> account (restricted, HTTP 400)"})
    monkeypatch.setattr("matharcs.web.server.codex_models", lambda *args: {"data": [{
        "id": "scripted", "model": "scripted-model", "displayName": "Scripted model",
        "supportedReasoningEfforts": [{"reasoningEffort": "high"}], "defaultReasoningEffort": "high"}]})
    server.catalog.register("responses", lambda config, provider: [])  # never list a provider's models
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "found": found, "solved": solved,
           "formal": formal, "paper": paper, "server": server, "root": tmp_path}
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as engine:
        if not Path(engine.chromium.executable_path).is_file():
            pytest.skip("Chromium for Playwright is not installed")
        instance = engine.chromium.launch()
        yield instance
        instance.close()


@pytest.mark.parametrize("language", ["en", "zh"])
def test_every_view_renders_real_runs_without_errors(browser, workspace, language):
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.add_init_script(f"localStorage.setItem('matharcs.lang', '{language}')")
    base = workspace["base"]

    view.goto(base + "/#/new")
    view.wait_for_selector(".pipeline .stage.core")
    assert view.locator(".pipeline .stage").count() == 4 and view.locator(".stage.core").count() == 2
    assert view.locator(".seat").count() == 2  # the two pool agents
    # An agent label is shown as text; markup in it is inert.
    assert view.locator(".seat .name", has_text="<img src=x onerror=alert(1)>").count() == 1
    assert view.locator("img[src='x']").count() == 0
    assert view.locator("#start").is_disabled()  # nothing typed yet
    view.fill("textarea.math", "Prove that 1 + 1 = 2.")
    # No agent is preselected: the task waits until a seat is chosen.
    assert view.locator("#start").is_disabled() and view.locator(".seat.on").count() == 0
    plus = view.locator(".seat").first.locator(".stepper button").last
    plus.click()
    plus.click()
    assert view.locator(".seat").first.locator("output").inner_text() == "2"
    plus.click()  # at most three copies of one agent from the browser
    assert view.locator(".seat").first.locator("output").inner_text() == "3" and plus.is_disabled()
    view.locator(".seat").first.locator(".stepper button").first.click()
    # Copies of one agent are listed as the server will number them.
    assert [view.locator(".seat-names .chip").nth(index).inner_text() for index in range(2)] == [AGENT, f"{AGENT} #2"]
    assert view.locator("#start").is_enabled()
    assert view.locator("textarea.math").input_value() == "Prove that 1 + 1 = 2."  # the draft survived the re-render

    view.goto(f"{base}/#/runs/{workspace['solved'].id}")
    view.wait_for_selector(".ladder")
    assert view.locator(".rung").count() == 3 and view.locator(".rung.reached").count() == 2
    assert view.locator(".table tbody tr").count() >= 2  # the two pinned seats

    view.goto(f"{base}/#/runs/{workspace['formal'].id}")
    view.wait_for_selector(".ladder")
    # Submitted, kernel-checked, statement reviewed; the human rung is never filled by the platform.
    assert view.locator(".rung").count() == 4 and view.locator(".rung.reached").count() == 3
    view.locator(".tabs button").nth(2).click()
    view.wait_for_selector(".item.accepted")
    assert PASSING["declarations"][0]["type"] in view.locator(".item.accepted").inner_text()
    assert view.locator(".item.accepted a[download]").count() == 1

    view.goto(f"{base}/#/runs/{workspace['found'].id}")
    view.wait_for_selector(".tabs")
    view.locator(".tabs button").nth(1).click()
    view.wait_for_selector(".item h4")
    assert view.locator(".item h4").inner_text() == "Shortlisted <b>problem</b>"
    assert view.locator(".item h4 b").count() == 0

    view.goto(f"{base}/#/runs/{workspace['paper'].id}")
    view.wait_for_selector(".tabs")
    view.locator(".tabs button").nth(1).click()
    view.wait_for_selector("a[href*='format=markdown']")
    assert view.locator("a[href*='format=markdown']").count() == 2

    view.goto(base + "/#/pool")
    view.wait_for_selector(".agent-card")
    assert view.locator(".agent-card").count() == 2
    view.goto(base + "/#/problems")
    view.wait_for_selector(".item")
    view.goto(base + "/")
    view.wait_for_selector(".kpis .result-row")
    assert view.locator(".recent-runs tbody tr").count() == 4 and view.locator(".flow-stage").count() == 4
    assert not problems, problems
    view.close()


def test_agent_form_shares_another_agents_login_or_adopts_the_workspace_original_login(browser, workspace):
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems, refused = [], []
    status = "/api/agents/main/account"  # refused at the end, on purpose
    view.on("console", lambda message: (refused if status in message.location.get("url", "") else problems).append(
        message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    base = workspace["base"]

    def listed():
        return {agent["id"]: agent for agent in httpx.get(base + "/api/agents").json()["agents"]}

    def add(name, login):
        view.locator(".page-head button.btn.primary").click()
        form = view.locator("div.card", has=view.locator("input[data-field='pool-id']"))
        form.locator("input[data-field='pool-id']").fill(name)
        sign_in = form.locator("select").nth(1)
        offered = sign_in.locator("option").all_inner_texts()
        sign_in.select_option(login)
        return form, offered

    view.goto(base + "/#/pool")
    view.wait_for_selector(".agent-card")
    form, offered = add("deep", AGENT)
    # Without a login in .matharcs/codex-home there is no original login to offer.
    assert offered == ["Its own login (sign in on its card)", f"Share the login of {AGENT}"]
    form.locator("button.btn.primary").click()
    view.locator(".agent-card").nth(2).wait_for()  # The page's CSP forbids evaluated strings.
    # Stored by namespace, so it follows that agent's login; no separate sign-in is created.
    assert listed()["deep"]["account"] == AGENT and listed()["deep"]["backend"]["codex_identity"] == AGENT
    # Both cards say so, since signing either one in or out changes the other.
    deep = view.locator(".agent-card", has=view.locator(".name", has_text="deep"))
    first = view.locator(".agent-card", has=view.locator(".name", has_text=re.compile(f"^{AGENT}$")))
    assert deep.locator("dd", has_text=f"Shared with {AGENT}").count() == 1
    assert first.locator("dd", has_text="Shared with deep").count() == 1
    # Editing shows the saved choice instead of silently resetting it.
    deep.get_by_role("button", name="Edit").click()
    assert view.locator("div.card", has=view.locator("input[data-field='pool-id']")).locator(
        "select").nth(1).input_value() == AGENT
    view.get_by_role("button", name="Cancel").click()

    # The login earlier versions gave their built-in agent is offered once it exists, by that
    # description and never as an agent; choosing it stores the namespace `default`.
    (workspace["root"] / ".matharcs" / "codex-home").mkdir()
    (workspace["root"] / ".matharcs" / "codex-home" / "auth.json").write_text("{}")  # checked, never read
    view.reload()
    view.wait_for_selector(".agent-card")
    form, offered = add("main", "default")
    # A login to share is named by the agents that use it, as their cards are.
    assert offered == ["Its own login (sign in on its card)", "The workspace's original login", f"Share the login of {AGENT}, deep"]
    form.get_by_text("it stays in .matharcs/codex-home", exact=False).wait_for()
    form.locator("button.btn.primary").click()
    main = view.locator(".agent-card", has=view.locator(".name", has_text="main"))
    main.wait_for()
    assert listed()["main"]["account"] == "default" and listed()["main"]["backend"]["codex_identity"] == "default"
    # Its card is like any agent's with a login of its own: where that login lives is the form's detail.
    assert main.locator("dt").all_inner_texts() == ["Model", "Effort"]
    assert "original login" not in main.inner_text() and main.locator("dd", has_text=re.compile(r"^default$")).count() == 0
    main.get_by_role("button", name="Edit").click()
    form = view.locator("div.card", has=view.locator("input[data-field='pool-id']"))
    assert form.locator("select").nth(1).input_value() == "default"
    assert "Share the login of default" not in form.locator("select").nth(1).locator("option").all_inner_texts()
    view.get_by_role("button", name="Cancel").click()

    # Where `default` could name two logins the pool refuses to choose; the card says why.
    assert not refused, refused
    (workspace["root"] / ".matharcs" / "codex-accounts" / "default").mkdir(parents=True)
    view.reload()
    main.get_by_text("Sign-in status unavailable").wait_for()
    assert "codex-accounts/default also exists" in main.locator(".notice.warn").inner_text()
    assert main.get_by_role("button", name="Sign in with ChatGPT").is_disabled()
    assert refused and all(text.startswith("Failed to load resource: the server responded with a status of 400")
                           for text in refused), refused
    assert not problems, problems
    view.close()


def test_connection_test_shows_the_providers_answer_only_when_asked(browser, workspace):
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.goto(workspace["base"] + "/#/pool")
    view.wait_for_selector(".agent-card")
    codex, api = view.locator(".agent-card").nth(0), view.locator(".agent-card").nth(1)
    # Opening the page sends nothing: a test is one explicit click per agent.
    assert view.locator("[data-result]").count() == 0 and view.locator("button[data-action='test']").count() == 2
    codex.locator("button[data-action='test']").click()
    codex.locator("[data-result='ok']").wait_for()
    assert api.locator("[data-result]").count() == 0
    api.locator("button[data-action='test']").click()
    api.locator("[data-result='refused']").wait_for()
    # The provider's sentence is shown as text; markup in it is inert.
    refusal = api.locator(".notice.bad")
    assert refusal.inner_text() == "The provider refused <b>this</b> account (restricted, HTTP 400)"
    assert refusal.locator("b").count() == 0 and codex.locator(".notice.bad").count() == 0
    assert not problems, problems
    view.close()


def test_a_timed_out_sign_in_check_reads_as_unknown_and_is_asked_again(browser, workspace, monkeypatch):
    """A busy machine can miss the status deadline; that is not a lost login."""
    timeout = {"available": False, "authenticated": False, "account": None, "login": None,
               "error_code": "ACCOUNT_TIMEOUT", "error": "Codex account request timed out; sign-in status could not be confirmed."}
    signed_in = {"available": True, "authenticated": True, "login": None, "error": None,
                 "account": {"type": "chatgpt", "email": "researcher@example.org", "plan_type": "pro"}}
    answers = [timeout, signed_in]
    monkeypatch.setattr(workspace["server"].agents, "operate",
                        lambda backend, action="status", **kwargs: answers.pop(0) if len(answers) > 1 else answers[0])
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    view.goto(workspace["base"] + "/#/pool")
    card = view.locator(".agent-card").first
    card.get_by_text("Sign-in status not confirmed yet").wait_for()
    assert card.get_by_text("Codex unavailable").count() == 0
    assert card.locator(".dot.warn").count() == 1 and card.locator(".dot.bad").count() == 0
    # Leaving and returning asks again instead of showing the stale timeout.
    view.goto(workspace["base"] + "/#/problems")
    view.wait_for_selector(".item")
    view.goto(workspace["base"] + "/#/pool")
    card.get_by_text("Signed in").wait_for()
    assert card.get_by_text("not confirmed").count() == 0
    view.close()


def test_the_pool_is_grouped_by_kind_and_shows_the_full_account_address(browser, workspace, monkeypatch):
    signed_in = {"available": True, "authenticated": True, "login": None, "error": None,
                 "account": {"type": "chatgpt", "email": "researcher@example.org", "plan_type": "pro"}}
    monkeypatch.setattr(workspace["server"].agents, "operate", lambda backend, action="status", **kwargs: signed_in)
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    view.goto(workspace["base"] + "/#/pool")
    codex, responses = view.locator(".pool-group[data-kind='codex']"), view.locator(".pool-group[data-kind='responses']")
    codex.locator(".email").wait_for()
    # One section per kind present, in a fixed order; each card sits in its own kind's section.
    groups = view.locator(".pool-group")
    assert [groups.nth(index).get_attribute("data-kind") for index in range(groups.count())] == ["codex", "responses"]
    assert codex.locator(".agent-card").count() == 1 and codex.locator(".agent-card .name").inner_text() == AGENT
    assert responses.locator(".agent-card").count() == 1 and responses.locator(".email").count() == 0
    # The signed-in account is shown in full, never masked.
    assert codex.locator(".email").inner_text() == "researcher@example.org"
    assert "***" not in view.locator("#view").inner_text()
    view.close()


def live_turn(store, run):
    """A turn in progress for the primary seat, recorded as a running campaign records it."""
    live = store.run_dir(run.id) / "tasks" / "task-live" / "attempt-live"
    live.mkdir(parents=True)
    (live / "prompt.md").write_text("Prove it.")
    saved = store.load(run.id)
    saved.native.solve_team.active_attempts.append({
        "task_id": "task-live", "worker_id": "primary", "group": "g", "workspace": "workspace",
        "directory": "tasks/task-live/attempt-live", "role": "research", "mode": "codex", "started_at": saved.updated_at})
    store.save(saved, "test_live_turn")
    return live


def test_a_seat_window_follows_a_live_turn_and_shows_its_workspace_as_text(browser, workspace):
    run, store = workspace["solved"], workspace["server"].service.store
    run_dir = store.run_dir(run.id)
    (run_dir / "workspace" / "notes.md").write_text("<img src=x onerror=alert(1)> lemma")
    (run_dir / "workspace" / "key").symlink_to(store.root / "config.yaml")
    log = live_turn(store, run) / "codex.events.jsonl"
    log.write_text(json.dumps({"type": "item.completed", "item": {
        "id": "m1", "type": "agent_message", "text": "First <b>finding</b>"}}) + "\n")

    view = browser.new_page(viewport={"width": 1440, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    base = workspace["base"]
    view.goto(f"{base}/#/runs/{run.id}")
    view.locator(".tabs button").nth(1).click()
    link = view.locator("a.btn.sm", has_text="Open window").first
    assert link.get_attribute("target") == "_blank" and link.get_attribute("href") == f"#/runs/{run.id}/agents/primary"
    # Its name says it opens a new tab, as one label (a hidden part would add a stray space).
    assert view.get_by_role("link", name="Open window (opens in a new tab)", exact=True).count() >= 1

    view.goto(f"{base}/#/runs/{run.id}/agents/primary")
    view.locator(".aw-message", has_text="First <b>finding</b>").wait_for()
    # The window is a page of its own: the workspace's navigation and top bar give way to the seat.
    assert view.locator(".aw-message b").count() == 0 and view.locator(".sidebar").is_hidden() and view.locator(".topbar").is_hidden()
    # A line written while the window is open appears without a reload.
    with log.open("a") as stream:
        stream.write(json.dumps({"type": "item.completed", "item": {
            "id": "c1", "type": "command_execution", "command": "lake build", "aggregated_output": "Build completed",
            "exit_code": 0, "status": "completed"}}) + "\n")
    view.locator(".aw-command", has_text="lake build").wait_for(timeout=15000)
    # Files open read-only, as text; a symbolic link is named, never followed.
    view.locator(".aw-tree-row .aw-name", has_text="notes.md").click()
    view.locator(".aw-lines").wait_for()
    assert view.locator(".aw-lines").inner_text() == "<img src=x onerror=alert(1)> lemma"
    assert view.locator("img[src='x']").count() == 0
    view.locator(".aw-tree-row .aw-name", has_text="key ↪").click()
    view.get_by_text("Links are never followed").wait_for()
    assert not problems, problems
    view.close()


def test_a_message_from_the_window_reaches_the_running_turn_and_streams_back(browser, workspace):
    run, service = workspace["solved"], workspace["server"].service
    store, original, answered = service.store, service.bootstrap, threading.Event()

    def bootstrap():
        # The page's request token comes with this answer; here it comes after the message is sent.
        answered.wait(timeout=30)
        return original()

    service.bootstrap = bootstrap
    live = live_turn(store, run)
    (live / "codex.events.jsonl").write_text("")
    view = browser.new_page(viewport={"width": 1440, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    view.goto(f"{workspace['base']}/#/runs/{run.id}/agents/primary")
    view.locator(".aw-turn.open").wait_for()
    view.locator("textarea.aw-draft").fill("Try <i>induction</i> on n.")
    view.locator("textarea.aw-draft").press("Control+Enter")
    # Sent before the page had its request token, the message waits for it instead of failing.
    answered.set()
    sent = view.locator(".aw-sent", has_text="Try <i>induction</i> on n.")
    sent.get_by_text("Waiting").wait_for(timeout=15000)
    assert view.locator("textarea.aw-draft").input_value() == "" and view.locator(".aw-sent i").count() == 0
    message = json.loads((store.run_dir(run.id) / "operator-messages.jsonl").read_text())
    assert (message["seat"], message["text"]) == ("primary", "Try <i>induction</i> on n.")
    # The transport confirms it once Codex shows it in the conversation, mid-turn.
    (live / "steer.jsonl").write_text(json.dumps({"id": message["id"], "turn": "t", "at": message["at"]}) + "\n")
    with (live / "codex.events.jsonl").open("a") as stream:
        stream.write(json.dumps({"type": "item.completed", "item": {
            "id": "u1", "type": "user_message", "client_id": message["id"], "text": message["text"]}}) + "\n")
    view.locator(".aw-user", has_text="Try <i>induction</i> on n.").wait_for(timeout=15000)
    sent.get_by_text("Steered into turn", exact=False).wait_for(timeout=15000)
    # Text streams in as a draft and is replaced by the completed message.
    (live / "codex.live.jsonl").write_text(json.dumps({"id": "m2", "kind": "message", "text": "Partial ans"}) + "\n")
    view.locator(".aw-message", has_text="Partial ans").wait_for(timeout=15000)
    with (live / "codex.events.jsonl").open("a") as stream:
        stream.write(json.dumps({"type": "item.completed", "item": {
            "id": "m2", "type": "agent_message", "text": "Partial answer, now complete."}}) + "\n")
    view.locator(".aw-message", has_text="Partial answer, now complete.").wait_for(timeout=15000)
    assert view.locator(".aw-message").count() == 1
    assert not problems, problems
    view.close()


def test_any_agent_name_is_accepted_and_models_and_efforts_are_picked_or_typed(browser, workspace):
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    view.goto(workspace["base"] + "/#/pool")
    view.wait_for_selector(".agent-card")
    view.locator(".page-head button.btn.primary").click()
    form = view.locator("div.card", has=view.locator("input[data-field='pool-id']"))
    # `default` names the workspace's original login, never an agent: derived, it is taken;
    # typed, it is refused before anything is sent.
    form.locator("input[data-field='pool-id']").fill("Default")
    form.get_by_text("Saved as ID “default-2”", exact=False).wait_for()
    form.locator("input[data-field='pool-id']").fill("default")
    form.get_by_text("names the workspace's original login", exact=False).wait_for()
    form.locator("button.btn.primary").click()
    form.locator(".notice.bad", has_text="cannot be an agent's ID").wait_for()
    assert "default" not in [agent["id"] for agent in httpx.get(workspace["base"] + "/api/agents").json()["agents"]]
    # A name that is not a plain ID is kept as the display name and given a derived ID.
    form.locator("input[data-field='pool-id']").fill("GPT 5.5 主力")
    form.get_by_text("Saved as ID “gpt-5-5”", exact=False).wait_for()
    # The ▾ opens every common choice, whatever is typed; a click fills the field.
    form.locator("button[data-combo='model']").click()
    options = form.locator(".combo-option")
    names = [options.nth(index).locator("span").first.inner_text() for index in range(options.count())]
    assert names[0] == "Use the default" and "gpt-6-astra" in names and "gpt-5.5" in names and "scripted-model" in names
    options.nth(names.index("gpt-6-astra")).click()
    assert form.locator("input[data-field='pool-model']").input_value() == "gpt-6-astra"
    assert form.locator(".combo-list").count() == 0
    form.locator("button[data-combo='effort']").click()
    choices = form.locator(".combo-option")
    efforts = [choices.nth(index).locator("span").first.inner_text() for index in range(choices.count())]
    assert {"low", "max", "ultra"} <= set(efforts)
    choices.nth(efforts.index("max")).click()
    assert form.locator("input[data-field='pool-effort']").input_value() == "max"
    # Any other value can be typed.
    form.locator("input[data-field='pool-model']").fill("my-own-model")
    form.locator("button.btn.primary").click()
    view.locator(".agent-card", has_text="GPT 5.5 主力").wait_for()
    listed = {agent["id"]: agent for agent in httpx.get(workspace["base"] + "/api/agents").json()["agents"]}
    saved = listed["gpt-5-5"]
    assert (saved["label"], saved["model"], saved["reasoning_effort"]) == ("GPT 5.5 主力", "my-own-model", "max")
    assert not problems, problems
    view.close()


def opened(browser, *, dialogs=False):
    """An English page that records every console error and uncaught exception."""
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    if dialogs:
        view.on("dialog", lambda dialog: dialog.accept())
    view.add_init_script("localStorage.setItem('matharcs.lang', 'en')")
    return view, problems


def settled_box(locator):
    """A box measured once the element has been laid out and stays put between two reads."""
    previous = None
    for _ in range(100):
        box = locator.bounding_box()
        if box and box["width"] and box == previous:
            return box
        previous = box
        locator.page.wait_for_timeout(50)
    raise AssertionError(f"{locator} never settled")


def pool_ids(base):
    return [agent["id"] for agent in httpx.get(base + "/api/agents").json()["agents"]]


def test_every_agent_is_edited_in_place_and_removed_the_same_way(browser, workspace):
    base, path = workspace["base"], workspace["root"] / ".matharcs" / "agents.json"
    stored = json.loads(path.read_text())
    # Connection settings the page is never sent; an edit made on the page keeps them.
    stored["agents"][0]["backend"].update(model="gpt-6.1-sol", reasoning_effort="high",
                                          codex_command="/opt/scripted/codex", native_web_search="cached")
    path.write_text(json.dumps(stored))
    view, problems = opened(browser, dialogs=True)
    view.goto(base + "/#/pool")
    card = view.locator(".agent-card", has=view.locator(".name", has_text=AGENT))
    card.wait_for()
    # A login of its own, shared with nobody, needs no row: every such card reads alike.
    assert card.locator("dt").all_inner_texts() == ["Model", "Effort"]
    # The same badge and the same actions as any agent the page added.
    assert card.locator(".agent-head .chip").inner_text() == "workspace" and card.get_by_role("button", name="Remove").count() == 1
    assert "built-in" not in view.locator("#view").inner_text()
    card.get_by_role("button", name="Edit").click()
    form = view.locator("div.card", has=view.locator("h2", has_text=f"Edit {AGENT}"))
    assert form.locator("input[data-field='pool-id']").is_disabled()
    assert form.locator("select").nth(1).input_value() == ""  # its own login
    # An edit starts from the agent's own settings; its model belongs to Codex, not to an endpoint.
    model, kind = form.locator("input[data-field='pool-model']"), form.locator("select").first
    assert (model.input_value(), form.locator("input[data-field='pool-effort']").input_value()) == ("gpt-6.1-sol", "high")
    kind.select_option("codex-api")
    assert model.input_value() == "gpt-6.1-sol"
    kind.select_option("responses")
    assert model.input_value() == ""
    kind.select_option("codex")
    assert model.input_value() == "gpt-6.1-sol" and form.locator("select").nth(1).input_value() == ""
    form.locator("button[data-combo='model']").click()
    options = form.locator(".combo-option")
    names = [options.nth(index).locator("span").first.inner_text() for index in range(options.count())]
    # A model Codex does not list for a ChatGPT sign-in says so before it fails a task.
    assert "not offered to Codex with ChatGPT sign-in" in options.nth(names.index("gpt-6.2-sol")).inner_text()
    assert "not offered" not in options.nth(names.index("scripted-model")).inner_text()
    options.nth(names.index("scripted-model")).click()
    form.locator("input[data-field='pool-label']").fill("Main")
    form.locator("button.btn.primary").click()
    edited = view.locator(".agent-card", has=view.locator(".name", has_text="Main"))
    edited.wait_for()
    # A display name puts the ID on a line of its own, however short, so every card reads alike.
    name, shown_id = settled_box(edited.locator(".who .name")), settled_box(edited.locator(".who code"))
    assert edited.locator(".who code").inner_text() == AGENT and shown_id["y"] >= name["y"] + name["height"] - 1
    saved = httpx.get(base + "/api/agents").json()["agents"]
    # It keeps its place: the pool's first agent is the one a task that names none takes.
    assert [agent["id"] for agent in saved] == [AGENT, "api"]
    assert (saved[0]["label"], saved[0]["model"], saved[0]["reasoning_effort"]) == ("Main", "scripted-model", "high")
    assert {"customized", "settings"}.isdisjoint(saved[0])
    kept = json.loads(path.read_text())["agents"][0]["backend"]
    assert (kept["codex_command"], kept["native_web_search"]) == ("/opt/scripted/codex", "cached")
    assert view.get_by_role("button", name="Back to config.yaml's settings").count() == 0
    # Removed like any other; nothing offers to put it back.
    view.locator(".agent-card", has=view.locator(".name", has_text="Main")).get_by_role("button", name="Remove").click()
    view.locator(".agent-card", has=view.locator(".name", has_text="Main")).wait_for(state="detached")
    assert pool_ids(base) == ["api"] and view.locator(".agent-card").count() == 1
    assert view.get_by_role("button", name="Put it back").count() == 0
    assert not problems, problems
    view.close()


def test_a_poll_read_before_a_pool_change_never_shows_the_pool_it_replaced(browser, workspace):
    base, server = workspace["base"], workspace["server"]
    service = server.service
    original, stage = service.bootstrap, {"now": None}
    asked, changed, looked = threading.Event(), threading.Event(), threading.Event()

    def bootstrap():
        if stage["now"] == "hold":
            stage["now"] = "after"
            data = original()  # the pool is read here, before the change ...
            asked.set()
            changed.wait(timeout=30)  # ... and answered just after the page has shown it
            time.sleep(0.2)
            return data
        if stage["now"] == "after":
            looked.wait(timeout=30)  # no later poll can correct the page before it is looked at
        return original()

    def save(document, save=server.agents.save):
        result = save(document)
        changed.set()
        return result

    service.bootstrap, server.agents.save = bootstrap, save
    view, problems = opened(browser, dialogs=True)
    view.goto(base + "/#/pool")
    api = view.locator(".agent-card", has=view.locator("code.hint", has_text=re.compile(r"^api$")))
    api.wait_for()
    stage["now"] = "hold"
    assert asked.wait(timeout=15)
    with view.expect_response(lambda response: response.url.endswith("/api/bootstrap"), timeout=30000):
        api.get_by_role("button", name="Remove").click()
        api.wait_for(state="detached")
    view.wait_for_timeout(500)  # the page has read the old answer
    assert view.locator(".agent-card").count() == 1
    looked.set()
    assert pool_ids(base) == [AGENT]
    assert not problems, problems
    view.close()


def test_a_server_another_version_started_is_sent_no_changes(browser, workspace, monkeypatch):
    # Such a server serves the current page files; an older one would read the page's partial
    # edits as whole settings and reset what the page never sees.
    base, path = workspace["base"], workspace["root"] / ".matharcs" / "agents.json"
    monkeypatch.setattr("matharcs.web.server.INSTANCE_PROTOCOL", INSTANCE_PROTOCOL - 1)
    before = path.read_bytes()
    view, problems = opened(browser, dialogs=True)
    view.goto(base + "/#/pool")
    view.locator("#banner .notice.bad", has_text="come from different versions of MathARCS").wait_for()
    api = view.locator(".agent-card", has=view.locator("code.hint", has_text=re.compile(r"^api$")))
    api.get_by_role("button", name="Remove").click()
    view.locator("#toast", has_text="the page sends no changes").wait_for()
    view.locator(".agent-card", has=view.locator(".name", has_text=AGENT)).get_by_role("button", name="Edit").click()
    form = view.locator("div.card", has=view.locator("h2", has_text=f"Edit {AGENT}"))
    form.locator("input[data-field='pool-label']").fill("Main")
    form.locator("button.btn.primary").click()
    form.locator(".notice.bad", has_text="the page sends no changes").wait_for()
    assert path.read_bytes() == before and pool_ids(base) == [AGENT, "api"]
    assert not problems, problems
    view.close()


def test_config_yaml_agents_are_read_only_and_backend_is_what_a_new_agent_starts_from(browser, workspace):
    base = workspace["base"]
    # config.yaml's agents come first; its backend is no agent, only the settings new ones start from.
    (workspace["root"] / "config.yaml").write_text(
        "backend:\n  model: template-model\n  reasoning_effort: high\nagents:\n  - id: lab\n    label: Lab\n")
    view, problems = opened(browser)
    view.goto(base + "/#/pool")
    lab = view.locator(".agent-card", has=view.locator(".name", has_text="Lab"))
    lab.wait_for()
    assert view.locator(".pool-group[data-kind='codex'] .agent-card .name").all_inner_texts() == ["Lab", AGENT]
    assert lab.locator(".agent-head .chip").inner_text() == "config.yaml"
    assert lab.get_by_role("button", name="Edit").count() == 0 and lab.get_by_role("button", name="Remove").count() == 0
    lab.get_by_text("Defined in config.yaml; read-only here.").wait_for()
    view.locator(".page-head button.btn.primary").click()
    form = view.locator("div.card", has=view.locator("input[data-field='pool-id']"))
    kind = form.locator("select").first

    def shown():
        return (form.locator("input[data-field='pool-model']").input_value(),
                form.locator("input[data-field='pool-effort']").input_value())

    assert shown() == ("template-model", "high")
    kind.select_option("responses")  # a model belongs to its provider: none is carried over
    assert shown() == ("", "")
    kind.select_option("codex-api")
    assert shown() == ("template-model", "high")
    kind.select_option("codex")
    form.locator("input[data-field='pool-id']").fill("fresh")
    form.locator("button.btn.primary").click()
    view.locator(".agent-card", has=view.locator(".name", has_text="fresh")).wait_for()
    fresh = {agent["id"]: agent for agent in httpx.get(base + "/api/agents").json()["agents"]}["fresh"]
    assert (fresh["kind"], fresh["model"], fresh["reasoning_effort"], fresh["account"]) == ("codex", "template-model", "high", "fresh")
    # An edit shows the agent's own settings, not the template's.
    view.locator(".agent-card", has=view.locator(".name", has_text=AGENT)).get_by_role("button", name="Edit").click()
    form = view.locator("div.card", has=view.locator("h2", has_text=f"Edit {AGENT}"))
    assert form.locator("input[data-field='pool-model']").input_value() == "gpt-6-astra"
    assert not problems, problems
    view.close()


def test_an_empty_pool_says_how_to_begin_and_the_workbench_follows_the_pool(browser, workspace):
    base = workspace["base"]
    view, problems = opened(browser)
    stages, nav = view.locator(".pipeline .stage"), view.locator("#nav button")
    view.goto(base + "/#/new")
    stages.first.wait_for()
    stages.nth(0).click()  # Find: one agent, preselected from the pool
    chosen = view.locator("select[data-field='agent']")
    assert chosen.input_value() == AGENT and view.locator("#start").is_enabled()
    # The last agent leaves the pool elsewhere (another tab, `matharcs agents remove`).
    (workspace["root"] / ".matharcs" / "agents.json").write_text(json.dumps({"agents": []}))
    view.locator("#start-reason", has_text="Add an agent to the pool first.").wait_for(timeout=15000)
    assert nav.nth(3).locator(".count").count() == 0  # Overview, New task, Runs, Agent pool, Problems
    for index in (1, 2, 3, 0):  # Solve, Formalize, Organize, then back to Find
        stages.nth(index).click()
        view.locator("#start-reason", has_text="Add an agent to the pool first.").wait_for()
        assert view.locator("#start").is_disabled()
    # The overview names the same first step.
    nav.nth(0).click()
    view.locator(".next-step.setup", has_text="Add an agent to the pool").wait_for()
    nav.nth(3).click()
    empty = view.locator(".card.empty", has_text="No agents in the pool yet")
    empty.wait_for()
    assert view.locator(".agent-card").count() == 0 and view.locator(".page-head button.btn.primary").count() == 0
    assert "original login" not in empty.inner_text()  # there is none in this workspace
    empty.get_by_role("button", name="＋ Add an agent").click()
    form = view.locator("div.card", has=view.locator("input[data-field='pool-id']"))
    form.locator("input[data-field='pool-id']").fill("solo")
    form.locator("button.btn.primary").click()
    view.locator(".agent-card", has=view.locator(".name", has_text="solo")).wait_for()
    assert view.locator(".card.empty").count() == 0
    # The draft that was left without an agent takes the new one.
    nav.nth(1).click()
    chosen.wait_for()
    assert chosen.input_value() == "solo" and view.locator("#start").is_enabled()
    assert not problems, problems
    view.close()


def test_a_config_yaml_selection_naming_an_agent_the_pool_lacks_is_named_not_sent(browser, workspace):
    (workspace["root"] / "config.yaml").write_text(
        f"solve:\n  agents: [default, {AGENT}]\n  supervisor: default\nfind:\n  agent: default\n")
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/new")
    notice = view.locator(".notice.warn", has_text="not in the pool")
    notice.wait_for()
    assert "so they are not used here: default." in notice.inner_text()
    assert "no longer has a built-in default agent; to keep the login it used, add an agent" in notice.inner_text()
    # The seats it does have are taken; the missing supervisor falls back to seat 1.
    assert view.locator(".seat.on .name").all_inner_texts() == [AGENT]
    assert view.locator("select[data-field='supervisor']").input_value() == ""
    view.locator(".pipeline .stage").nth(0).click()
    assert view.locator("select[data-field='agent']").input_value() == AGENT
    view.locator(".notice.warn", has_text="so they are not used here: default.").wait_for()
    # Once an agent uses that login, the notice names it instead of asking for another.
    path = workspace["root"] / ".matharcs" / "agents.json"
    path.write_text(json.dumps({"agents": [*json.loads(path.read_text())["agents"],
                                           {"id": "main", "backend": {"mode": "codex", "codex_identity": "default"}}]}))
    view.reload()
    view.locator(".notice.warn", has_text="main uses the login it had, so choose that agent instead").wait_for()
    assert not problems, problems
    view.close()


def test_settings_an_earlier_version_kept_for_its_built_in_agent_are_shown_and_kept(browser, workspace):
    base, path = workspace["base"], workspace["root"] / ".matharcs" / "agents.json"
    legacy = {"label": "Main", "removed": True, "backend": {"model": "gpt-6.2-sol"}}
    path.write_text(json.dumps({**json.loads(path.read_text()), "default": legacy}))
    view, problems = opened(browser, dialogs=True)
    view.goto(base + "/#/pool")
    notice = view.locator(".notice", has_text="former built-in agent")
    notice.wait_for()
    assert "(label Main, model gpt-6.2-sol, removed from the pool)" in notice.inner_text()
    assert "To keep using that login, add an agent" in notice.inner_text()
    assert view.locator(".agent-card").count() == 2  # it defines no agent
    # The page neither edits nor clears it: a save carries it forward.
    api = view.locator(".agent-card", has=view.locator("code.hint", has_text=re.compile(r"^api$")))
    api.get_by_role("button", name="Remove").click()
    api.wait_for(state="detached")
    assert json.loads(path.read_text())["default"] == legacy and pool_ids(base) == [AGENT]
    assert view.locator(".notice", has_text="former built-in agent").count() == 1
    view.locator("#language").click()
    view.locator(".notice", has_text="旧版内置智能体").wait_for()
    assert "显示名称 Main" in view.locator(".notice", has_text="旧版内置智能体").inner_text()
    # Once an agent uses that login, the notice says so instead of asking for another.
    view.locator("#language").click()
    stored = json.loads(path.read_text())
    stored["agents"].append({"id": "main", "backend": {"mode": "codex", "codex_identity": "default"}})
    path.write_text(json.dumps(stored))
    view.reload()
    notice = view.locator(".notice", has_text="former built-in agent")
    notice.wait_for()
    assert "main uses that login now." in notice.inner_text() and "To keep using" not in notice.inner_text()
    assert not problems, problems
    view.close()


def codex_pool(workspace, *agents):
    """The fixture's pool plus these Codex agents (id, namespace or None for its own)."""
    path = workspace["root"] / ".matharcs" / "agents.json"
    stored = json.loads(path.read_text())
    stored["agents"] += [{"id": agent, "backend": {"mode": "codex", **({"codex_identity": login} if login else {})}}
                         for agent, login in agents]
    path.write_text(json.dumps(stored))


def scripted_logins(workspace, monkeypatch, emails):
    """Sign-in answers by login namespace, as Codex keeps them; a sign-out clears that login."""
    def operate(backend, action="status", **kwargs):
        if action in {"logout", "switch"}:
            emails[backend.codex_identity] = None
        email = emails.get(backend.codex_identity)
        return {"available": True, "authenticated": bool(email), "login": None, "error": None,
                "account": {"type": "chatgpt", "email": email, "plan_type": "pro"} if email else None}
    monkeypatch.setattr(workspace["server"].agents, "operate", operate)


def card_of(view, name):
    return view.locator(".agent-card", has=view.locator(".name", has_text=re.compile(f"^{re.escape(name)}$")))


def seat_of(view, name):
    return view.locator(".seat", has=view.locator(".name", has_text=re.compile(f"^{re.escape(name)}$")))


def polls(view, count=2):
    """Wait for this many more of the page's 2.5 s polls: whatever runs on its own has run by then."""
    for _ in range(count):
        with view.expect_response(lambda response: response.url.endswith("/api/bootstrap"), timeout=15000):
            pass


def reading(windows, *, allowed=True, reached=None, spare=None, limits=None):
    return {"allowed": allowed, "resets_available": spare, "read_at": int(time.time()), "limits": limits or [{
        "id": "codex", "name": None, "model": None, "reached": reached, "credits": None, "windows": windows}]}


def window(used, minutes, seconds):
    return {"used_percent": used, "minutes": minutes, "resets_at": int(time.time()) + seconds}


def test_signing_one_agent_out_updates_every_card_that_shares_its_login(browser, workspace, monkeypatch):
    codex_pool(workspace, ("deep", AGENT))
    emails = {AGENT: "shared@example.org"}
    scripted_logins(workspace, monkeypatch, emails)
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/pool")
    first, deep = card_of(view, AGENT), card_of(view, "deep")
    deep.get_by_text("shared@example.org").wait_for()
    # A change found by one card's Refresh reaches the other card that shares the login.
    emails[AGENT] = "other@example.org"
    first.get_by_role("button", name="Refresh").click()
    deep.get_by_text("other@example.org").wait_for()
    deep.get_by_role("button", name="Sign out").click()
    deep.get_by_role("button", name="Sign in with ChatGPT").wait_for()
    # The other card asks again for the login it shares instead of showing it still signed in.
    first.get_by_role("button", name="Sign in with ChatGPT").wait_for()
    assert first.get_by_text("Signed in", exact=True).count() == 0
    assert not problems, problems
    view.close()


def test_a_login_to_share_is_offered_by_the_agents_that_use_it(browser, workspace):
    codex_pool(workspace, ("deep", AGENT))
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/pool")

    def offered(name):
        card_of(view, name).get_by_role("button", name="Edit").click()
        chosen = view.locator("div.card", has=view.locator("input[data-field='pool-id']")).locator("select").nth(1)
        found = (chosen.locator("option").all_inner_texts(), chosen.input_value())
        view.get_by_role("button", name="Cancel").click()
        return found

    card_of(view, "deep").wait_for()
    # An agent is never offered its own login as if it were another's.
    assert offered(AGENT) == (["Its own login (sign in on its card)"], "")
    assert offered("deep") == (["Its own login (sign in on its card)", f"Share the login of {AGENT}"], AGENT)
    # Once no other agent uses that login, keeping it is offered as just that.
    path = workspace["root"] / ".matharcs" / "agents.json"
    stored = json.loads(path.read_text())
    path.write_text(json.dumps({"agents": [agent for agent in stored["agents"] if agent["id"] != AGENT]}))
    view.reload()
    card_of(view, "deep").wait_for()
    assert offered("deep") == (["Its own login (sign in on its card)", "Keep its current login"], AGENT)
    assert not problems, problems
    view.close()


def test_a_long_id_wraps_beside_its_badge(browser, workspace):
    path = workspace["root"] / ".matharcs" / "agents.json"
    stored = json.loads(path.read_text())
    stored["agents"].append({"id": "lab_" + "x" * 56, "label": "Lab", "backend": {"mode": "codex"}})
    path.write_text(json.dumps(stored))
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/pool")
    card = view.locator(".agent-card", has=view.locator(".name", has_text="Lab"))
    card.wait_for()
    shown, badge = settled_box(card.locator(".who code")), settled_box(card.locator(".agent-head .chip"))
    # Wrapped onto more lines rather than running under the badge or out of the card.
    assert shown["x"] + shown["width"] <= badge["x"] and shown["height"] > 1.5 * badge["height"]
    assert not problems, problems
    view.close()


def test_usage_is_read_only_when_asked_once_per_login_and_follows_the_account(browser, workspace, monkeypatch):
    server, base = workspace["server"], workspace["base"]
    codex_pool(workspace, ("twin", AGENT))  # two agents, one login
    emails = {AGENT: "researcher@example.org"}
    scripted_logins(workspace, monkeypatch, emails)
    asked = []

    def usage(identifier):
        asked.append(identifier)
        login = server.agents.pool().get(identifier).backend.codex_identity
        return {"authenticated": True, "account": {"email": emails[login]}, "error": None, "error_code": None,
                "usage": reading([window(100.0, 10080, 4 * 86400 + 600)], allowed=False,
                                 reached="rate_limit_reached", spare=1)}

    monkeypatch.setattr(server.agents, "usage", usage)
    view, problems = opened(browser)
    view.goto(base + "/#/pool")
    first, twin = card_of(view, AGENT), card_of(view, "twin")
    twin.locator(".email").wait_for()
    polls(view)
    # Reading usage asks OpenAI: nothing on the page does it on its own, across its polls too.
    assert asked == [] and view.locator(".usage").count() == 0
    with view.expect_response(lambda response: "/usage" in response.url):
        view.locator("button[data-action='usage']").click()
    for card in (first, twin):
        card.get_by_text("Usage limit reached").wait_for()
    # One read for the login both agents use, shown on both cards.
    assert len(asked) == 1
    shown = first.locator(".usage").inner_text()
    assert "Weekly" in shown and "0% left" in shown and "(in 4 d)" in shown and "1 usage reset(s) left" in shown
    assert card_of(view, "<img src=x onerror=alert(1)>").locator(".usage").count() == 0  # a Responses agent
    # Choosing seats shows the same reading beside each seat, and can read it again.
    view.goto(base + "/#/new")
    for name in (AGENT, "twin"):
        seat_of(view, name).locator(".usage-brief.bad", has_text="usage limit reached").wait_for()
    polls(view)
    assert len(asked) == 1
    with view.expect_response(lambda response: "/usage" in response.url):
        view.locator("button[data-action='usage']").click()
    seat_of(view, AGENT).locator(".usage-brief.bad").wait_for()
    assert len(asked) == 2
    # A reading belongs to the account it was read for: another account found by Refresh hides it.
    view.goto(base + "/#/pool")
    emails[AGENT] = "someone-else@example.org"
    first.get_by_role("button", name="Refresh").click()
    twin.get_by_text("someone-else@example.org").wait_for()
    assert view.locator(".usage").count() == 0
    # Read again, then signed out on either card: the reading goes from both.
    with view.expect_response(lambda response: "/usage" in response.url):
        view.locator("button[data-action='usage']").click()
    first.get_by_text("Usage limit reached").wait_for()
    twin.get_by_role("button", name="Sign out").click()
    first.get_by_role("button", name="Sign in with ChatGPT").wait_for()
    assert view.locator(".usage").count() == 0 and len(asked) == 3
    view.goto(base + "/#/new")
    seat_of(view, AGENT).wait_for()
    assert view.locator(".usage-brief").count() == 0
    assert not problems, problems
    view.close()


def test_the_seat_phrase_names_the_tightest_window_and_when_a_spent_account_resets(browser, workspace, monkeypatch):
    server, base = workspace["server"], workspace["base"]
    codex_pool(workspace, ("bo", None), ("cy", None), ("dee", None), ("eve", None))
    emails = {name: f"{name}@example.org" for name in (AGENT, "bo", "cy", "dee", "eve")}
    scripted_logins(workspace, monkeypatch, emails)
    other_model = {"id": "codex_other", "name": None, "model": "another-model", "reached": "rate_limit_reached",
                   "credits": None, "windows": [window(100.0, 10080, 86400)]}
    readings = {
        AGENT: reading([window(10.0, 300, 7200), window(75.0, 10080, 3 * 86400)]),
        "bo": reading([window(100.0, 300, 7800), window(100.0, 10080, 4 * 86400 + 600)], reached="rate_limit_reached"),
        "cy": reading([window(50.0, 10080, 86400)], allowed=False),
        # Another model's limit is spent; the one that meters this agent is not.
        "dee": reading(None, limits=[{"id": "codex", "name": None, "model": None, "reached": None, "credits": None,
                                       "windows": [window(20.0, 10080, 86400)]}, other_model]),
        "eve": reading([window(99.6, 10080, 86400)], spare=1),
    }
    flight = {"now": 0, "most": 0}

    def usage(identifier):
        flight["now"] += 1
        flight["most"] = max(flight["most"], flight["now"])
        time.sleep(0.3)
        flight["now"] -= 1
        return {"authenticated": True, "account": {"email": emails[identifier]}, "error": None, "error_code": None,
                "usage": readings[identifier]}

    monkeypatch.setattr(server.agents, "usage", usage)
    view, problems = opened(browser)
    view.goto(base + "/#/new")
    seat_of(view, "eve").wait_for()
    view.locator("button[data-action='usage']").click()
    view.locator("button[data-action='usage']:not([disabled])").wait_for()  # every read has answered
    brief = {name: seat_of(view, name).locator(".usage-brief") for name in readings}
    assert brief[AGENT].inner_text() == "Weekly 25% left"  # the tightest window, not the first
    assert "usage limit reached" in brief["bo"].inner_text() and "(in 4 d)" in brief["bo"].inner_text()
    assert "usage limit reached" in brief["cy"].inner_text()  # OpenAI's word for the account
    assert brief["dee"].inner_text() == "Weekly 80% left"
    assert brief["eve"].inner_text() == "Weekly <1% left"
    assert flight["most"] <= 4  # at most four reads at a time
    view.goto(base + "/#/pool")
    card_of(view, "eve").locator(".email").wait_for()
    for name, chip in ((AGENT, 0), ("bo", 1), ("cy", 1), ("dee", 0), ("eve", 0)):
        assert card_of(view, name).locator(".usage .usage-line .chip.bad").count() == chip, name
    # A spare reset is mentioned only for an account that is out.
    assert "usage reset" not in card_of(view, "eve").locator(".usage").inner_text()
    assert "another-model" in card_of(view, "dee").locator(".usage").inner_text()
    assert not problems, problems
    view.close()


def test_a_failed_read_says_why_in_the_pages_language_and_keeps_the_last_reading(browser, workspace, monkeypatch):
    server, base = workspace["server"], workspace["base"]
    codex_pool(workspace, ("cy", None))
    emails = {AGENT: "researcher@example.org", "cy": "cy@example.org"}
    scripted_logins(workspace, monkeypatch, emails)
    answers = {AGENT: [{"authenticated": True, "account": {"email": emails[AGENT]}, "error": None, "error_code": None,
                        "usage": reading([window(40.0, 10080, 86400)])},
                       {"authenticated": None, "account": None, "usage": None, "error_code": "USAGE_TIMEOUT",
                        "error": "Reading usage timed out. Check the network/proxy settings."}],
               "cy": [{"authenticated": False, "usage": None, "error": None, "error_code": None}] * 2}
    monkeypatch.setattr(server.agents, "usage", lambda identifier: answers[identifier].pop(0))
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    view.add_init_script("localStorage.setItem('matharcs.lang', 'zh')")
    view.goto(base + "/#/pool")
    first, cy = card_of(view, AGENT), card_of(view, "cy")
    cy.locator(".email").wait_for()
    view.locator("button[data-action='usage']").click()
    first.get_by_text("剩 60%").wait_for()
    view.locator("button[data-action='usage']").click()
    first.get_by_text("读取额度超时", exact=False).wait_for()
    assert "剩 60%" in first.locator(".usage").inner_text()  # the last good reading stays, with why
    assert cy.locator(".usage").count() == 0  # signed out: nothing to show on its card
    view.locator("#language").click()
    first.get_by_text("Reading usage timed out", exact=False).wait_for()
    view.goto(base + "/#/new")
    seat_of(view, "cy").locator(".usage-brief", has_text="not signed in").wait_for()
    view.close()


def test_the_run_list_counts_each_filter_and_offers_the_most_recent_run(browser, workspace, monkeypatch):
    base, service = workspace["base"], workspace["server"].service
    answer, seen = service.bootstrap, threading.Event()

    def bootstrap():
        seen.wait(timeout=15)  # the first answer waits until the page was seen waiting for it
        return answer()

    monkeypatch.setattr(service, "bootstrap", bootstrap)
    view, problems = opened(browser)
    # Opened before the first answer, the page says it is connecting: no list, no count, no run.
    view.goto(base + "/#/runs")
    view.locator(".card.empty", has_text="Connecting to the local server…").wait_for()
    assert view.locator(".run-panel, .seg-count, .run-item, .detail").count() == 0
    seen.set()
    filters = view.locator(".seg-block button[data-filter]")
    view.locator(".run-item").first.wait_for()
    # The list is a section of its own, its problems the headings under it.
    assert view.locator(".run-panel h2").inner_text() == "Task list" and view.locator(".run-group h3").count() == 2

    def counts():
        return {filters.nth(index).get_attribute("data-filter"): filters.nth(index).locator(".seg-count").inner_text()
                for index in range(filters.count())}

    # Every run of the fixture has finished: none is running or needs attention.
    assert counts() == {"all": "4", "running": "0", "attention": "0", "finished": "4"}
    # The counts follow the search.
    view.locator("input[data-field='history-search']").fill("Identity")
    view.locator(".run-item").nth(2).wait_for()
    assert counts() == {"all": "3", "running": "0", "attention": "0", "finished": "3"}
    view.locator("input[data-field='history-search']").fill("")
    view.locator("input[data-field='history-search']").blur()  # a poll never rebuilds a field being typed in
    # With no run chosen, the empty pane offers the most recently updated one: the Find run,
    # created first, once it is the one updated last.
    service.store.save(service.store.load(workspace["found"].id), "touch")
    view.locator(".card.empty", has_text="The most recently updated is “number theory” (Find").wait_for(timeout=15000)
    runs = httpx.get(base + "/api/bootstrap").json()["runs"]
    latest = max(runs, key=lambda run: run["updated_at"])
    assert latest["id"] == workspace["found"].id
    view.get_by_role("button", name="Open the most recent task").click()
    view.locator(".detail .ladder, .detail .tabs").first.wait_for()
    assert view.url.endswith(f"#/runs/{latest['id']}")
    # One primary action: the run's own next step, never "New task" beside it.
    assert view.locator(".page-head button.btn.primary").count() == 0
    assert view.locator(".page-head button.btn", has_text="New task").count() == 1
    # Under a filter and a search that list nothing, the list's own address offers no run they
    # hide, only the way back to the whole list; that then opens the most recent run.
    view.locator("button[data-filter='running']").click()
    view.locator("input[data-field='history-search']").fill("Identity")
    view.locator("#nav button").nth(2).click()  # Overview, New task, Runs
    view.locator(".runs-layout .card.empty", has_text="4 tasks not listed").wait_for()
    assert view.url.endswith("#/runs") and view.get_by_role("button", name="Open the most recent task").count() == 0
    view.get_by_role("button", name="Show all tasks").click()
    view.wait_for_url(re.compile(f"#/runs/{latest['id']}$"))
    view.locator(f".run-item.active[data-run='{latest['id']}']").wait_for()
    assert view.locator("button[data-filter='all']").get_attribute("aria-pressed") == "true"
    assert view.locator("input[data-field='history-search']").input_value() == "" and view.locator(".run-item").count() == 4
    assert not problems, problems
    view.close()


def test_the_task_summary_names_the_seats_and_the_most_the_stage_can_establish(browser, workspace):
    path = workspace["root"] / ".matharcs" / "agents.json"
    stored, long = json.loads(path.read_text()), "maximilian.featherstonehaugh-wolfeschlegel@institute-for-advanced-mathematics.example.org"
    path.write_text(json.dumps({**stored, "agents": [*stored["agents"], {"id": "long", "label": long, "backend": {"mode": "codex"}}]}))
    view, problems = opened(browser)
    view.set_viewport_size({"width": 1440, "height": 900})
    view.goto(workspace["base"] + "/#/new")
    summary = view.locator(".submit-card")
    summary.locator("#start").wait_for()
    # Solve: at most a model's opinion, never a formal verification.
    assert summary.locator(".chip.model", has_text="A model's opinion").count() == 1 and summary.locator(".chip.ok").count() == 0
    assert "not a formal verification" in summary.inner_text()
    assert summary.get_by_text("None chosen yet").count() == 1
    plus = view.locator(".seat").first.locator(".stepper button").last
    plus.click()
    plus.click()
    # The seats are listed in the summary under the names the server will give them.
    assert summary.locator(".seat-names .chip").all_inner_texts() == [AGENT, f"{AGENT} #2"]
    # Each stepper names the agent it acts on, for a list of buttons read out of context.
    assert [button.get_attribute("aria-label") for button in seat_of(view, long).locator(".stepper button").all()] == [
        f"Fewer seats: {long}", f"One more copy: {long}"]
    # A long name wraps inside its chip, copy number and all, and the page never scrolls sideways.
    seat_of(view, long).get_by_role("button", name=f"One more copy: {long}").click()
    seat_of(view, long).get_by_role("button", name=f"One more copy: {long}").click()
    assert summary.locator(".seat-names .chip").all_inner_texts() == [AGENT, f"{AGENT} #2", long, f"{long} #2"]
    right = summary.evaluate("node => node.getBoundingClientRect().right")
    assert all(edge <= right for edge in summary.locator(".seat-names .chip").evaluate_all(
        "chips => chips.map((chip) => chip.scrollWidth <= chip.clientWidth ? chip.getBoundingClientRect().right : Infinity)"))
    assert view.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    view.fill("textarea.math", "Prove that 1 + 1 = 2.")
    assert view.locator("#start").is_enabled()
    # The start button and why it waits stay in view while the form scrolls.
    view.mouse.wheel(0, 4000)
    view.wait_for_timeout(300)
    box = view.locator("#start").bounding_box()
    assert box and 0 <= box["y"] and box["y"] + box["height"] <= 900
    # Formalize: a machine fact about the Lean statement, whose faithfulness is a person's to confirm.
    view.locator(".pipeline .stage").nth(2).click()
    assert summary.locator(".chip.ok", has_text="A machine fact").count() == 1 and summary.locator(".chip.model").count() == 0
    assert "yours to confirm" in summary.inner_text()
    # The assistants establish no new level.
    for index, words in ((0, "Establishes no evidence level"), (3, "Establishes no new evidence level")):
        view.locator(".pipeline .stage").nth(index).click()
        assert summary.locator(".ceiling .chip").count() == 0 and words in summary.locator(".ceiling").inner_text()
    assert not problems, problems
    view.close()


def test_the_pool_summary_counts_logins_once_and_reads_nothing_on_its_own(browser, workspace, monkeypatch):
    server, base = workspace["server"], workspace["base"]
    codex_pool(workspace, ("twin", AGENT))  # two agents, one login
    emails = {AGENT: "researcher@example.org"}
    scripted_logins(workspace, monkeypatch, emails)
    asked = []

    def usage(identifier):
        asked.append(identifier)
        return {"authenticated": True, "account": {"email": emails[AGENT]}, "error": None, "error_code": None,
                "usage": reading([window(100.0, 10080, 86400)], allowed=False, reached="rate_limit_reached")}

    monkeypatch.setattr(server.agents, "usage", usage)
    view, problems = opened(browser)
    view.goto(base + "/#/pool")
    strip = view.locator(".pool-summary")
    card_of(view, "twin").locator(".email").wait_for()
    cells = strip.locator(".stat")
    assert cells.nth(0).locator(".stat-value").inner_text() == "3"
    # Kinds are listed with commas: a kind's own name has a " · " in it.
    assert cells.nth(0).locator(".stat-note").inner_text() == "2 Codex · ChatGPT login, 1 Responses API"
    # One login, whichever of its two agents asked: signed in once, never called ready.
    cells.nth(1).get_by_text("signed in").wait_for()
    assert cells.nth(1).locator(".stat-value").inner_text().startswith("1 / 1")
    assert "ready" not in strip.inner_text().lower()
    # Usage is read only on request; until then the strip says so and sends nothing.
    polls(view)
    assert asked == [] and cells.nth(2).locator(".stat-value").inner_text() == "—"
    assert "Read only when you click Check usage" in cells.nth(2).inner_text()
    view.locator("button[data-action='usage']").click()
    cells.nth(2).get_by_text("logins out of usage").wait_for()
    assert cells.nth(2).locator(".stat-value").inner_text().startswith("1 / 1") and len(asked) == 1
    # Signed out, the login counts as not signed in and its reading, another account's, goes.
    card_of(view, "twin").get_by_role("button", name="Sign out").click()
    cells.nth(1).locator(".stat-value", has_text="0 / 1").wait_for()
    cells.nth(2).locator(".stat-value", has_text="—").wait_for()
    assert len(asked) == 1
    assert not problems, problems
    view.close()


def test_a_login_that_joins_the_pool_later_is_read_when_asked_not_shown_as_being_read(browser, workspace, monkeypatch):
    # Opening the pool page reads each login once. One that joins the pool after that (from another
    # tab, or `matharcs agents add`) is not read by a poll: the summary counts it out and says so,
    # never "Reading…" with nothing reading, and its card offers Refresh.
    emails = {AGENT: "researcher@example.org", "eve": "eve@example.org"}
    scripted_logins(workspace, monkeypatch, emails)
    view, problems = opened(browser)
    asked = []
    view.on("request", lambda request: asked.append(request.url) if re.search(r"/api/agents/eve/account", request.url) else None)
    view.goto(workspace["base"] + "/#/pool")
    logins = view.locator(".pool-summary .stat").nth(1)
    card_of(view, AGENT).locator(".email").wait_for()
    assert logins.locator(".stat-value").inner_text().startswith("1 / 1")
    codex_pool(workspace, ("eve", None))
    eve = card_of(view, "eve")
    eve.wait_for(timeout=15000)
    polls(view)
    assert logins.locator(".stat-value").inner_text().startswith("1 / 1") and "Reading" not in logins.inner_text()
    assert logins.locator(".stat-note").inner_text() == "1 login not read yet: use Refresh on its card"
    assert eve.locator(".agent-login").inner_text().startswith("Sign-in status not read yet") and asked == []
    eve.get_by_role("button", name="Refresh").click()
    eve.locator(".email").wait_for()
    logins.locator(".stat-value", has_text="2 / 2").wait_for()
    assert logins.locator(".stat-note").inner_text() == "Kept in this workspace; Test connection checks whether the provider accepts it"
    assert len(asked) == 1
    assert not problems, problems
    view.close()


def test_evidence_colours_never_make_a_model_opinion_look_like_a_machine_fact(browser, workspace, monkeypatch):
    base, service = workspace["base"], workspace["server"].service
    answer = service.detail

    def detail(run_id):
        # Two earlier returns whose Lean check did not pass, as receipts record them: one ran out of
        # its time limit, one could not start.
        data = answer(run_id)
        if run_id == workspace["solved"].id:
            signals = data["team"]["campaign"]["signals"]
            signals[:0] = [{**signals[0], "worker_id": "seat-timeout", "status": "check_failed", "mechanical_check": "TIMEOUT"},
                           {**signals[0], "worker_id": "seat-unavailable", "status": "partial", "mechanical_check": "UNAVAILABLE"}]
        return data

    monkeypatch.setattr(service, "detail", detail)
    view, problems = opened(browser)
    view.goto(f"{base}/#/runs/{workspace['solved'].id}")
    ladder = view.locator(".ladder")
    ladder.wait_for()
    # Each rung names the kind of evidence it is; a supervisor's acceptance is a model's opinion.
    accepted = ladder.locator(".rung.reached.k-model")
    assert accepted.count() == 1 and accepted.locator(".rung-kind").inner_text() == "A model's opinion"
    assert ladder.locator(".rung.k-machine").count() == 1 and ladder.locator(".rung.reached.k-machine").count() == 0
    view.locator(".tabs button").nth(1).click()
    signal = view.locator(".timeline .event .chip").first
    signal.wait_for()
    assert signal.inner_text() == "claims complete" and signal.get_attribute("class") == "chip"  # a bare claim
    # A Lean check is said in one word in the tone of its verdict: one that ran and did not pass is
    # a failure (red), one that could not start a gap (amber). Neither wears a machine fact's shield.
    def lean_tag(worker):
        event = view.locator(".timeline .event", has=view.locator("code", has_text=re.compile(f"^{worker}$")))
        return event.locator(".chip", has_text="Lean")

    timed_out, not_started = lean_tag("seat-timeout"), lean_tag("seat-unavailable")
    assert (timed_out.inner_text(), timed_out.get_attribute("class")) == ("Lean · not passed", "chip bad")
    assert (not_started.inner_text(), not_started.get_attribute("class")) == ("Lean · not run", "chip warn")
    assert timed_out.locator("svg").count() == 0 and not_started.locator("svg").count() == 0
    assert timed_out.get_attribute("title") == "not passed (the check's time limit was reached) · TIMEOUT"
    assert not_started.get_attribute("title") == "not run (the check could not start) · UNAVAILABLE"
    view.locator(".tabs button").nth(2).click()
    candidate = view.locator(".item.candidate.accepted")
    candidate.wait_for()
    assert candidate.locator(".chip.model", has_text="Supervisor-accepted").count() == 1 and candidate.locator(".chip.ok").count() == 0
    # The kernel check is a machine fact; the human rung stays open, never filled by the platform.
    view.goto(f"{base}/#/runs/{workspace['formal'].id}")
    view.locator(".ladder").wait_for()
    machine = view.locator(".rung.reached.k-machine")
    assert machine.count() == 1 and machine.locator(".rung-kind").inner_text() == "A machine fact"
    human = view.locator(".rung.k-human")
    assert human.count() == 1 and view.locator(".rung.reached.k-human").count() == 0
    assert human.locator(".rung-kind").inner_text() == "A person's judgment"
    # The run list's ladder in miniature is neutral: whose word each rung is, is said in words,
    # never by a hue (a green pip would be a machine fact without its tag and shield).
    pips = view.locator(f".run-item[data-run='{workspace['formal'].id}'] .pips")
    drawn = pips.locator(".pip").evaluate_all("""pips => pips.map((pip) => [pip.classList.contains("on"),
        getComputedStyle(pip).borderTopColor, getComputedStyle(pip).backgroundColor])""")
    assert [on for on, _, _ in drawn] == [True, True, True, False]
    assert len({colour for on, colour, _ in drawn if on}) == 1 and {fill for _, _, fill in drawn} == {"rgba(0, 0, 0, 0)"}
    assert pips.get_attribute("aria-label") == ("Evidence ladder: Lean submitted ✓ · Kernel-checked ✓ · "
                                                "Statement reviewed ✓ · Human-confirmed —")
    # The return that brought the checked formalization: its check passed, a machine fact with its shield.
    view.locator(".tabs button").nth(1).click()
    passed = view.locator(".timeline .event .chip", has_text="Lean")
    passed.wait_for()
    assert (passed.inner_text(), passed.get_attribute("class"), passed.locator("svg").count()) == ("Lean · passed", "chip ok", 1)
    view.locator(".tabs button").nth(2).click()
    view.locator(".item.accepted .chip.ok", has_text="Kernel-checked").wait_for()
    # The passed check is green only as that fact: it opens with its tag and shield, no glyph of its own.
    receipt = view.locator(".item.accepted .check-block .notice.ok")
    tag = receipt.locator(":scope > .chip.ok:first-child")
    assert tag.inner_text() == "A machine fact" and tag.locator("svg").count() == 1
    assert receipt.evaluate("node => getComputedStyle(node, '::before').content") == "none"
    assert not problems, problems
    view.close()


def test_copy_selects_the_text_for_ctrl_c_when_the_clipboard_is_unavailable(browser, workspace, monkeypatch):
    # Opened by IP address (say from the Windows host of a WSL machine) the page has no clipboard API.
    # The text waits, selected, in a field of the toast, which no poll rebuilds: here the device code
    # of a sign-in in progress, whose card every poll draws again.
    pending = {"available": True, "authenticated": False, "account": None, "error": None,
               "login": {"status": "pending", "url": "https://auth.example.org/device", "user_code": "ABCD-1234"}}
    monkeypatch.setattr(workspace["server"].agents, "operate", lambda backend, action="status", **kwargs: pending)
    view, problems = opened(browser)
    view.add_init_script("Object.defineProperty(Navigator.prototype, 'clipboard', { get: () => undefined })")
    view.goto(workspace["base"] + "/#/pool")
    card, toast = card_of(view, AGENT), view.locator("#toast")
    card.locator(".device-code code", has_text="ABCD-1234").wait_for()
    assert card.get_by_role("link", name="Continue at OpenAI (opens in a new tab)", exact=True).count() == 1
    card.get_by_role("button", name="Copy", exact=True).click()
    toast.get_by_text("Press Ctrl+C to copy").wait_for()
    polls(view)
    assert view.evaluate("getSelection().toString()") == "ABCD-1234"
    field = toast.locator("input.copy-field")
    assert toast.is_visible() and field.input_value() == "ABCD-1234"
    assert field.evaluate("node => [node === document.activeElement, node.selectionStart, node.selectionEnd]") == [True, 0, 9]
    # Once copied the toast says so, and focus is back on the button that asked, redrawn as it was.
    view.keyboard.press("Control+C")
    toast.get_by_text("Copied.").wait_for()
    assert view.evaluate("[document.activeElement.closest('.agent-card')?.dataset.agent, document.activeElement.textContent]") == [AGENT, "Copy"]
    # A run's ID the same way; Escape closes the toast and also gives focus back.
    run = workspace["solved"].id
    view.goto(f"{workspace['base']}/#/runs/{run}")
    view.get_by_role("button", name="Copy the run ID").click()
    toast.get_by_text("Press Ctrl+C to copy").wait_for()
    polls(view)
    assert view.evaluate("getSelection().toString()") == run
    view.keyboard.press("Escape")
    toast.wait_for(state="hidden")
    assert view.evaluate("document.activeElement.getAttribute('aria-label')") == "Copy the run ID"
    # Tab leaves the field as it would leave that button: the toast closes and focus moves on to the
    # run's next control, not past the end of the page.
    view.get_by_role("button", name="Copy the run ID").click()
    toast.get_by_text("Press Ctrl+C to copy").wait_for()
    view.keyboard.press("Tab")
    toast.wait_for(state="hidden")
    assert view.evaluate("document.activeElement.closest('.detail-actions') !== null")
    assert not problems, problems
    view.close()


def test_keyboard_focus_and_the_status_region_survive_the_pages_polls(browser, workspace):
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/new")
    stage = view.locator(".pipeline .stage").nth(2)
    stage.wait_for()
    # The connection status is a live region: polls that change nothing leave it alone, so it
    # is not read out again every few seconds.
    status = view.locator("#workspace .workspace-name").element_handle()
    focused = "[document.activeElement.closest('#nav, .pipeline')?.className, document.activeElement.textContent]"
    view.locator("#nav button").nth(2).focus()  # Overview, New task, Runs
    polls(view)
    assert status.evaluate("node => node.isConnected") and view.evaluate(focused) == ["nav", "Runs4"]
    # A button keeps keyboard focus across polls, and when leaving a field lets a deferred update through.
    view.locator("input[data-field='title']").fill("A title")
    stage.focus()
    polls(view)
    where, words = view.evaluate(focused)
    assert where == "pipeline" and words.startswith("Formalize")
    assert not problems, problems
    view.close()


def test_a_poll_keeps_focus_on_the_same_agents_button_or_lets_it_go(browser, workspace, monkeypatch):
    # Cards with the same buttons, each its own login: after a poll focus follows the agent,
    # never the place, where another agent's Sign out would act at once.
    codex_pool(workspace, ("bo", None), ("cy", None), ("dee", None))
    emails = {name: f"{name}@example.org" for name in (AGENT, "bo", "cy", "dee")}
    scripted_logins(workspace, monkeypatch, emails)
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/pool")
    for name in emails:
        card_of(view, name).locator(".email").wait_for()
    card_of(view, "cy").get_by_role("button", name="Sign out").focus()
    # The agent before it leaves the pool elsewhere (another tab, `matharcs agents remove`).
    path = workspace["root"] / ".matharcs" / "agents.json"
    stored = json.loads(path.read_text())
    path.write_text(json.dumps({**stored, "agents": [agent for agent in stored["agents"] if agent["id"] != "bo"]}))
    card_of(view, "bo").wait_for(state="detached", timeout=15000)
    polls(view)
    focused = """document.activeElement === document.body ? "body"
        : [document.activeElement.closest(".agent-card")?.dataset.agent, document.activeElement.textContent]"""
    where = view.evaluate(focused)
    assert where in (["cy", "Sign out"], "body")
    # Enter then signs out the agent the person chose, or nothing at all.
    view.keyboard.press("Enter")
    if where != "body":
        card_of(view, "cy").get_by_text("Not signed in").wait_for()
    assert (emails[AGENT], emails["dee"]) == (f"{AGENT}@example.org", "dee@example.org")
    assert not problems, problems
    view.close()


def test_the_top_bar_follows_the_language_the_theme_and_the_connection(browser, workspace, monkeypatch):
    service = workspace["server"].service
    answer, outage, seen = service.bootstrap, {"on": False}, threading.Event()

    def bootstrap():
        seen.wait(timeout=15)  # the first answer waits until the page was seen waiting for it
        if outage["on"]:
            raise RuntimeError("scripted outage")
        return answer()

    monkeypatch.setattr(service, "bootstrap", bootstrap)
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/#/new")
    status, nav, theme = view.locator("#workspace"), view.locator("#nav button"), view.locator("#theme")
    # Before the first answer the page is connecting: not disconnected, and no figure is invented.
    status.get_by_text("Connecting…").wait_for()
    assert status.locator(".dot.bad").count() == 0 and "Disconnected" not in status.inner_text()
    seen.set()
    status.locator(".workspace-name", has_text="Connected to this workspace").wait_for()
    assert view.locator(".tagline-arcs").inner_text() == "Autoformalization · Reasoning · Collaborative Solving"
    assert view.locator(".tagline-platform").inner_text() == "Math research experiment platform"
    assert nav.nth(0).inner_text() == "Overview" and view.title() == "New task · MathARCS"
    # The language switch names the other language in that language, and rebuilds the bar and the nav.
    assert view.locator("#language span[lang='zh-CN']").inner_text() == "中文"
    view.locator("#language").click()
    view.locator(".tagline-arcs", has_text="自动形式化 · 推理 · 协作求解").wait_for()
    assert view.locator(".tagline-platform").inner_text() == "数学研究实验平台"
    assert [nav.nth(index).locator(".nav-text").inner_text() for index in range(5)] == ["概览", "新建任务", "运行记录", "智能体池", "问题库"]
    assert status.locator(".workspace-name").inner_text() == "已连接本地工作区" and status.get_attribute("title") == "已连接本地工作区"
    assert view.locator("#language span[lang='en']").inner_text() == "English" and view.title() == "新建任务 · MathARCS"
    # The theme button says what it will do, and does it.
    action = {"light": "切换到深色主题", "dark": "切换到浅色主题"}
    before = view.evaluate("document.documentElement.dataset.theme")
    after = "dark" if before == "light" else "light"
    assert theme.get_attribute("aria-label") == action[before]
    theme.click()
    assert view.evaluate("document.documentElement.dataset.theme") == after
    assert theme.get_attribute("aria-label") == theme.get_attribute("title") == action[after]
    # The server stops answering, then answers again. On a narrow bar the words stay in the
    # status region, and are shown while the connection is lost.
    view.set_viewport_size({"width": 700, "height": 900})
    words = status.locator(".workspace-name")
    assert "已连接本地工作区" in status.aria_snapshot() and words.bounding_box()["width"] <= 1
    outage["on"] = True
    words.filter(has_text="未连接").wait_for(timeout=15000)
    assert status.locator(".dot.bad").count() == 1 and words.bounding_box()["width"] > 1
    outage["on"] = False
    words.filter(has_text="已连接本地工作区").wait_for(timeout=15000)
    assert status.locator(".dot.bad").count() == 0 and words.bounding_box()["width"] <= 1
    assert [message for message in problems if "500" not in message] == []  # the outage's own errors only
    view.close()


def test_the_page_opens_on_an_overview_whose_figures_lead_to_what_they_count(browser, workspace):
    base, store = workspace["base"], workspace["server"].service.store
    found, solved, formal, paper = (workspace[key] for key in ("found", "solved", "formal", "paper"))
    view, problems = opened(browser)
    view.set_viewport_size({"width": 1440, "height": 900})
    # An empty address opens the overview: the first section, which the brand links to as well.
    view.goto(base + "/")
    tiles, nav = view.locator(".kpis"), view.locator("#nav button")
    tiles.locator(".result-row").first.wait_for()
    assert nav.nth(0).inner_text() == "Overview" and nav.nth(0).get_attribute("aria-current") == "page"
    assert view.locator(".topbar .brand").get_attribute("href") == "#/overview"
    # The platform's name and tagline are the top bar's: the overview has the shared page head,
    # which says the tagline only where the bar has no room for it, so it is said once.
    head, tagline = view.locator("#view .page-head"), "Autoformalization · Reasoning · Collaborative Solving · Math research experiment platform"
    assert view.locator("h1").count() == 1 and head.locator("h1").inner_text() == "Overview"
    assert view.locator(".topbar .tagline-arcs").inner_text() == "Autoformalization · Reasoning · Collaborative Solving"
    assert view.locator(".topbar .tagline-platform").inner_text() == "Math research experiment platform"
    assert view.locator(".topbar .tagline").is_visible() and not head.locator(".page-desc").is_visible()
    view.set_viewport_size({"width": 1024, "height": 900})
    assert not view.locator(".topbar .tagline").is_visible() and head.locator(".page-desc").inner_text() == tagline
    view.set_viewport_size({"width": 1440, "height": 900})

    def figure(key):
        return tiles.locator(f".kpi[data-kpi='{key}'] .kpi-value").inner_text()

    def result(level):
        return tiles.locator(f".result-row[data-level='{level}']")

    # The fixture's four runs have finished. Each result counts once, by its accepted version,
    # under the kind of evidence it is: a model's opinion never wears a machine fact's colour.
    # A figure that counts nothing is plain: it opens no list that would hold nothing.
    assert (figure("running"), figure("attention")) == ("0", "0")
    assert tiles.locator("button.kpi[data-kpi='running'], button.kpi[data-kpi='attention']").count() == 0
    assert [result(level).locator(".result-num").inner_text() for level in ("CLAIMED", "TEAM_ACCEPTED", "KERNEL_CHECKED")] == ["0", "1", "1"]
    assert result("REJECTED").count() == 0
    for level, kind, words in (("CLAIMED", "chip", "A claim"), ("TEAM_ACCEPTED", "chip model", "A model's opinion"),
                               ("KERNEL_CHECKED", "chip ok", "A machine fact")):
        chip = result(level).locator(".chip")
        assert (chip.get_attribute("class"), chip.inner_text()) == (kind, words)
    pool = tiles.locator(".kpi[data-kpi='pool']")
    assert figure("pool") == "2 agents" and "1 Codex · ChatGPT login, 1 Responses API" in pool.inner_text()
    assert "signed in" not in pool.inner_text()  # no login was read on this page
    # The pipeline: each stage's runs and the most it can establish, worded as on New task.
    stage = {key: view.locator(f".flow-stage[data-stage='{key}']") for key in ("find", "solve", "formalize", "organize")}
    assert [card.locator(".flow-count").inner_text() for card in stage.values()] == ["1 run"] * 4
    assert stage["solve"].locator(".chip.model", has_text="A model's opinion").count() == 1 and stage["solve"].locator(".chip.ok").count() == 0
    assert "not a formal verification" in stage["solve"].inner_text()
    assert stage["formalize"].locator(".chip.ok", has_text="A machine fact").count() == 1 and stage["formalize"].locator(".chip.model").count() == 0
    assert "yours to confirm" in stage["formalize"].inner_text()
    for key in ("find", "organize"):
        assert stage[key].locator(".flow-ceiling .chip").count() == 0 and "Establishes no" in stage[key].inner_text()
    # Recent runs, newest first, each with the level of its result. The title takes the width;
    # Solve, Formalize and Organize of one problem share it, so each link names its workflow too.
    runs = sorted(httpx.get(base + "/api/bootstrap").json()["runs"], key=lambda run: run["updated_at"], reverse=True)
    rows = view.locator(".recent-runs tbody tr")
    assert rows.evaluate_all("rows => rows.map((row) => row.dataset.run)") == [run["id"] for run in runs]
    assert view.locator(".recent-runs thead th").all_inner_texts() == ["Title", "State", "Evidence level"]
    for run, name in ((solved, "Solve"), (formal, "Formalize"), (paper, "Organize")):
        link = view.locator(".recent-runs").get_by_role("link", name=f"{run.problem.title} · {name}", exact=True)
        assert link.get_attribute("href") == f"#/runs/{run.id}"
    assert view.locator(f".recent-runs tr[data-run='{formal.id}'] .chip.ok").inner_text() == "Kernel-checked"
    assert view.locator(f".recent-runs tr[data-run='{solved.id}'] .chip.model").inner_text() == "Supervisor-accepted"
    # Next steps: the kernel-checked formalization waits for a person to read its Lean statement;
    # the accepted Solve result is not offered again, since a Formalize task started from it.
    steps = view.locator(".next-step")
    assert steps.count() == 1
    human = view.locator(f".next-step.human[data-run='{formal.id}']")
    assert "Read the Lean statement and confirm it" in human.inner_text()
    # Its button names the run it opens, for a list of buttons read out of context.
    assert human.get_by_role("button", name=f"Read it: {formal.problem.title}", exact=True).count() == 1
    assert human.locator(".chip.ok", has_text="Kernel-checked").count() == 1
    assert human.locator(".chip.human", has_text="A person's judgment").count() == 1
    assert "Lean kernel check: available here" in view.locator(".next-steps .panel-foot").inner_text()

    # A run that failed, a run in progress, and an accepted Solve result no Formalize task started from.
    failed = store.load(found.id)
    failed.state, failed.last_error = State.FAILED, "The provider refused the request"
    store.save(failed, "test_failed")
    team = Orchestrator(store, TeamBackend())
    second = team.drive(team.create(load_config(workspace["root"]), Problem(id="second", title="Second identity", statement=STATEMENT),
                                    workflow=Workflow.SOLVE, agents=[AGENT]).id)
    with store.lock(paper.id):  # held here, the run is busy to the server
        # Offered only once that run is idle again, so the one running after it is this one.
        offered = view.locator(f".next-step.formalize[data-run='{second.id}']")
        offered.wait_for(timeout=15000)
        tiles.locator(".kpi[data-kpi='running'] .kpi-value", has_text="1").wait_for(timeout=15000)
        attention = tiles.locator(".kpi[data-kpi='attention']")
        assert figure("attention") == "1" and "warn" in attention.get_attribute("class").split()
        assert result("TEAM_ACCEPTED").locator(".result-num").inner_text() == "2"
        assert "No Formalize task has started from this Solve task" in offered.inner_text()
        assert offered.locator(".chip.model", has_text="Supervisor-accepted").count() == 1 and offered.locator(".chip.ok").count() == 0
        assert steps.count() == 2
        # Each figure opens the runs list under its own filter, at the run it counted.
        for key, run in (("running", paper), ("attention", found)):
            nav.nth(0).click()
            tiles.locator(f"button.kpi[data-kpi='{key}']").click()
            view.wait_for_url(re.compile(f"#/runs/{run.id}$"))
            assert view.locator(f"button[data-filter='{key}']").get_attribute("aria-pressed") == "true"
            assert view.locator(".run-item").count() == 1
        # The next step starts Formalize from that run.
        nav.nth(0).click()
        offered.get_by_role("button", name="Formalize").click()
        view.locator(".pipeline .stage[aria-pressed='true']", has_text="Formalize").wait_for()
        assert view.locator("select[data-field='from_run']").input_value() == second.id

    # Each stage's quick start opens New task at that stage.
    for key, name in (("find", "Find"), ("solve", "Solve"), ("formalize", "Formalize"), ("organize", "Organize")):
        nav.nth(0).click()
        view.locator(f".flow-stage[data-stage='{key}'] .flow-start").click()
        view.locator(".pipeline .stage[aria-pressed='true']", has_text=name).wait_for()
        assert view.url.endswith("#/new")
    # A recent run opens its record, listed beside it: the Attention filter the figure left set
    # gives way to the whole list, since this run is not under it.
    nav.nth(0).click()
    view.locator(f".recent-runs tr[data-run='{solved.id}'] .recent-state").click()
    view.locator(".detail .ladder").wait_for()
    assert view.url.endswith(f"#/runs/{solved.id}")
    assert view.locator(".run-item.active").count() == 1 and view.locator(f".run-item.active[data-run='{solved.id}']").count() == 1
    assert view.locator("button[data-filter='all']").get_attribute("aria-pressed") == "true"
    # All runs opens the most recent run in place of the list's own address, so Back returns here.
    nav.nth(0).click()
    view.locator(".recent-runs").get_by_role("button", name="All runs").click()
    view.wait_for_url(re.compile(r"#/runs/run-[a-f0-9]{12}$"))
    view.locator(".run-item.active").wait_for()
    view.go_back()
    view.wait_for_url(re.compile(r"#/overview$"))
    tiles.wait_for()
    # New task opens the workbench; the pool figure, the pool.
    head.get_by_role("button", name="New task").click()
    view.locator(".pipeline").wait_for()
    nav.nth(0).click()
    pool.click()
    view.locator(".agent-card").first.wait_for()
    assert view.url.endswith("#/pool")
    # An address the page does not know opens the overview too.
    view.goto(base + "/#/nowhere")
    tiles.wait_for()
    assert nav.nth(0).get_attribute("aria-current") == "page"
    assert not problems, problems
    view.close()


def test_the_overview_reads_no_sign_in_or_usage_on_its_own(browser, workspace, monkeypatch):
    server, base = workspace["server"], workspace["base"]
    emails = {AGENT: "researcher@example.org"}
    scripted_logins(workspace, monkeypatch, emails)
    monkeypatch.setattr(server.agents, "usage", lambda identifier: {
        "authenticated": True, "account": {"email": emails[AGENT]}, "error": None, "error_code": None,
        "usage": reading([window(100.0, 10080, 86400)], allowed=False, reached="rate_limit_reached")})
    view, problems = opened(browser)
    asked = []
    view.on("request", lambda request: asked.append(request.url)
            if re.search(r"/api/agents/[^/]+/(account|usage)", request.url) else None)
    view.goto(base + "/")
    pool = view.locator(".kpi[data-kpi='pool']")
    pool.wait_for()
    # Opening the overview reads no login and no usage, and makes no claim about either.
    polls(view)
    assert asked == []
    assert "signed in" not in pool.inner_text() and "usage" not in pool.inner_text().lower()
    # The pool page reads each login when opened, and usage when asked; the overview then shows
    # what this page learned, still without asking again.
    pool.click()
    card_of(view, AGENT).locator(".email").wait_for()
    view.locator("button[data-action='usage']").first.click()
    view.locator(".pool-summary").get_by_text("logins out of usage").wait_for()
    view.locator("#nav button").nth(0).click()
    pool.get_by_text("ChatGPT logins: 1 / 1 signed in").wait_for()
    assert "Out of usage: 1 / 1 logins" in pool.inner_text()
    before = len(asked)
    polls(view)
    assert len(asked) == before
    # Signed in is never called ready, in either language.
    assert not re.search(r"\bready\b", view.locator("#view").inner_text().lower())
    view.locator("#language").click()
    pool.get_by_text("ChatGPT 登录：已登录 1 / 1").wait_for()
    assert "1 个 Codex · ChatGPT 登录、1 个 Responses API" in pool.inner_text()
    assert "就绪" not in view.locator("#view").inner_text()
    assert not problems, problems
    view.close()


def test_an_invalid_config_yaml_leaves_the_pool_figure_unread_not_empty(browser, workspace):
    # While config.yaml is invalid the pool is not read: the figure says so and claims no empty
    # pool, so nothing asks to add an agent the pool may already hold.
    path = workspace["root"] / "config.yaml"
    valid = path.read_text()
    path.write_text("backend:\n  mode: nonsense-mode\n")
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/")
    pool = view.locator(".kpi[data-kpi='pool']")
    pool.wait_for()
    view.locator("#banner", has_text="check config.yaml").wait_for()
    assert pool.locator(".kpi-value").inner_text() == "—" and "Not read: config.yaml is invalid" in pool.inner_text()
    assert view.locator(".next-step.setup").count() == 0
    assert view.locator("#view .page-head").get_by_role("button").all_inner_texts() == ["New task"]
    # Fixed, the file is read again and the figure counts the pool.
    path.write_text(valid)
    pool.locator(".kpi-value", has_text="2 agents").wait_for(timeout=15000)
    assert "Not read" not in pool.inner_text()
    assert not problems, problems
    view.close()


def test_a_workspace_with_no_run_opens_on_what_to_do_first(browser, workspace, monkeypatch):
    service = workspace["server"].service
    answer = service.bootstrap
    monkeypatch.setattr(service, "bootstrap", lambda: {**answer(), "runs": []})
    agents = workspace["root"] / ".matharcs" / "agents.json"
    agents.write_text(json.dumps({"agents": []}))
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/")
    head, nav = view.locator("#view .page-head"), view.locator("#nav button")
    # Nothing to count yet: no figures, no recent runs, no run counts. Adding an agent comes
    # first, as the page's one primary action and its first next step.
    view.locator(".next-step.setup", has_text="Add an agent to the pool").wait_for()
    assert view.locator(".kpis, .recent-runs, .flow-count").count() == 0 and view.locator(".flow-stage").count() == 4
    assert view.locator("#view > .page-head + .next-steps + .flow-section").count() == 1
    assert head.get_by_role("button").all_inner_texts() == ["Add an agent"]
    head.get_by_role("button", name="Add an agent").click()
    view.wait_for_url(re.compile("#/pool$"))
    # The runs page says how to begin in one card, with no list to search or filter.
    nav.nth(2).click()  # Overview, New task, Runs
    card = view.locator(".card.empty", has_text="No runs yet")
    card.wait_for()
    assert "Start your first task under New task." in card.inner_text()
    assert view.locator(".runs-layout, .run-panel").count() == 0 and view.locator(".page-head button").count() == 0
    card.get_by_role("button", name="New task").click()
    view.wait_for_url(re.compile("#/new$"))
    # With an agent but still no run, starting a task comes first.
    agents.write_text(json.dumps({"agents": [{"id": AGENT, "backend": {"mode": "codex"}}]}))
    nav.nth(0).click()
    head.get_by_role("button", name="New task").wait_for(timeout=15000)
    assert view.locator("#view > .page-head + .flow-section + .next-steps").count() == 1
    assert view.locator(".kpis, .recent-runs, .next-step.setup").count() == 0
    assert not problems, problems
    view.close()


def test_next_steps_past_the_first_four_open_in_place(browser, workspace, monkeypatch):
    service, formal = workspace["server"].service, workspace["formal"]
    answer = service.bootstrap

    def bootstrap():
        # Six more kernel-checked formalizations, each waiting for a person to read it.
        data = answer()
        checked = next(run for run in data["runs"] if run["id"] == formal.id)
        data["runs"] += [{**checked, "id": f"run-{index:012x}", "title": f"Lemma {index}", "problem_key": f"lemma-{index}"}
                         for index in range(1, 7)]
        return data

    monkeypatch.setattr(service, "bootstrap", bootstrap)
    view, problems = opened(browser)
    view.goto(workspace["base"] + "/")
    steps, more = view.locator(".next-step"), view.locator(".next-more button")
    more.wait_for()
    assert view.locator(".next-steps .panel-extra").inner_text() == "7" and steps.count() == 4
    assert more.inner_text() == "3 more" and more.get_attribute("aria-expanded") == "false"
    # The rest open in place, and the button keeps focus while its words change.
    more.click()
    more.filter(has_text="Show fewer").wait_for()
    assert steps.count() == 7 and more.get_attribute("aria-expanded") == "true"
    assert view.evaluate("document.activeElement.closest('.next-more') !== null")
    more.click()
    more.filter(has_text="3 more").wait_for()
    assert steps.count() == 4
    assert not problems, problems
    view.close()
