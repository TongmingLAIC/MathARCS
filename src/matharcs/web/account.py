"""Account UI over official Codex RPC; credentials stay in Codex's own store."""

from __future__ import annotations

import json
import math
import queue
import subprocess
import threading
import time
from urllib.parse import urlsplit

from pydantic import StrictBool, field_validator

from matharcs.models import Model
from matharcs.providers.base import CodexCLIError, resolve_codex
from matharcs.providers.identity import CatalogIdentity, CodexIdentity
from matharcs.providers.network import NetworkConfigError


class AccountChangeRequest(Model):
    confirm_account_change: StrictBool

    @field_validator("confirm_account_change")
    @classmethod
    def acknowledged(cls, value):
        if not value:
            raise ValueError("Confirm this change to the MathARCS account")
        return value


class AccountError(ValueError):
    pass


class AccountRPCError(AccountError):
    """Codex answered a request with an error. Its text stays private (it can hold URLs,
    identifiers or credential details); only the JSON-RPC code is kept, to tell kinds apart."""

    def __init__(self, message, rpc_code=None):
        super().__init__(message)
        self.rpc_code = rpc_code


class AccountTimeoutError(AccountError):
    def __init__(self):
        super().__init__(
            "Codex account request timed out; sign-in status could not be confirmed. "
            "Check the network/proxy settings in the terminal running MathARCS, or configure "
            ".matharcs/network.json, then restart the server and refresh. "
            "A timeout does not by itself mean the account was signed out."
        )


class AccountRPC:
    """A private, bounded stdio connection, never a network RPC listener.

    ``catalog`` connects in the login-free model catalog home instead of a login namespace.
    """

    def __init__(self, command, root=None, profile=None, excluded_env=(), *, catalog=False):
        if catalog and profile is not None:
            raise ValueError("The model catalog is read without a login namespace")
        identity = (CatalogIdentity(root, excluded_env=excluded_env) if catalog
                    else CodexIdentity(root, profile=profile, excluded_env=excluded_env))
        environment = identity.environment()
        executable = resolve_codex(command, time.monotonic() + 10, env=environment)
        self.process = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://", "-c", 'model_provider="openai"',
             *identity.overrides()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", cwd=identity.home, env=environment,
        )
        self.messages = queue.Queue(maxsize=128)
        self.notifications = []
        self.sequence = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.call("initialize", {
                "clientInfo": {"name": "matharcs", "title": "MathARCS", "version": "0.1.0"},
                "capabilities": {},
            })
            self._send({"method": "initialized"})
        except Exception:
            self.close()
            raise

    def _read(self):
        try:
            while line := self.process.stdout.readline(65537):
                if len(line) > 65536:
                    break
                message = json.loads(line)
                if not isinstance(message, dict):
                    break
                self.messages.put_nowait(message)
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            try:
                self.messages.put_nowait(None)
            except queue.Full:
                pass

    def _send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def call(self, method, params=None, timeout=15):
        self.sequence += 1
        request_id = self.sequence
        self._send({"id": request_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AccountTimeoutError()
            try:
                message = self.messages.get(timeout=remaining)
            except queue.Empty:
                raise AccountTimeoutError() from None
            if message is None:
                raise AccountError("Codex account service stopped. Refresh to reconnect.")
            if message.get("id") == request_id:
                if "error" in message:
                    # Provider errors can contain URLs, identifiers or credential details.
                    details = message["error"] if isinstance(message["error"], dict) else {}
                    code = details.get("code")
                    raise AccountRPCError(
                        "Codex could not complete this account request. For device login, enable "
                        "device-code authentication in ChatGPT security settings and use a current "
                        "official Codex CLI. Retry from the MathARCS account panel.",
                        code if isinstance(code, int) and not isinstance(code, bool) else None,
                    )
                result = message.get("result")
                if not isinstance(result, dict):
                    raise AccountError("Unexpected Codex account response; update the official CLI.")
                return result
            if message.get("method") == "account/login/completed":
                params = message.get("params")
                if isinstance(params, dict):
                    self.notifications.append(params)
                    self.notifications = self.notifications[-8:]

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            self.reader.join(timeout=1)
            for pipe in (self.process.stdin, self.process.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass


def public_account(account):
    """What an Agent pool card shows. The page answers only this computer (and its Windows
    host under WSL), so the account's own address is shown in full; tokens stay in Codex."""
    if not isinstance(account, dict):
        return None
    kind = account.get("type")
    if kind not in {"chatgpt", "apiKey", "chatgptAuthTokens"}:
        kind = "other"
    email = account.get("email")
    if not (isinstance(email, str) and "@" in email and len(email) <= 254):
        email = None
    plan = account.get("planType")
    return {"type": kind, "email": email, "plan_type": plan[:50] if isinstance(plan, str) else None}


# The usage read asks OpenAI for the login's own record; no model request is made.
USAGE_PARAMS = {"excludeResetCreditDetails": True}
USAGE_TIMEOUT = 20
METHOD_NOT_FOUND = -32601
# Bounds past which a reported value is not believed (and could not be shown as a date).
MAX_WINDOW_MINUTES = 366 * 1440
MAX_RESET_AHEAD = 400 * 86400
MAX_SPARE_RESETS = 1000


def _text(value, limit):
    return value if isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() else None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:  # an integer too large for a float
        return None


def public_usage(result):
    """What a card shows of Codex's usage read (`account/rateLimits/read`): each metered limit's
    windows (share used, length, reset time), whether ordinary use is allowed now, and spare
    resets. Never the account ID or the provider's banner."""
    buckets = result.get("rateLimitsByLimitId")
    snapshots = [(key, snapshot) for key, snapshot in buckets.items()
                 if isinstance(snapshot, dict)] if isinstance(buckets, dict) else []
    if not snapshots:  # the single-bucket view, which older answers and empty maps leave
        snapshots = [(None, result.get("rateLimits"))]
    now = time.time()
    limits = []
    for key, snapshot in snapshots[:8]:
        if not isinstance(snapshot, dict):
            continue
        windows = []
        for name in ("primary", "secondary"):
            window = snapshot.get(name)
            used = _number(window.get("usedPercent")) if isinstance(window, dict) else None
            if used is None:
                continue
            minutes, resets = _number(window.get("windowDurationMins")), _number(window.get("resetsAt"))
            windows.append({
                "used_percent": round(min(100.0, max(0.0, float(used))), 1),
                "minutes": int(minutes) if minutes is not None and 0 < minutes <= MAX_WINDOW_MINUTES else None,
                "resets_at": int(resets) if resets is not None and 0 < resets <= now + MAX_RESET_AHEAD else None,
            })
        windows.sort(key=lambda window: (window["minutes"] is None, window["minutes"] or 0))
        credits = snapshot.get("credits") if isinstance(snapshot.get("credits"), dict) else {}
        limits.append({
            "id": _text(snapshot.get("limitId"), 64) or _text(key, 64),
            "name": _text(snapshot.get("limitName"), 100),
            "model": _text(snapshot.get("normalModelSlug"), 100),
            "windows": windows,
            "reached": _text(snapshot.get("rateLimitReachedType"), 64),
            "credits": _text(credits.get("balance"), 32) if credits.get("hasCredits") is True else None,
        })
    spare = result.get("rateLimitResetCredits")
    count = _number(spare.get("availableCount")) if isinstance(spare, dict) else None
    allowed = result.get("ordinaryUsageAllowed")
    return {
        "allowed": allowed if isinstance(allowed, bool) else None,
        "limits": limits,
        "resets_available": int(count) if count is not None and 0 <= count <= MAX_SPARE_RESETS else None,
    }


def usage_error(error):
    """A failed usage read, as (code, message): never the provider's own text."""
    if isinstance(error, (AccountTimeoutError, subprocess.TimeoutExpired)):
        return "USAGE_TIMEOUT", ("Reading usage timed out. Check the network/proxy settings in the "
                                 "terminal running MathARCS, then try again.")
    if isinstance(error, CodexCLIError):
        return error.code, str(error)
    if isinstance(error, NetworkConfigError):
        return "NETWORK_CONFIG_INVALID", str(error)
    if isinstance(error, AccountRPCError) and error.rpc_code == METHOD_NOT_FOUND:
        return "USAGE_UNSUPPORTED", "This Codex CLI cannot report usage; update the official CLI."
    return "USAGE_FAILED", "Codex could not read this account's usage. Try again later."


class CodexAccount:
    def __init__(self, command, root=None, rpc_factory=AccountRPC, profile=None, excluded_env=()):
        self.command = command
        self.root = root
        self.rpc_factory = rpc_factory
        self.profile = profile
        self.excluded_env = excluded_env
        self.rpc = None
        self.pending = None
        self.lock = threading.RLock()

    def _connect(self):
        if self.rpc is None:
            root = self.root() if callable(self.root) else self.root
            options = {"root": root}
            if self.profile is not None:
                options["profile"] = self.profile
            excluded = self.excluded_env() if callable(self.excluded_env) else self.excluded_env
            if excluded:
                options["excluded_env"] = excluded
            self.rpc = self.rpc_factory(self.command(), **options)

    def _status(self):
        self._connect()
        account = public_account(self.rpc.call("account/read", {"refreshToken": False}).get("account"))
        error = None
        for event in self.rpc.notifications:
            if self.pending and event.get("loginId") == self.pending["id"]:
                if event.get("success") is not True:
                    error = "Sign-in was not completed. You can try again."
                self.pending = None
        self.rpc.notifications.clear()
        if self.pending and time.monotonic() >= self.pending["deadline"]:
            self.rpc.call("account/login/cancel", {"loginId": self.pending["id"]})
            self.pending = None
            error = "Sign-in expired. Start a new sign-in."
        authenticated = bool(account and account["type"] in {"chatgpt", "chatgptAuthTokens"})
        if account is not None and self.pending:
            # Another client of this MathARCS profile may have signed in. Retire the code
            # before dropping it so it cannot later overwrite the newly connected account.
            self.rpc.call("account/login/cancel", {"loginId": self.pending["id"]})
            self.pending = None
        return {
            "available": True, "authenticated": authenticated, "account": account,
            "login": self.pending["public"] if self.pending else None, "error": error,
        }

    def _operate(self, operation, failure_message=None):
        with self.lock:
            try:
                return operation()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self._close()
                cli_error = isinstance(error, CodexCLIError) and not failure_message
                network_error = isinstance(error, NetworkConfigError) and not failure_message
                timed_out = isinstance(error, (AccountTimeoutError, subprocess.TimeoutExpired)) and not failure_message
                public_error = str(error) if cli_error or network_error else str(AccountTimeoutError()) if timed_out else None
                return {
                    "available": False, "authenticated": False, "account": None, "login": None,
                    "error_code": error.code if cli_error else "NETWORK_CONFIG_INVALID" if network_error else "ACCOUNT_TIMEOUT" if timed_out else None,
                    "error": failure_message or public_error or (
                        "Codex account access failed. Refresh to reconnect. If the problem "
                        "persists, check the Codex CLI installation and this workspace's "
                        "MathARCS account configuration."
                    ),
                }

    def status(self):
        return self._operate(self._status)

    def _usage(self):
        # A device sign-in in progress is the status poll's to finish: reading its completion
        # here would drop the message its card shows. It is not signed in yet anyway.
        if self.pending:
            return {"authenticated": False, "usage": None, "error": None, "error_code": None}
        status = self._status()
        if not status["authenticated"]:
            return {"authenticated": False, "usage": None, "error": None, "error_code": None}
        result = self.rpc.call("account/rateLimits/read", USAGE_PARAMS, timeout=USAGE_TIMEOUT)
        # The account it was read for: the page shows it only while that account is signed in.
        return {"authenticated": True, "account": status["account"],
                "usage": {**public_usage(result), "read_at": int(time.time())}, "error": None, "error_code": None}

    def usage(self):
        """This login's remaining Codex usage, as OpenAI reports it. Asked only when a person
        asks: it is a request to OpenAI, though not a model request, and spends no quota."""
        with self.lock:
            try:
                return self._usage()
            except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as error:
                self._close()
                code, message = usage_error(error)
                return {"authenticated": None, "usage": None, "error": message, "error_code": code}

    def _start(self):
        status = self._status()
        if status["account"] is not None or self.pending:
            return status
        result = self.rpc.call("account/login/start", {"type": "chatgptDeviceCode"})
        login_id = result.get("loginId")
        # Remember the ID before validating, so a malformed login can still be cancelled.
        if isinstance(login_id, str) and 0 < len(login_id) <= 200:
            self.pending = {"id": login_id, "deadline": time.monotonic() + 900, "public": None}
        url, code = result.get("verificationUrl"), result.get("userCode")
        if not isinstance(url, str) or len(url) > 2048:
            raise AccountError("Invalid official verification URL")
        parsed = urlsplit(url)
        if (not self.pending or result.get("type") != "chatgptDeviceCode"
                or parsed.scheme != "https" or parsed.hostname not in {"auth.openai.com", "chatgpt.com"}
                or parsed.username or parsed.password or parsed.port not in {None, 443}
                or not isinstance(code, str) or not 1 <= len(code) <= 64):
            raise AccountError("Invalid official device login response")
        self.pending["public"] = {"status": "pending", "url": url, "user_code": code}
        return {**status, "login": self.pending["public"], "error": None}

    def start(self):
        return self._operate(self._start)

    def _cancel_pending(self):
        if self.pending:
            self.rpc.call("account/login/cancel", {"loginId": self.pending["id"]})
            self.pending = None

    def _logout(self):
        self._connect()
        self._cancel_pending()
        self.rpc.call("account/logout")
        status = self._status()
        if status["account"] is not None:
            raise AccountError("Codex did not confirm sign-out; refresh the account status")
        return status

    def logout(self):
        return self._operate(self._logout, "Sign-out could not be confirmed. Refresh the account "
                             "status before retrying; the previous login may still be active.")

    def switch(self):
        def operation():
            # Repeated clicks/tabs while authorization is pending share that flow.
            if self.pending:
                return self._status()
            self._logout()
            try:
                return self._start()
            except (OSError, ValueError, subprocess.SubprocessError):
                # Sign-out already happened. Never imply that failed authorization
                # restored the old credentials, and never copy credentials to do so.
                try:
                    self._cancel_pending()
                    status = self._status()
                except (OSError, ValueError, subprocess.SubprocessError):
                    self._close()
                    status = {
                        "available": False, "authenticated": False, "account": None, "login": None,
                    }
                return {
                    **status,
                    "error": "The previous login was signed out, but new sign-in could not start. "
                    "Refresh and sign in again. Device login must be enabled in ChatGPT security "
                    "settings. Use the MathARCS account panel; local Codex login is separate.",
                }
        return self._operate(operation, "Account switching could not proceed because sign-out "
                             "was not confirmed. Refresh the account status before retrying.")

    def cancel(self):
        def operation():
            self._cancel_pending()
            return self._status()
        return self._operate(operation)

    def _close(self):
        rpc, pending = self.rpc, self.pending
        self.rpc = None
        self.pending = None
        if rpc:
            try:
                if pending:
                    rpc.call("account/login/cancel", {"loginId": pending["id"]}, timeout=2)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            finally:
                try:
                    rpc.close()
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass

    def close(self):
        with self.lock:
            self._close()

    def release_idle(self):
        """Release a status-only client without cancelling an active device login."""
        with self.lock:
            if self.pending is None:
                self._close()
