"""HTTP clients for the two backends the MCP tools sit on top of.

Mirrors app/lib/api/api_client.dart and app/lib/api/node_agent_client.dart so
that a tool and the equivalent screen in the Flutter app hit the same endpoint
with the same shape. Error text is normalised into ApiError, whose message is
what the model (and therefore the member) ends up reading — so it is written
for a person, not a stack trace.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlsplit, urlunsplit

import requests

from mcp.server.mcpserver.exceptions import ToolError

from . import session_store

#: Matches AppConfig._productionBase / apiPrefix in app/lib/config.dart.
DEFAULT_CLOUD_BASE = "https://api.thetelescope.net"
API_PREFIX = "/api/v1"

#: The node agent's local JSON API (src/dashboard.py binds 127.0.0.1:5173).
DEFAULT_AGENT_BASE = "http://127.0.0.1:5173"

#: Same 10s cap the app uses, so a dead API fails fast instead of hanging.
CLOUD_TIMEOUT = 10.0


class ApiError(ToolError):
    """A non-2xx response, carrying the server's own message where it gave one.

    Subclassing ToolError (rather than a plain RuntimeError) is what makes that
    message — rather than a generic "Error executing tool ..." — reach the model."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

    @property
    def unauthorized(self) -> bool:
        return self.status == 401


class CloudClient:
    """Member/admin client for cloud/server.py.

    The token is never returned by a tool: a bearer token in a chat
    transcript is a credential leak, so `sign_in_status` reports success and
    nothing else. After sign-in it is also written to a user-only file
    bound to this client's cloud origin (see session_store) so an MCP
    process restart does not silently log the member out.
    `TELESCOPE_MCP_TOKEN` still wins, and is not copied to disk.
    Shared HTTP mode must pass persist=False: one process, many clients.
    """

    def __init__(self, base: str | None = None, token: str | None = None, *,
                 persist: bool = True, session_path=None):
        self.base = (base or os.environ.get("TELESCOPE_MCP_CLOUD_BASE")
                     or DEFAULT_CLOUD_BASE).rstrip("/")
        self._persist = persist
        self._session_path = Path(session_path) if session_path else None
        env_token = os.environ.get("TELESCOPE_MCP_TOKEN") or None
        stored = None
        if persist and not token and not env_token:
            stored = session_store.load(self._session_path, expected_base=self.base)
        self._token = token or env_token or stored
        self._admin_key = os.environ.get("TELESCOPE_MCP_ADMIN_KEY") or None
        self._lock = threading.Lock()
        self._session = requests.Session()

    # ── auth state ────────────────────────────────────────────
    @property
    def authenticated(self) -> bool:
        if not self._token and self._persist:
            # The setup assistant may have signed this computer in after this
            # process started.
            self._token = session_store.load(self._session_path,
                                             expected_base=self.base)
        return bool(self._token)

    def signed_out_reason(self) -> str:
        """Plain words for why this client holds no session."""
        if not self._persist:
            return ("This shared connection keeps no saved sign-in; sign in "
                    "in this chat.")
        return session_store.missing_reason(self._session_path,
                                            expected_base=self.base)

    def set_token(self, token: str | None) -> None:
        with self._lock:
            self._token = token
            if not self._persist:
                return
            if token:
                session_store.save(token, self._session_path, cloud_base=self.base)
            else:
                session_store.clear(self._session_path)

    def _headers(self, admin: bool = False) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.authenticated:
            headers["Authorization"] = f"Bearer {self._token}"
        if admin and self._admin_key:
            headers["X-Admin-Key"] = self._admin_key
        return headers

    # ── transport ─────────────────────────────────────────────
    def _request(self, method: str, path: str, *,
                 params: Optional[dict] = None,
                 body: Optional[dict] = None,
                 admin: bool = False) -> dict:
        url = f"{self.base}{API_PREFIX}{path}"
        try:
            resp = self._session.request(
                method, url,
                params={k: v for k, v in (params or {}).items() if v is not None},
                data=json.dumps(body) if body is not None else None,
                headers=self._headers(admin=admin),
                timeout=CLOUD_TIMEOUT,
            )
        except requests.Timeout:
            raise ApiError(504, f"The cloud did not respond within {CLOUD_TIMEOUT:.0f}s.")
        except requests.RequestException as exc:
            raise ApiError(0, f"Could not reach the cloud API: {exc}")
        try:
            return _decode(resp, "The cloud API")
        except ApiError as exc:
            # Admin endpoints 401 for a missing/wrong X-Admin-Key even when
            # the member bearer is still valid. Only a non-admin 401 means
            # the session itself died.
            if exc.unauthorized and self._token and not admin:
                self.set_token(None)
                detail = (exc.message.rstrip(".") + ". "
                          if exc.message else "")
                raise ApiError(401, (
                    f"{detail}This chat lost its session. "
                    "Sign in again: connect_my_telescope does it for a "
                    "guest, sign_in for an email account."
                )) from exc
            raise

    def get(self, path: str, params: dict | None = None, admin: bool = False) -> dict:
        return self._request("GET", path, params=params, admin=admin)

    def post(self, path: str, body: dict | None = None, admin: bool = False) -> dict:
        return self._request("POST", path, body=body or {}, admin=admin)

    def put(self, path: str, body: dict | None = None, admin: bool = False) -> dict:
        return self._request("PUT", path, body=body or {}, admin=admin)

    def patch(self, path: str, body: dict | None = None, admin: bool = False) -> dict:
        return self._request("PATCH", path, body=body or {}, admin=admin)

    def delete(self, path: str, body: dict | None = None, admin: bool = False) -> dict:
        return self._request("DELETE", path, body=body, admin=admin)


#: Header the node agent's control lock reads (src/control_lock.py).
CLIENT_HEADER = "X-Telescope-Client"


def default_client_id() -> str:
    """This MCP server's name for the node's control lock.

    TELESCOPE_MCP_CLIENT_ID wins. Give every agent that shares a telescope its
    own fixed name ("grok", "claude"): a fixed name survives a restart of the
    MCP server, so the agent keeps the lock it held. Without one, the name is
    unique to this process, which still keeps two agents apart.
    """
    return (os.environ.get("TELESCOPE_MCP_CLIENT_ID") or "").strip() or f"mcp-{os.getpid()}"


class AgentClient:
    """Client for the node agent running on this computer.

    Unreachability is the common case, not an exception: the agent may still be
    starting, or busy on a slow endpoint. Those are reported as plain sentences
    a member can act on, the same way NodeAgentClient._guard does in the app.

    Every request names this client in X-Telescope-Client, so the node gives
    the scope to one agent at a time; a command refused because another agent
    holds the lock comes back as an ApiError (status 423) that names it.

    "Could not reach the node" is a claim about this process, not about the
    telescope. Issue #267 was a night where every slew failed with that
    sentence while reads answered and the node log showed nothing, so a
    transport failure now carries the OS-level reason, says whether
    /api/status answers on a fresh connection, and throws away the connection
    pool that just failed. A command the node refused is reported as a
    refusal, with the HTTP status and body, because that is a different fault
    with a different fix.
    """

    #: A read that proves the node software is listening. Always allowed.
    PROBE_PATH = "/api/status"

    def __init__(self, base: str | None = None, client_id: str | None = None):
        self.base = (base or os.environ.get("TELESCOPE_MCP_AGENT_BASE")
                     or DEFAULT_AGENT_BASE).rstrip("/")
        self.client_id = (client_id or default_client_id()).strip()
        self._session = self._new_session()

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers[CLIENT_HEADER] = self.client_id
        return session

    def _request(self, method: str, path: str, *, body: Optional[dict] = None,
                 params: Optional[dict] = None, timeout: float = 8.0) -> Any:
        url = f"{self.base}{path}"
        try:
            resp = self._session.request(
                method, url,
                params=params,
                data=json.dumps(body) if body is not None else None,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
            )
        except requests.Timeout:
            raise ApiError(504, (
                f"The node software on this computer did not answer within "
                f"{timeout:.0f}s ({path}). A long command such as a slew or an "
                f"exposure can still be running on the node — check "
                f"node_status before you send it again."
            ))
        except requests.RequestException as exc:
            raise ApiError(0, self._unreachable(path, exc))
        return _decode(resp, "The node software")

    def _unreachable(self, path: str, exc: Exception) -> str:
        """Say which side failed, and what to check, without guessing.

        A connection error only says this MCP process got no answer. It does
        not say whether the node is down, refused the connection, or took the
        command and lost the reply. A status read tells those apart, and it runs
        on a new connection, which also drops the pool entry that just failed.
        """
        answer = self._probe()
        safe_base = self._safe_base()
        reason = _reason(exc).replace(self.base, safe_base)
        if answer is None:
            state = (f"A read of {self.PROBE_PATH} on a new connection answers "
                     f"now, so the node is running; this command's own request "
                     f"failed before it was answered.")
        else:
            state = (f"A read of {self.PROBE_PATH} on a new connection also "
                     f"failed ({answer}), so this chat cannot confirm the node "
                     f"software is reachable.")
        return (f"Could not reach the node software at {safe_base} ({path}): "
                f"{reason}. {state} The command may still have arrived — "
                f"check node_status and where the telescope is pointing before "
                f"you send it again.")

    def _safe_base(self) -> str:
        """The node base URL without any userinfo, safe to show in errors.

        A malformed base (e.g. "http://[::1") makes urlsplit raise; that must
        not escape the caller's ApiError handling.
        """
        try:
            parsed = urlsplit(self.base)
            return urlunsplit((
                parsed.scheme,
                parsed.netloc.rsplit("@", 1)[-1],
                parsed.path,
                parsed.query,
                parsed.fragment,
            ))
        except ValueError:
            return "<invalid node URL>"

    # A failing diagnostic must not hold the command's outcome report open:
    # bound the probe's wall time and the bytes it reads, independently of
    # the socket inactivity timeout.
    PROBE_TIMEOUT_S = 5.0
    PROBE_MAX_BYTES = 4096

    def _probe(self) -> str | None:
        """Read PROBE_PATH on a fresh connection. None means the node answered.

        Only a 2xx counts as the node answering. Any other status might be a
        proxy or something else in between, and saying "the node is running"
        on the strength of a gateway's 502 would send the member to the wrong
        cause, which is the mistake this whole report exists to avoid.
        """
        prev = getattr(self, "_probe_worker", None)
        if prev is not None and prev.is_alive():
            # At most one unfinished diagnostic at a time: a stuck earlier
            # read must not pile up workers and connections.
            self._drop_session()
            return "an earlier status read is still unanswered"
        self._drop_session()
        # The whole diagnostic (connect, headers, body) runs on a worker with
        # a hard wall-clock deadline: a trickling body or an unexpected error
        # inside Requests must never hold or suppress the command's report.
        outcome: dict = {}

        def run() -> None:
            try:
                outcome["value"] = self._probe_once()
            except Exception as exc:  # noqa: BLE001 -- diagnostic only
                outcome["value"] = (f"the status read itself failed "
                                    f"({type(exc).__name__})")

        worker = threading.Thread(target=run, daemon=True,
                                  name="mcp-status-probe")
        self._probe_worker = worker
        worker.start()
        worker.join(self.PROBE_TIMEOUT_S + 0.5)
        if worker.is_alive():
            # Abandon the stuck read: close its pool and start a clean one so
            # later calls do not share it.
            self._drop_session()
            return f"no complete answer within {self.PROBE_TIMEOUT_S:.0f}s"
        return outcome.get("value", "the status read returned nothing")

    def _probe_once(self) -> str | None:
        """One status read on the current (fresh) pool; see _probe."""
        deadline = time.monotonic() + self.PROBE_TIMEOUT_S
        try:
            # The fresh pool from _drop_session, but with CLIENT_HEADER
            # removed (a None header value drops it) so a diagnostic read
            # cannot refresh the caller's control lease.
            resp = self._session.get(
                f"{self.base}{self.PROBE_PATH}",
                headers={CLIENT_HEADER: None},
                timeout=self.PROBE_TIMEOUT_S, stream=True,
                # A redirect body would be buffered before the byte cap
                # applies; a redirect is not the node answering anyway.
                allow_redirects=False)
        except requests.Timeout:
            return f"no answer within {self.PROBE_TIMEOUT_S:.0f}s"
        except requests.RequestException as exc:
            return _reason(exc).replace(self.base, self._safe_base())
        try:
            if 200 <= resp.status_code < 300:
                return None
            body = self._bounded_text(resp, deadline)
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        reason = ""
        try:
            reason = str(json.loads(body or "{}").get("error") or "")
        except Exception:  # noqa: BLE001 -- incl. RecursionError on deep JSON
            # The diagnostic must never suppress the command-outcome warning.
            reason = " ".join((body or "").split())[:120]
        detail = f": {reason[:200]}" if reason else ""
        return f"HTTP {resp.status_code}{detail}"

    def _bounded_text(self, resp, deadline: float) -> str:
        """At most PROBE_MAX_BYTES of a streamed body, read before deadline."""
        iter_content = getattr(resp, "iter_content", None)
        if not callable(iter_content):
            return (getattr(resp, "text", "") or "")[: self.PROBE_MAX_BYTES]
        chunks: list[bytes] = []
        size = 0
        try:
            for chunk in iter_content(chunk_size=1024):
                if chunk:
                    chunks.append(chunk)
                    size += len(chunk)
                if size >= self.PROBE_MAX_BYTES or time.monotonic() >= deadline:
                    break
        except requests.RequestException:
            pass
        return b"".join(chunks)[: self.PROBE_MAX_BYTES].decode(
            "utf-8", errors="replace")

    def _drop_session(self) -> None:
        """Close the pool that just failed, so the next call starts clean."""
        try:
            self._session.close()
        except Exception:
            pass
        self._session = self._new_session()

    def get(self, path: str, params: dict | None = None, timeout: float = 8.0) -> Any:
        return self._request("GET", path, params=params, timeout=timeout)

    def post(self, path: str, body: dict | None = None, timeout: float = 15.0) -> Any:
        return self._request("POST", path, body=body or {}, timeout=timeout)

    def delete(self, path: str, body: dict | None = None, timeout: float = 15.0) -> Any:
        return self._request("DELETE", path, body=body, timeout=timeout)

    def get_bytes(self, path: str, timeout: float = 20.0) -> tuple[bytes, str]:
        """Fetch a binary body (an image) rather than JSON.

        The image endpoints return raw PNG, and a 404 carries a JSON reason --
        "no stacked preview available yet" is a normal state early in a night,
        not a fault, so it is surfaced as a readable message.
        """
        url = f"{self.base}{path}"
        try:
            resp = self._session.get(url, timeout=timeout)
        except requests.Timeout:
            raise ApiError(504, f"The node did not send the image in time ({path}).")
        except requests.RequestException as exc:
            # Same transport, same report as every other tool: an image read
            # and a slew must not fail with two different stories (#267).
            raise ApiError(0, self._unreachable(path, exc))
        if resp.status_code == 404:
            reason = "Not available yet."
            try:
                reason = json.loads(resp.text).get("error") or reason
            except (ValueError, AttributeError):
                reason = " ".join((resp.text or "").split())[:200] or reason
            raise ApiError(404, reason)
        if not (200 <= resp.status_code < 300):
            try:
                _decode(resp, "The node software")
            except ApiError as exc:
                message = exc.message.replace(
                    "refused the request", "refused the image request", 1)
                raise ApiError(exc.status, message) from exc
        return resp.content, resp.headers.get("Content-Type", "image/png")


def _reason(exc: BaseException) -> str:
    """The innermost reason a request failed, without urllib3's object addresses.

    requests wraps the useful line several layers down, e.g.
    ConnectionError(MaxRetryError(NewConnectionError("Failed to establish a
    new connection: [Errno 61] Connection refused"))). Read that sentence, not
    the wrapper, because it is the one that says which side said no.
    """
    cause = exc
    for _ in range(6):
        nested = getattr(cause, "reason", None)
        if not isinstance(nested, BaseException):
            first = cause.args[0] if cause.args else None
            nested = first if isinstance(first, BaseException) else None
        if nested is None or nested is cause:
            break
        cause = nested
    text = " ".join(str(cause).split()) or cause.__class__.__name__
    return text


def _decode(resp, peer: str = "The server") -> Any:
    """Turn a response into JSON, or into an ApiError carrying a readable reason.

    A refusal keeps the HTTP status and the body the far end sent, because
    that text is what says who said no and why. Dropping it, as this did
    before issue #267, left "Request failed" and no evidence.
    """
    text = resp.text or ""
    try:
        payload = json.loads(text) if text.strip() else {}
    except (ValueError, RecursionError):
        if 200 <= resp.status_code < 300:
            raise ApiError(resp.status_code, "Unexpected response from server.")
        payload = {}
    if not (200 <= resp.status_code < 300):
        reason = ""
        if isinstance(payload, dict):
            reason = str(payload.get("error") or "")
        if not reason:
            # A proxy error page, or a traceback the node did not wrap: keep
            # the first line or so rather than replacing it with the status.
            reason = " ".join(text.split())[:200]
        detail = f": {reason}" if reason else "."
        raise ApiError(resp.status_code,
                       f"{peer} refused the request "
                       f"(HTTP {resp.status_code}){detail}")
    return payload


def encode_path(value: str) -> str:
    """Percent-encode one path segment, matching Uri.encodeComponent in the app."""
    return quote(str(value), safe="")
