import socket

import httpx
import pytest
from agents import pooled

from matharcs.config import Config, ToolConfig
from matharcs.find.literature import collect_sources
from matharcs.models import Citation, OpenStatus, Problem, Workflow, now
from matharcs.runtime.orchestrator import Orchestrator
from matharcs.storage.core import safe_path
from matharcs.tooling.execution import python_exec
from matharcs.tooling.sources import (
    WebTools,
    conservative_status,
    parse_arxiv,
    parse_page,
    public_url,
)


def test_python_runs_real_sympy_in_isolation(tmp_path):
    result = python_exec(
        "import sympy as s\nprint(s.factor(s.Symbol('x')**2-1))", tmp_path, ToolConfig()
    )
    assert result["status"] == "OK", result
    assert "(x - 1)*(x + 1)" in result["stdout"]


@pytest.mark.parametrize("operation", ["read", "write", "truncate", "chmod"])
def test_python_cannot_access_or_damage_outside_files(tmp_path, operation):
    secret = tmp_path / "private.txt"
    secret.write_text("private test fixture")
    code = {
        "read": f"print(open({str(secret)!r}).read())",
        "write": f"open({str(secret)!r},'w').write('changed')",
        "truncate": f"import os\nos.truncate({str(secret)!r},0)",
        "chmod": f"import os\nos.chmod({str(secret)!r},0)",
    }[operation]
    result = python_exec(code, tmp_path / "sandbox", ToolConfig())
    assert result["status"] == "ERROR"
    assert "PermissionError" in result["stderr"]
    assert secret.read_text() == "private test fixture"


@pytest.mark.parametrize(
    "code",
    [
        "import socket\nsocket.socket()",
        "import subprocess\nsubprocess.run(['/usr/bin/true'])",
    ],
)
def test_network_and_process_creation_are_blocked(tmp_path, code):
    result = python_exec(code, tmp_path, ToolConfig())
    assert result["status"] == "ERROR"
    assert "PermissionError" in result["stderr"]


def test_worker_has_no_parent_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("MATHARCS_TEST_SECRET", "do-not-inherit")
    result = python_exec(
        "import os\nprint(os.environ.get('MATHARCS_TEST_SECRET'))", tmp_path, ToolConfig()
    )
    assert result["status"] == "OK"
    assert result["stdout"].strip() == "None"


def test_experiment_cannot_rewrite_its_source_record(tmp_path):
    result = python_exec(
        "open('../experiment.py','w').write('fake source')", tmp_path, ToolConfig()
    )
    assert result["status"] == "ERROR"
    assert "fake source" in (tmp_path / "experiment.py").read_text()
    assert (tmp_path / "experiment.py").read_text().startswith("open(")


def test_timeout_and_output_limits(tmp_path):
    result = python_exec("while True: pass", tmp_path / "timeout", ToolConfig(timeout_seconds=0.2))
    assert result["status"] == "TIMEOUT"
    assert result["elapsed_seconds"] < 3
    result = python_exec(
        "while True: print('x'*1000)", tmp_path / "output", ToolConfig(max_output_chars=1000)
    )
    assert result["status"] != "OK"
    assert len(result["stdout"]) <= 1000


def test_file_tool_paths_and_symlinks_cannot_escape(tmp_path):
    root = tmp_path / "artifacts"
    root.mkdir()
    (root / "escape").symlink_to(tmp_path)
    for relative in ("../private.txt", "/etc/passwd", "escape/private.txt"):
        with pytest.raises(ValueError):
            safe_path(root, relative)


def test_erdos_parser_extracts_statement_without_promoting_status():
    html = '<title>9 | Erdős Problems</title><div class="problem-text" id="open"><div id="content">Is $P(n)$ true?</div><div id="tags">number theory</div></div><script>malicious text</script>'
    result = parse_page(html, "https://www.erdosproblems.com/9")
    problem = Problem.model_validate(result["problem"])
    assert problem.id == "erdos-9"
    assert problem.statement == "Is $P(n)$ true?"
    assert problem.status == OpenStatus.UNKNOWN
    assert "malicious text" not in result["text"]


def test_aim_links_are_resolved_without_treating_list_as_a_proof():
    result = parse_page(
        '<title>Problems</title><main><a href="/lists/a">Algebra</a></main>',
        "https://aimath.org/problemlists/",
    )
    assert result["links"][0]["url"] == "https://aimath.org/lists/a"
    assert result["problem"] is None


def test_arxiv_parses_authors_and_dates():
    xml = '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/1234.5678</id><title>A theorem</title><author><name>A. Researcher</name></author><published>2025-01-01</published><summary>Partial result.</summary></entry></feed>'
    result = parse_arxiv(xml)[0]
    assert result["authors"] == ["A. Researcher"]
    assert result["published_at"] == "2025-01-01"
    assert result["url"].startswith("https://")
    assert result["retrieved_at"]


def test_open_status_is_not_established_by_two_fresh_urls():
    source, paper = "https://www.erdosproblems.com/9", "https://arxiv.org/abs/1234.5678"
    problem = Problem(
        id="test",
        title="Test",
        statement="P",
        source_url=source,
        status=OpenStatus.OPEN,
        status_evidence=[source, paper],
    )
    assert conservative_status(problem, []).status == OpenStatus.UNKNOWN
    first = {"status": "OK", "url": source, "retrieved_at": now()}
    assert conservative_status(problem, [first]).status == OpenStatus.UNKNOWN
    second = {"status": "OK", "results": [{"url": paper, "retrieved_at": now()}]}
    checked = conservative_status(problem, [first, second])
    assert checked.status == OpenStatus.UNKNOWN
    assert checked.evidence_assessment.reasons
    assert checked.status_checked_at
    first["retrieved_at"] = "2020-01-01T00:00:00+00:00"
    assert conservative_status(problem, [first, second]).status == OpenStatus.UNKNOWN


def test_problem_source_deduplication(store):
    a = Problem(id="one", title="One", statement="P", source_url="https://example.org/problem")
    b = a.model_copy(update={"id": "two"})
    store.save_problem(a)
    b = store.save_problem(b)
    assert b.id == a.id
    assert len(store.list_problems()) == 1


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://127.0.0.1/",
        "https://u:p@example.org/",
        "http://example.org:8080/",
    ],
)
def test_public_url_validation(url):
    with pytest.raises(ValueError):
        public_url(url)


def test_private_dns_result_is_blocked(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("10.0.0.1", 443))])
    with pytest.raises(ValueError, match="Private"):
        public_url("https://example.org/")


def resolves_to(monkeypatch, *addresses):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [
        (10 if ":" in address else 2, 1, 6, "", (address, 443)) for address in addresses])


PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")


def test_a_proxys_placeholder_dns_answer_is_accepted_only_when_the_request_uses_that_proxy(monkeypatch):
    """A fake-IP DNS answers every public name from 198.18.0.0/15; the proxy resolves the real one."""
    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    resolves_to(monkeypatch, "198.18.0.93")
    # Without a proxy the request would really go to that address.
    with pytest.raises(ValueError, match="placeholder address of a local proxy"):
        public_url("https://arxiv.org/abs/1234.5678")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    public_url("https://arxiv.org/abs/1234.5678")
    resolves_to(monkeypatch, "198.18.0.29", "2606:4700:3033::ac43:d872")
    public_url("https://www.erdosproblems.com/1")
    # The proxy is configured for https only, and a bypassed host goes out directly.
    resolves_to(monkeypatch, "198.18.0.93")
    with pytest.raises(ValueError, match="placeholder"):
        public_url("http://arxiv.org/abs/1234.5678")
    monkeypatch.setenv("no_proxy", "arxiv.org")
    with pytest.raises(ValueError, match="placeholder"):
        public_url("https://arxiv.org/abs/1234.5678")


@pytest.mark.parametrize("answers", [("10.0.0.1",), ("198.18.0.93", "192.168.1.1"), ("127.0.0.1",),
                                     ("169.254.169.254",), ("198.18.0.93", "fd00::1")])
def test_a_proxy_never_excuses_a_private_answer_or_a_literal_address(monkeypatch, answers):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    resolves_to(monkeypatch, *answers)
    with pytest.raises(ValueError, match="Private/local"):
        public_url("https://example.org/")
    # A literal placeholder address is a destination, not a name the proxy will resolve.
    resolves_to(monkeypatch, "198.18.0.93")
    with pytest.raises(ValueError, match="Private/local"):
        public_url("https://198.18.0.93/")


@pytest.mark.parametrize("failure,reason", [
    (httpx.ConnectError("Offline through proxy.internal.example"), "ConnectError"),
    (httpx.ReadTimeout("No answer from proxy.internal.example"), "Source request timed out"),
    (httpx.HTTPStatusError("503 from proxy.internal.example", request=httpx.Request("GET", "https://example.org/"),
                           response=httpx.Response(503)), "Source returned HTTP 503"),
])
def test_network_failure_is_a_recorded_source_gap(store, monkeypatch, failure, reason):
    run = Orchestrator(store).create(pooled(Config()), workflow=Workflow.FIND)

    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(WebTools, "download", unavailable)
    collect_sources(store, run, [Citation(
        url="https://example.org/paper", role="ORIGINAL_STATEMENT", locator="Problem 1",
        excerpt="Is P(n) true?", explanation="The original statement.",
    )])
    [observation] = run.observations
    assert observation["tool"] == "source_snapshot"
    assert observation["result"]["status"] == "UNAVAILABLE"
    # A transport error can name a private proxy: the record keeps its kind, not its text.
    assert observation["result"]["reason"] == reason
    assert (store.run_dir(run.id) / observation["artifact"]).exists()
