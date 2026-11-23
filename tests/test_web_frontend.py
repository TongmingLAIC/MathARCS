"""The browser workspace: packaged assets, a strict CSP, text-only rendering, and a real-DOM smoke test."""

import json
import re
import shutil
import subprocess
import threading
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from agents import PASSING, STATEMENT, AssistantBackend, TeamBackend, fake_lean

from matharcs.config import load_config
from matharcs.models import Problem, Workflow
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import Store
from matharcs.web.server import ASSETS, LocalServer
from matharcs.web.service import WebService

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


def test_both_interface_languages_are_written_side_by_side():
    # Sentences are L("中文", "English") pairs next to their use; a one-language call is a mistake.
    for script in SCRIPTS:
        source = script.read_text()
        for match in re.finditer(r"\bL\((`(?:[^`\\]|\\.)*`|\"(?:[^\"\\]|\\.)*\")\s*\)", source):
            raise AssertionError(f"{script.name}: L() needs both languages: {match.group(0)[:80]}")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A workspace holding one scripted run of every workflow, served on a free port."""
    fake_lean(monkeypatch)
    (tmp_path / "config.yaml").write_text("find:\n  fetch_sources: false\n")
    (tmp_path / ".matharcs").mkdir()
    (tmp_path / ".matharcs" / "agents.json").write_text(json.dumps({"agents": [
        {"id": "api", "label": "<img src=x onerror=alert(1)>", "backend": {"mode": "chat"}}]}))
    store, config = Store(tmp_path), load_config(tmp_path)
    item = {"id": "p1", "title": "Shortlisted <b>problem</b>", "statement": "Prove X.", "status": "UNKNOWN"}
    finder = Orchestrator(store, AssistantBackend(
        {"kind": "selection", "summary": "one", "problem": item, "shortlist": [item]}))
    found = finder.drive(finder.create(config, workflow=Workflow.FIND, discovery_request="number theory").id)
    team = Orchestrator(store, TeamBackend())
    solved = team.drive(team.create(config, Problem(id="identity", title="Identity", statement=STATEMENT),
                                    workflow=Workflow.SOLVE, agents=["default", "default"]).id)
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
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "found": found, "solved": solved,
           "formal": formal, "paper": paper, "server": server}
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
    assert view.locator(".seat").count() == 2  # default + the workspace pool agent
    # An agent label is shown as text; markup in it is inert.
    assert view.locator(".seat .name", has_text="<img src=x onerror=alert(1)>").count() == 1
    assert view.locator("img[src='x']").count() == 0
    assert view.locator("#start").is_disabled()  # nothing typed yet
    view.fill("textarea.math", "Prove that 1 + 1 = 2.")
    assert view.locator("#start").is_enabled()
    view.locator(".seat").first.locator(".stepper button").last.click()
    assert view.locator(".seat").first.locator("output").inner_text() == "2"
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
    assert not problems, problems
    view.close()


def test_agent_form_can_share_the_workspace_login(browser, workspace):
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.goto(workspace["base"] + "/#/pool")
    view.wait_for_selector(".agent-card")
    view.locator(".page-head button.btn.primary").click()
    form = view.locator("div.card", has=view.locator("input[placeholder='codex-b']"))
    form.locator("input[placeholder='codex-b']").fill("deep")
    form.locator("select").nth(1).select_option("default")
    form.locator("button.btn.primary").click()
    view.locator(".agent-card").nth(2).wait_for()  # The page's CSP forbids evaluated strings.
    listed = {agent["id"]: agent for agent in httpx.get(workspace["base"] + "/api/agents").json()["agents"]}
    # Stored by name, so it follows the workspace login; no separate sign-in is created.
    assert listed["deep"]["account"] == "default" and listed["deep"]["backend"]["codex_identity"] == "default"
    # Editing shows the saved choice instead of silently resetting it.
    view.locator(".agent-card", has_text="deep").locator(
        "button.btn.sm:not(.primary):not(.ghost):not(.danger)").click()
    assert view.locator("div.card", has=view.locator("input[placeholder='codex-b']")).locator(
        "select").nth(1).input_value() == "default"
    assert not problems, problems
    view.close()


def test_connection_test_shows_the_providers_answer_only_when_asked(browser, workspace):
    view = browser.new_page(viewport={"width": 1280, "height": 900})
    problems = []
    view.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    view.on("pageerror", lambda error: problems.append(str(error)))
    view.goto(workspace["base"] + "/#/pool")
    view.wait_for_selector(".agent-card")
    default, api = view.locator(".agent-card").nth(0), view.locator(".agent-card").nth(1)
    # Opening the page sends nothing: a test is one explicit click per agent.
    assert view.locator("[data-result]").count() == 0 and view.locator("button[data-action='test']").count() == 2
    default.locator("button[data-action='test']").click()
    default.locator("[data-result='ok']").wait_for()
    assert api.locator("[data-result]").count() == 0
    api.locator("button[data-action='test']").click()
    api.locator("[data-result='refused']").wait_for()
    # The provider's sentence is shown as text; markup in it is inert.
    refusal = api.locator(".notice.bad")
    assert refusal.inner_text() == "The provider refused <b>this</b> account (restricted, HTTP 400)"
    assert refusal.locator("b").count() == 0 and default.locator(".notice.bad").count() == 0
    assert not problems, problems
    view.close()


def test_a_timed_out_sign_in_check_reads_as_unknown_and_is_asked_again(browser, workspace, monkeypatch):
    """A busy machine can miss the status deadline; that is not a lost login."""
    timeout = {"available": False, "authenticated": False, "account": None, "login": None,
               "error_code": "ACCOUNT_TIMEOUT", "error": "Codex account request timed out; sign-in status could not be confirmed."}
    signed_in = {"available": True, "authenticated": True, "login": None, "error": None,
                 "account": {"type": "chatgpt", "email": "r***@example.org", "plan_type": "pro"}}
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
