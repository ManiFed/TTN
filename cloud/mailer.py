"""
Email to members.

The member app (and with it push notifications) is retired, so a message
like "we couldn't reach your telescope last night -- here's the fix" had no
way to reach someone who does not open a chat every day. Email does.

Works with any SMTP provider, configured by environment variables:

    SMTP_HOST, SMTP_PORT (587 STARTTLS, or 465 implicit TLS),
    SMTP_USERNAME, SMTP_PASSWORD, MAIL_FROM

Unconfigured, nothing is sent and nothing breaks. Members opt out through
their notification preferences (members.notification_email). Guest accounts
have placeholder .invalid addresses and are never emailed.
"""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage

logger = logging.getLogger("cloud.mailer")

_TIMEOUT_S = 20

FOOTER = (
    "\n\n--\nThe Telescope Net\n"
    "You're getting this because your telescope is part of the network. "
    "To stop these emails, ask your AI assistant to turn off Telescope Net "
    "email notifications."
)


def _settings() -> dict:
    return {
        "host": os.environ.get("SMTP_HOST", "").strip(),
        "port": int(os.environ.get("SMTP_PORT", "587") or 587),
        "username": os.environ.get("SMTP_USERNAME", "").strip(),
        "password": os.environ.get("SMTP_PASSWORD", ""),
        "sender": os.environ.get("MAIL_FROM", "").strip(),
    }


def configured() -> bool:
    s = _settings()
    return bool(s["host"] and s["sender"])


def deliverable(address: str) -> bool:
    address = str(address or "").strip().lower()
    if "@" not in address or address.endswith(".invalid"):
        return False
    local, _, domain = address.rpartition("@")
    return bool(local) and "." in domain


def _deliver(msg: EmailMessage) -> None:
    s = _settings()
    try:
        if s["port"] == 465:
            server = smtplib.SMTP_SSL(s["host"], s["port"], timeout=_TIMEOUT_S,
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(s["host"], s["port"], timeout=_TIMEOUT_S)
            server.starttls(context=ssl.create_default_context())
        with server:
            if s["username"]:
                server.login(s["username"], s["password"])
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        logger.warning("Email to member failed: %s", type(exc).__name__)


def send(to: str, subject: str, body: str, *, wait: bool = False) -> bool:
    """Send one plain-text email. Returns True if it was handed off."""
    if not configured() or not deliverable(to):
        return False
    msg = EmailMessage()
    msg["From"] = _settings()["sender"]
    msg["To"] = to.strip()
    msg["Subject"] = subject[:200]
    msg.set_content(body.rstrip() + FOOTER)
    if wait:
        _deliver(msg)
    else:
        threading.Thread(target=_deliver, args=(msg,), daemon=True,
                         name="member-email").start()
    return True
