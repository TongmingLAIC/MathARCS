"""Local HTTP transport with packaged assets and a small JSON API."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, quote, urlsplit

from pydantic import Field, ValidationError

from matharcs.formalize.artifacts import read_formal_artifact
from matharcs.models import Model, validation_summary
from matharcs.providers.catalog import ModelCatalog
from matharcs.providers.pool import task_backends
from matharcs.web.account import AccountChangeRequest
from matharcs.web.jobs import BusyError
from matharcs.web.model_directory import codex_models
from matharcs.web.network import LocalAccess
from matharcs.web.pool import AgentConnections, subscription
from matharcs.web.service import ResumeRequest, StartRequest, workspace_key
from matharcs.web.settings import INSTANCE_PROTOCOL

SCRIPT, STYLE = "text/javascript; charset=utf-8", "text/css; charset=utf-8"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", STYLE),
    "/core.js": ("core.js", SCRIPT),
    "/i18n.js": ("i18n.js", SCRIPT),
    "/views.js": ("views.js", SCRIPT),
    "/run-view.js": ("run-view.js", SCRIPT),
    "/pool-view.js": ("pool-view.js", SCRIPT),
    "/agent-view.js": ("agent-view.js", SCRIPT),
    "/app.js": ("app.js", SCRIPT),
    "/mark.svg": ("mark.svg", "image/svg+xml"),
}
RUN_ROUTE = re.compile(r"/api/runs/(run-[a-f0-9]{12})(?:/(resume|stop|report|artifact|formal-source|organized|activity|solve-material|solve-message|solve-channel))?")
# A team seat's window: its turns, transcript and workspace files (read-only).
SEAT_ROUTE = re.compile(r"/api/runs/(run-[a-f0-9]{12})/seats(?:/([a-z0-9][a-z0-9_.-]{0,99})(?:/(events|files|messages))?)?")
AGENT_ROUTE = re.compile(r"/api/agents/([a-z][a-z0-9_-]{0,63})/account(?:/(login|switch|logout|cancel))?")
AGENT_TEST = re.compile(r"/api/agents/([a-z][a-z0-9_-]{0,63})/test")
AGENT_USAGE = re.compile(r"/api/agents/([a-z][a-z0-9_-]{0,63})/usage")


class SeatMessage(Model):
    text: str = Field(min_length=1, max_length=8000)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, service, port=8765, access=None):
        self.service = service
        self.access = access or LocalAccess()
        self.csrf_token = secrets.token_urlsafe(32)
        self.agents = AgentConnections(lambda: self.service)
        # The Codex catalog runs config.yaml backend's command in a login-free home.
        self.catalog = ModelCatalog(
            lambda: self.service.config(),
            lambda: codex_models(
                self.service.config().backend.codex_command, self.service.store.root,
                self.agents.excluded_env(),
            ),
        )
        self.mutation_lock = threading.RLock()
        super().__init__((self.access.bind, port), Handler)
        self.origins = {self.access.url(self.server_port, host) for host in self.access.hosts}
        self.hosts = {urlsplit(origin).netloc for origin in self.origins}
        if self.server_port == 80:
            self.hosts.update(f"{host}:80" for host in self.access.hosts)

    def ensure_ready(self, config, workflow):
        """Admit a new task: known model capabilities first, then each agent's own readiness."""
        for backend in task_backends(config, workflow):
            self.catalog.validate_selection(config.model_copy(update={"backend": backend}))
        return self.agents.ensure_ready(config, workflow)

    def server_close(self):
        try:
            self.agents.close()
        finally:
            super().server_close()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format, *args):
        # Requests may contain mathematical text. Keep routine local access logs quiet.
        pass

    def respond(self, status, body, content_type="application/json; charset=utf-8", **headers):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        ))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, mutating=False):
        if not self.server.access.accepts(self.client_address[0]):
            self.respond(403, {"error": "Only this computer and its Windows host are accepted"})
            return False
        if self.headers.get("Host") not in self.server.hosts:
            self.respond(403, {"error": "Unrecognized local server address"})
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in self.server.origins:
            self.respond(403, {"error": "Cross-origin requests are not accepted"})
            return False
        if mutating and not hmac.compare_digest(
            self.headers.get("X-MathARCS-Token", "").encode(), self.server.csrf_token.encode(),
        ):
            self.respond(403, {"error": "Reload the page to obtain a valid request token"})
            return False
        return True

    def guarded(self, operation):
        try:
            operation()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except BusyError as exc:
            self.respond(409, {"error": str(exc)})
        except ValidationError as exc:
            self.respond(400, {"error": validation_summary(exc, "request")})
        except (ValueError, OSError) as exc:
            self.respond(400, {"error": str(exc)})
        except Exception:
            self.respond(500, {"error": "Local server error; inspect the task state before retrying"})

    def do_GET(self):
        if self.allowed():
            self.guarded(self.get)

    def get(self):
        path = urlsplit(self.path).path
        if path in ASSETS:
            asset, content_type = ASSETS[path]
            data = files("matharcs.web").joinpath("static", asset).read_bytes()
            self.respond(200, data, content_type)
        elif path == "/api/instance":
            service = self.server.service
            self.respond(200, {
                "application": "MathARCS", "protocol": INSTANCE_PROTOCOL,
                "workspace_key": workspace_key(service.store.root, service.config_path),
                "access": self.server.access.identity(),
            })
        elif path == "/api/bootstrap":
            # The page compares the protocol with its own: a server left running by another
            # version still serves the current page files, which must not send it changes.
            self.respond(200, {**self.server.service.bootstrap(), "csrf_token": self.server.csrf_token,
                               "protocol": INSTANCE_PROTOCOL})
        elif path == "/api/agents":
            self.respond(200, {**self.server.agents.public(), "csrf_token": self.server.csrf_token})
        elif match := AGENT_ROUTE.fullmatch(path):
            identifier, action = match.groups()
            if action:
                self.respond(405, {"error": "Use POST for agent account actions"})
            else:
                self.respond(200, self.server.agents.operate(self.server.agents.backend(identifier)))
        elif AGENT_USAGE.fullmatch(path):
            self.respond(405, {"error": "Use POST: reading usage asks OpenAI"})
        elif path == "/api/models":
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if set(query) - {"provider", "refresh", "codex_auth", "codex_api_key_env"} or any(len(v) != 1 for v in query.values()):
                raise ValueError("Supply one provider and optional refresh=1")
            provider = query.get("provider", [None])[0]
            if provider is not None and (not provider or len(provider) > 100):
                raise ValueError("Invalid model provider ID")
            refresh = query.get("refresh", ["0"])[0]
            if refresh not in {"0", "1"}:
                raise ValueError("Use refresh=0 or refresh=1")
            self.respond(200, self.server.catalog.get(
                provider, refresh=refresh == "1",
                codex_auth=query.get("codex_auth", [None])[0],
                codex_api_key_env=query.get("codex_api_key_env", [None])[0],
            ))
        elif match := SEAT_ROUTE.fullmatch(path):
            self.seat_window(*match.groups())
        elif match := RUN_ROUTE.fullmatch(path):
            run_id, action = match.groups()
            if action is None:
                self.respond(200, self.server.service.detail(run_id))
            elif action == "activity":
                if urlsplit(self.path).query:
                    raise ValueError("Activity downloads do not accept query parameters")
                self.respond(200, self.server.service.activity_archive(run_id), "application/x-ndjson; charset=utf-8",
                             Content_Disposition=f'attachment; filename="{run_id}-activity.jsonl"')
            elif action == "report":
                self.server.service.store.load(run_id)
                report = self.server.service.text_artifact(run_id, "report.md", limit=10000000)
                if report["truncated"]:
                    raise ValueError("The record exceeds the browser download limit; use matharcs export")
                self.respond(
                    200, report["text"].encode(), "text/markdown; charset=utf-8",
                    Content_Disposition=f'attachment; filename="{run_id}.md"',
                )
            elif action == "organized":
                from matharcs.organize.downloads import read_report

                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if ("format" not in query or set(query) - {"format", "language"}
                        or any(len(values) != 1 for values in query.values())):
                    raise ValueError("Supply one format and optionally one language: zh or en")
                format = query["format"][0]
                language = query.get("language", [None])[0]
                data = read_report(self.server.service.store, run_id, format, language=language)
                extension, content_type = {
                    "pdf": ("pdf", "application/pdf"),
                    "markdown": ("md", "text/markdown; charset=utf-8"),
                    "bundle": ("zip", "application/zip"),
                    "public_bundle": ("zip", "application/zip"),
                }[format]
                suffix = f".{language}" if language is not None else ""
                if format == "public_bundle":
                    suffix = "-public-text"
                self.respond(200, data, content_type,
                             Content_Disposition=f'attachment; filename="{run_id}-manuscript{suffix}.{extension}"')
            elif action in {"solve-message", "solve-channel"}:
                from matharcs.solve.board import SolveBoard
                from matharcs.solve.bulletin.events import channels, rows

                service = self.server.service
                service.store.load(run_id)
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if set(query) != {"key"} or len(query["key"]) != 1:
                    raise ValueError("Supply one run-local key")
                board = SolveBoard(service.store, run_id)
                if action == "solve-message":
                    data = board.read(query["key"][0])
                else:
                    data = next((c for c in channels(rows(board)) if c["key"] == query["key"][0]), None)
                    if data is None:
                        raise ValueError("No such channel in this run")
                self.respond(200, data)
            elif action == "solve-material":
                from matharcs.solve.board import SolveBoard

                service = self.server.service
                service.store.load(run_id)
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if set(query) != {"sha256"} or len(query["sha256"]) != 1:
                    raise ValueError("Supply one published Solve material hash")
                self.respond(200, SolveBoard(service.store, run_id).material(query["sha256"][0]),
                             "text/plain; charset=utf-8",
                             Content_Disposition='attachment; filename="solve-material.txt"')
            elif action == "formal-source":
                # The exact frozen bytes the controller checked, from the checkpoint itself.
                run = self.server.service.store.load(run_id)
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if set(query) != {"candidate", "path"} or any(len(v) != 1 for v in query.values()):
                    raise ValueError("Supply one candidate and one source path")
                source = next((
                    item for candidate in run.candidates
                    if candidate.id == query["candidate"][0] and candidate.formal
                    for item in candidate.formal.files if item.path == query["path"][0]
                ), None)
                if source is None:
                    raise ValueError("No such submitted Lean source in this run")
                self.respond(
                    200, source.content.encode("utf-8"), "text/plain; charset=utf-8",
                    Content_Disposition="attachment; filename*=UTF-8''"
                    + quote(source.path.rsplit("/", 1)[-1], safe=""),
                )
            elif action == "artifact":
                service = self.server.service
                service.store.load(run_id)
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if set(query) != {"path"} or len(query["path"]) != 1 or not query["path"][0]:
                    raise ValueError("Supply exactly one proof artifact path")
                self.respond(
                    200, read_formal_artifact(service.store.run_dir(run_id), query["path"][0]),
                    "text/plain; charset=utf-8",
                    Content_Disposition=(
                        'attachment; filename="proof-source.txt"; filename*=UTF-8\'\''
                        + quote(query["path"][0].rsplit("/", 1)[-1], safe="")
                    ),
                )
            else:
                self.respond(405, {"error": "Use POST for task actions"})
        else:
            self.respond(404, {"error": "Not found"})

    def seat_window(self, run_id, seat, action):
        windows = self.server.service.windows
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        if any(len(values) != 1 for values in query.values()):
            raise ValueError("Repeat no query parameter")
        if action == "messages":
            self.respond(405, {"error": "Use POST to send a message"})
        elif action == "events":
            after, live = query.get("after", ["0"])[0], query.get("live", [None])[0]
            if (set(query) - {"turn", "after", "live"} or "turn" not in query
                    or not all(value.isdigit() and len(value) <= 15 for value in (after, live or "0"))):
                raise ValueError("Supply one turn and optional numeric cursors")
            self.respond(200, windows.events(run_id, seat, query["turn"][0], int(after),
                                             None if live is None else int(live)))
        elif action == "files":
            if set(query) - {"path"}:
                raise ValueError("Supply at most one workspace path")
            self.respond(200, windows.files(run_id, seat, query.get("path", [""])[0]))
        elif query:
            raise ValueError("This request takes no query parameters")
        else:
            self.respond(200, windows.seat(run_id, seat) if seat else windows.seats(run_id))

    def do_POST(self):
        if self.allowed(mutating=True):
            self.guarded(self.post)

    def post(self):
        if self.headers.get_content_type() != "application/json":
            self.respond(415, {"error": "Use application/json"})
            return
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("Chunked request bodies are not supported")
        length = int(self.headers.get("Content-Length", "-1"))
        if not 0 <= length <= 1_000_000:
            self.respond(413, {"error": "Request body must be at most 1 MB"})
            return
        data = json.loads(self.rfile.read(length))
        path = urlsplit(self.path).path
        if path == "/api/shutdown":
            service = self.server.service
            expected = workspace_key(service.store.root, service.config_path)
            if not isinstance(data, dict) or data != {"workspace_key": expected}:
                self.respond(409, {"error": "The UI workspace/configuration does not match"})
                return
            self.respond(202, {"status": "stopping"})
            # This handler runs on a request thread, outside serve_forever.
            # The startup finally block closes UI resources; detached workers
            # and their checkpoints are not part of this server's lifecycle.
            self.server.shutdown()
        elif path == "/api/runs":
            with self.server.mutation_lock:
                self.respond(202, self.server.service.start(
                    StartRequest.model_validate(data), ensure_ready=self.server.ensure_ready,
                ))
        elif path == "/api/agents":
            with self.server.mutation_lock:
                result = self.server.agents.save(data)
                # A new key variable name must be blanked in the catalog's process too.
                self.server.catalog.clear()
                self.respond(200, {**result, "csrf_token": self.server.csrf_token})
        elif match := AGENT_TEST.fullmatch(path):
            Model.model_validate(data)
            # One real request to the provider: slow, and it changes nothing here, so it
            # does not hold the mutation lock.
            self.respond(200, self.server.agents.test(match.group(1)))
        elif match := AGENT_USAGE.fullmatch(path):
            Model.model_validate(data)
            # Asks OpenAI for this login's usage, never a model: it changes nothing here, so it
            # does not hold the mutation lock.
            self.respond(200, self.server.agents.usage(match.group(1)))
        elif match := AGENT_ROUTE.fullmatch(path):
            identifier, action = match.groups()
            if not action:
                self.respond(405, {"error": "Specify an agent account action"})
                return
            if action in {"switch", "logout"}:
                AccountChangeRequest.model_validate(data)
            else:
                Model.model_validate(data)
            with self.server.mutation_lock:
                backend = self.server.agents.backend(identifier)
                # Only a ChatGPT login can be in use; any other agent is refused as having none.
                if action in {"switch", "logout"} and subscription(backend):
                    self.server.service.ensure_account_change_allowed(backend.codex_identity)
                # The catalog reads no login, so no account action changes it.
                self.respond(200, self.server.agents.operate(backend, action))
        elif (match := SEAT_ROUTE.fullmatch(path)) and match.group(3) == "messages":
            # Read by the run's own campaign; sending one changes no run state here.
            request = SeatMessage.model_validate(data)
            self.respond(202, self.server.service.windows.send(match.group(1), match.group(2), request.text))
        elif match := RUN_ROUTE.fullmatch(path):
            run_id, action = match.groups()
            if action == "resume":
                with self.server.mutation_lock:
                    self.respond(202, self.server.service.resume(
                        run_id, ResumeRequest.model_validate(data),
                        ensure_ready=self.server.agents.ensure_ready,
                    ))
            elif action == "stop":
                Model.model_validate(data)
                self.respond(202, self.server.service.stop(run_id))
            elif action == "organized":
                Model.model_validate(data)
                with self.server.mutation_lock:
                    self.respond(200, self.server.service.export_organized(run_id))
            else:
                self.respond(405, {"error": "Unsupported task action"})
        else:
            self.respond(404, {"error": "Not found"})


def serve(root, config_path=None, port=8765, open_browser=False, loopback_only=False, wsl_direct=False):
    from matharcs.web.startup import serve as start

    return start(root, config_path, port, open_browser, loopback_only, wsl_direct)
