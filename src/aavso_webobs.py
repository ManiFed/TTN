#!/usr/bin/env python3
"""WebObs 2.0 upload transport for AAVSO photometry.

AAVSO retired WebObs 1.0 on 2025-06-06.  The old form endpoint
(``www.aavso.org/apps/webobs/submit/``) now answers 403 from the WAF in front
of it, so every submission the node and the cloud made through it failed.
WebObs 2.0 (``apps.aavso.org/v2/data/submit/photometry/``) is an authenticated
web application.  Its documented API is read-only — ``GET`` and ``DELETE`` on
``/v2/api/observations/photometry/`` — so the only way to file an observation
programmatically is to drive the same multipart upload the browser does.

Nothing about that form is published, so no field name is hard-coded here.
The module fetches the submission page, finds the form that carries the file
input, and posts the Extended Format document back to that form's own action
with that form's own hidden fields (CSRF token and friends).  The preview page
that follows is confirmed the same way, through the form it renders.

Sign-in is Auth0.  Two routes are supported:

* ``aavso.session_cookie`` (or ``AAVSO_SESSION_COOKIE``) — the cookie string
  from a browser that is already signed in.  This is the durable route, and
  it is what the network uses.
* ``aavso.username`` / ``aavso.password`` — the login form is filled and
  submitted.  Auth0 can interpose a challenge this module cannot answer; that
  path fails closed with an explicit message rather than pretending to submit.

Config keys under ``aavso``::

    submit_url       submission page override (retired WebObs 1.0 URL uses SUBMIT_URL)
    session_cookie   "name=value; name2=value2" from a signed-in browser
    username         fallback sign-in username
    password         fallback sign-in password
    auto_confirm     confirm the preview page (default: true)
    timeout_seconds  per-request timeout (default: 60)

Public API::

    from src.aavso_webobs import submit
    result = submit(text, "batch.txt", aavso_cfg)
    result.status, result.accepted, result.rejected, result.message
"""

import logging
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

from src.shared_models import expand_env

logger = logging.getLogger("aavso_webobs")

# WebObs 2.0 photometry submission page.  The Auth0-protected page redirects
# to /v2/accounts/login/ when the session is missing or has expired.
SUBMIT_URL = "https://apps.aavso.org/v2/data/submit/photometry/"
_LEGACY_SUBMIT_HOSTS = {"aavso.org", "www.aavso.org"}
_LEGACY_SUBMIT_PATH = "/apps/webobs/submit"

# A response is a sign-in page when it came from one of these paths, or when it
# renders a password field and no file field.
_LOGIN_URL_MARKERS = ("/accounts/login", "/accounts/auth0", "/authorize")

# AAVSO's own wording on success: "Thanks! N observation(s) were uploaded
# successfully."  A count alone is not enough: the preview page says "Review N
# observations before submitting", and reading that as an acceptance would mark
# a batch submitted while nothing reached the archive.
_COUNT_RE = re.compile(r"(\d+)\s+observations?\b", re.IGNORECASE)
_SUCCESS_PHRASE_RE = re.compile(
    r"(uploaded successfully|submitted successfully|successfully uploaded|"
    r"successfully submitted|have been submitted|has been submitted|"
    r"were uploaded|were submitted|are now in the archive)",
    re.IGNORECASE,
)
_ERROR_RE = re.compile(r"\b(error|errors|reject|rejected|invalid|fail|failed)\b",
                       re.IGNORECASE)

_CONFIRM_LABEL_RE = re.compile(r"\b(submit|confirm|upload|preview)\b",
                               re.IGNORECASE)
_CANCEL_LABEL_RE = re.compile(r"\b(cancel|back|reset|clear|delete)\b",
                              re.IGNORECASE)

_USER_FIELD_RE = re.compile(r"^(username|user|email|login|logon)$", re.IGNORECASE)
_PASSWORD_FIELD_RE = re.compile(r"^(password|passwd|pass|pwd)$", re.IGNORECASE)

# Auth0's redirect dance is a handful of hops; more than this means a challenge
# page the module cannot answer.
_MAX_LOGIN_HOPS = 6


# ── Result ─────────────────────────────────────────────────────────────────────

@dataclass
class Result:
    """Outcome of one upload attempt."""

    status: str                      # "accepted" | "rejected" | "error"
    accepted: int = 0
    rejected: int = 0
    message: str = ""
    http_status: Optional[int] = None
    response_text: str = ""
    content_type: str = ""


# ── HTML form discovery ────────────────────────────────────────────────────────

@dataclass
class Form:
    """One <form> on a page: where it posts and what it carries."""

    action: str
    method: str = "post"
    fields: List[Tuple[str, str]] = field(default_factory=list)
    text_fields: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    has_file: bool = False
    file_field: Optional[str] = None
    has_password: bool = False

    def payload(self) -> List[Tuple[str, str]]:
        """The form's fields as requests-style (name, value) pairs."""
        return list(self.fields)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: List[Form] = []
        self._form: Optional[Form] = None
        self._button_text: Optional[List[str]] = None

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self._form = Form(
                action=a.get("action", ""),
                method=(a.get("method") or "post").lower(),
            )
            self.forms.append(self._form)
            return
        if self._form is None:
            return

        if tag == "input":
            itype = (a.get("type") or "text").lower()
            name = a.get("name")
            if itype == "file":
                self._form.has_file = True
                if name:
                    self._form.file_field = name
            elif itype == "password":
                self._form.has_password = True
                if name:
                    self._form.fields.append((name, ""))
                    self._form.text_fields.append(name)
            elif itype in ("submit", "image"):
                if name:
                    self._form.fields.append((name, a.get("value", "")))
                self._form.labels.append(a.get("value", ""))
            elif itype == "button":
                self._form.labels.append(a.get("value", ""))
            elif name:
                self._form.fields.append((name, a.get("value", "")))
                if itype in ("", "text", "email", "tel"):
                    self._form.text_fields.append(name)
        elif tag == "button":
            self._button_text = []
            if a.get("name"):
                self._form.fields.append((a["name"], a.get("value", "")))
        elif tag == "textarea" and a.get("name"):
            self._form.fields.append((a["name"], ""))

    def handle_data(self, data: str) -> None:
        if self._button_text is not None:
            self._button_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "button" and self._button_text is not None:
            if self._form is not None:
                self._form.labels.append(" ".join(self._button_text).strip())
            self._button_text = None
        elif tag == "form":
            self._form = None
            self._button_text = None


def parse_forms(html: str, base_url: str = "") -> List[Form]:
    """Every <form> in ``html``, with actions resolved against ``base_url``."""
    parser = _FormParser()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as exc:  # malformed markup must not abort a submission
        logger.warning("Could not fully parse a WebObs page: %s", exc)
    for form in parser.forms:
        form.action = urljoin(base_url or "", form.action) or base_url
    return parser.forms


def _find_upload_form(forms: Sequence[Form]) -> Optional[Form]:
    for form in forms:
        if form.has_file and form.file_field:
            return form
    return None


def _find_login_form(forms: Sequence[Form]) -> Optional[Form]:
    """The form that takes credentials, else the one that continues to Auth0."""
    for form in forms:
        if form.has_password:
            return form
    for form in forms:
        if form.fields and not form.has_file:
            return form
    return None


def _host(url: str) -> str:
    try:
        return urlsplit(url or "").netloc.lower()
    except ValueError:
        return ""


def _same_action(a: str, b: str) -> bool:
    try:
        return urlsplit(a).path.rstrip("/") == urlsplit(b).path.rstrip("/")
    except ValueError:
        return a == b


def _find_confirm_form(forms: Sequence[Form],
                       exclude_action: str = "") -> Optional[Form]:
    """The preview page's "submit these observations" form, if it has one."""
    for form in forms:
        if form.has_file or form.has_password or form.method != "post":
            continue
        if not form.fields:
            continue
        if exclude_action and _same_action(form.action, exclude_action):
            continue
        labels = " ".join(form.labels)
        if _CONFIRM_LABEL_RE.search(labels) and not _CANCEL_LABEL_RE.search(labels):
            return form
    return None


# ── Sign-in state ──────────────────────────────────────────────────────────────

def submission_url(aavso_cfg: dict) -> str:
    """Use WebObs 2.0 even if an existing config pins the retired AAVSO URL."""
    url = aavso_cfg.get("submit_url") or SUBMIT_URL
    parts = urlsplit(url)
    if (parts.scheme in ("http", "https") and parts.netloc.lower() in _LEGACY_SUBMIT_HOSTS
            and parts.path.rstrip("/") == _LEGACY_SUBMIT_PATH):
        return SUBMIT_URL
    return url


def build_session(aavso_cfg: dict = None):
    """A requests.Session carrying the configured WebObs cookie, if any.

    The shipped config carries ``session_cookie: ${AAVSO_SESSION_COOKIE}`` and
    is loaded without expanding every value, so the reference is resolved here.
    A cookie copied from a browser belongs to the WebObs application host only:
    the same session follows Auth0 redirects through other login hosts, and a
    cookie with no domain would be sent to all of them.  It is scoped to the
    submission host and marked HTTPS-only for the same reason.
    """
    import requests

    cfg = aavso_cfg or {}
    session = requests.Session()
    session.headers.update({
        "User-Agent": "The Telescope Net Node (AAVSO WebObs 2.0 uploader)",
        "Accept": "text/html,application/xhtml+xml",
    })
    cookie = str(expand_env(cfg.get("session_cookie")) or "").strip()
    host = _host(submission_url(cfg))
    for part in cookie.split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip():
            session.cookies.set(name.strip(), value.strip(),
                                domain=host or None, secure=bool(host))
    return session


def _needs_sign_in(resp) -> bool:
    url = (getattr(resp, "url", "") or "").lower()
    if any(marker in url for marker in _LOGIN_URL_MARKERS):
        return True
    forms = parse_forms(getattr(resp, "text", "") or "", getattr(resp, "url", "") or "")
    return any(f.has_password for f in forms) and not any(f.has_file for f in forms)


def _fill(fields: List[Tuple[str, str]], names: Sequence[str],
          value: str) -> List[Tuple[str, str]]:
    """Replace the field named like ``names``; append if the form lacks one."""
    for index, (name, _) in enumerate(fields):
        if name in names:
            fields[index] = (name, value)
            return fields
    if names:
        fields.append((names[0], value))
    return fields


def _username_fields(form: Form) -> List[str]:
    for name in form.text_fields:
        if _USER_FIELD_RE.match(name):
            return [name]
    for name in form.text_fields:
        if re.search(r"user|email|login", name, re.IGNORECASE):
            return [name]
    return form.text_fields[:1]


def _password_fields(form: Form) -> List[str]:
    for name in form.text_fields:
        if _PASSWORD_FIELD_RE.match(name):
            return [name]
    return [n for n in form.text_fields if _PASSWORD_FIELD_RE.match(n)] or ["password"]


def _referer(page) -> dict:
    """The Referer a browser would send when posting a form on ``page``.

    WebObs 2.0 answers 403 to any HTTPS form post without one (its CSRF
    check), which stopped every sign-in at the first button.
    """
    url = getattr(page, "url", "") or ""
    return {"Referer": url} if url else {}


def _sign_in(session, resp, username: str, password: str, timeout: float,
             app_url: str = SUBMIT_URL):
    """Walk the login pages, filling credentials where a form asks for them.

    Returns the page that got us back into the application, or None when the
    chain stopped somewhere this module cannot answer (Auth0 challenge, MFA).
    """
    password_sent = False
    for _ in range(_MAX_LOGIN_HOPS):
        forms = parse_forms(getattr(resp, "text", "") or "",
                            getattr(resp, "url", "") or "")
        if forms and not any(f.has_password for f in forms) and any(
                f.has_file for f in forms):
            return resp                      # already back on the app
        form = _find_login_form(forms)
        if form is None:
            return None                      # a page with no way forward

        if form.has_password and password_sent:
            return None          # refused; retrying could lock the account
        data = form.payload()
        if form.has_password:
            password_sent = True
            data = _fill(data, _username_fields(form), username)
            data = _fill(data, _password_fields(form), password)
        logger.info("AAVSO sign-in: POST %s", form.action)
        resp = session.post(form.action, data=data, timeout=timeout,
                            headers=_referer(resp), allow_redirects=True)
        # Only a page back on the application counts as signed in; an Auth0
        # host (challenge, MFA, consent) means the chain is not finished.
        if not _needs_sign_in(resp) and _host(getattr(resp, "url", "")) == _host(app_url):
            return resp
    return None


# ── Upload ─────────────────────────────────────────────────────────────────────

def _content_type(resp) -> str:
    try:
        return (getattr(resp, "headers", {}) or {}).get("Content-Type", "")[:120]
    except Exception:
        return ""


def _http_error(resp, stage: str) -> Optional[Result]:
    status = getattr(resp, "status_code", None)
    if status is not None and status >= 400:
        return Result(
            "error", message=f"WebObs 2.0 {stage}: HTTP {status}",
            http_status=status, response_text=getattr(resp, "text", "") or "",
            content_type=_content_type(resp),
        )
    return None


def _classify(resp) -> Result:
    """Read an upload response the conservative way: an explicit success or nothing."""
    if (error := _http_error(resp, "upload")) is not None:
        return error
    text = getattr(resp, "text", "") or ""
    status_code = getattr(resp, "status_code", None)
    match = _COUNT_RE.search(text)
    accepted = int(match.group(1)) if match else 0
    if accepted > 0 and _SUCCESS_PHRASE_RE.search(text):
        return Result("accepted", accepted=accepted,
                      message=f"accepted={accepted}",
                      http_status=status_code, response_text=text)

    # A preview that was never confirmed is the most likely way to get here:
    # it lists the observations without saying they were submitted.
    if _find_confirm_form(parse_forms(text, getattr(resp, "url", "") or "")):
        return Result(
            "error",
            message=("WebObs 2.0 returned its preview page and nothing was confirmed "
                     "(aavso.auto_confirm is off)"),
            http_status=status_code, response_text=text,
        )

    if _ERROR_RE.search(text):
        return Result("rejected", rejected=1, message="WebObs 2.0 reported errors",
                      http_status=status_code, response_text=text)

    # An HTTP 200 with no count is NOT a success: the apps.aavso.org stack
    # returns 200 challenge/preview pages that never reached the archive, and
    # counting those as accepted would mark the batch submitted while it was
    # lost.
    logger.warning("Unrecognised WebObs 2.0 response — treating as error. Raw: %.300s",
                   text)
    return Result("error", message="unrecognised WebObs 2.0 response (no success token)",
                  http_status=status_code, response_text=text)


def _open_submission_page(session, url: str, username: str, password: str,
                          timeout: float):
    """GET the submission page, signing in if asked. (page, None) or (None, Result)."""
    import requests

    logger.info("Opening WebObs 2.0 submission page: GET %s", url)
    try:
        page = session.get(url, timeout=timeout, allow_redirects=True)
    except requests.exceptions.Timeout:
        return None, Result("error", message=f"WebObs 2.0 GET timed out after {timeout:.0f} s")
    except requests.exceptions.ConnectionError as exc:
        return None, Result("error", message=f"connection error: {exc}")

    if _needs_sign_in(page):
        if not username or not password:
            return None, Result(
                "error",
                message=("not signed in to WebObs 2.0 — set aavso.session_cookie "
                         "(the cookie string from a signed-in browser) or "
                         "aavso.username/password"),
                http_status=getattr(page, "status_code", None),
                response_text=getattr(page, "text", "") or "",
            )
        page = _sign_in(session, page, username, password, timeout, url)
        if page is None or _needs_sign_in(page):
            return None, Result(
                "error",
                message=("WebObs 2.0 sign-in did not complete (Auth0 may require a "
                         "browser challenge) — set aavso.session_cookie from a "
                         "signed-in browser"),
                http_status=getattr(page, "status_code", None),
                response_text=getattr(page, "text", "") or "",
            )
        page = session.get(url, timeout=timeout, allow_redirects=True)

    if (error := _http_error(page, "submission page")) is not None:
        return None, error
    if _find_upload_form(parse_forms(getattr(page, "text", "") or "",
                                     getattr(page, "url", "") or url)) is None:
        return None, Result(
            "error",
            message=("could not find the WebObs 2.0 upload form on the submission "
                     "page (the page layout may have changed)"),
            http_status=getattr(page, "status_code", None),
            response_text=getattr(page, "text", "") or "",
        )
    return page, None


def check_access(aavso_cfg: dict = None, *, session=None) -> Result:
    """Sign in and find the upload form, without uploading anything.

    Status "ready" means a batch could be attempted now. It does not show that
    AAVSO would accept one. Never raises.
    """
    cfg = aavso_cfg or {}
    owns_session = session is None
    try:
        url = submission_url(cfg)
        session = session or build_session(cfg)
        page, failure = _open_submission_page(
            session, url,
            str(expand_env(cfg.get("username")) or "").strip(),
            str(expand_env(cfg.get("password")) or "").strip(),
            float(cfg.get("timeout_seconds") or 60))
        if failure is not None:
            return failure
        return Result("ready", message="signed in and found the upload form",
                      http_status=getattr(page, "status_code", None),
                      response_text=getattr(page, "text", "") or "")
    except Exception as exc:
        return Result("error", message=f"access check failed: {exc}")
    finally:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass


def submit(text: str, filename: str, aavso_cfg: dict = None, *,
           session=None, timeout: float = None) -> Result:
    """Upload one Extended Format document to WebObs 2.0.

    ``filename`` must end in .txt/.csv/.tsv — AAVSO rejects anything else.
    ``session`` is injectable for tests.  Never raises; a failure is a
    ``Result`` with status ``"error"``.
    """
    import requests

    cfg = aavso_cfg or {}
    timeout = float(timeout or cfg.get("timeout_seconds") or 60)
    auto_confirm = cfg.get("auto_confirm", True)
    username = str(expand_env(cfg.get("username")) or "").strip()
    password = str(expand_env(cfg.get("password")) or "").strip()

    owns_session = session is None
    try:
        url = submission_url(cfg)
        session = session or build_session(cfg)
        page, failure = _open_submission_page(session, url, username, password, timeout)
        if failure is not None:
            return failure
        form = _find_upload_form(parse_forms(getattr(page, "text", "") or "",
                                             getattr(page, "url", "") or url))

        logger.info("Uploading %d bytes to WebObs 2.0: POST %s", len(text), form.action)
        try:
            resp = session.post(
                form.action, data=form.payload(),
                files={form.file_field: (filename, text, "text/plain")},
                headers=_referer(page), timeout=timeout, allow_redirects=True,
            )
        except requests.exceptions.Timeout:
            return Result("error", message=f"WebObs 2.0 upload timed out after {timeout:.0f} s")
        except requests.exceptions.ConnectionError as exc:
            return Result("error", message=f"connection error: {exc}")

        if _needs_sign_in(resp):
            return Result(
                "error",
                message=("WebObs 2.0 session expired during the upload — refresh "
                         "aavso.session_cookie"),
                http_status=getattr(resp, "status_code", None),
                response_text=getattr(resp, "text", "") or "",
            )
        if (error := _http_error(resp, "upload")) is not None:
            return error

        if auto_confirm:
            confirm = _find_confirm_form(
                parse_forms(getattr(resp, "text", "") or "",
                            getattr(resp, "url", "") or form.action),
                exclude_action=form.action,
            )
            if confirm is not None:
                logger.info("Confirming WebObs 2.0 preview: POST %s", confirm.action)
                try:
                    resp = session.post(confirm.action, data=confirm.payload(),
                                        headers=_referer(resp), timeout=timeout,
                                        allow_redirects=True)
                except requests.exceptions.Timeout:
                    return Result("error",
                                  message=f"WebObs 2.0 confirm timed out after {timeout:.0f} s")
                except requests.exceptions.ConnectionError as exc:
                    return Result("error", message=f"connection error: {exc}")
                if _needs_sign_in(resp):
                    return Result(
                        "error",
                        message=("WebObs 2.0 session expired during confirmation — "
                                 "refresh aavso.session_cookie"),
                        http_status=getattr(resp, "status_code", None),
                        response_text=getattr(resp, "text", "") or "",
                    )
                if (error := _http_error(resp, "confirmation")) is not None:
                    return error

        result = _classify(resp)
        result.content_type = _content_type(resp)
        return result
    except Exception as exc:                      # never raise into the pipeline
        logger.error("WebObs 2.0 upload failed: %s", exc)
        return Result("error", message=f"upload failed: {exc}")
    finally:
        if owns_session and session is not None:
            try:
                session.close()
            except Exception:
                pass
