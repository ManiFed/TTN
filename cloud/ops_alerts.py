"""
Real-time alerts to whoever runs the network.

Until now the only operator signal was a once-a-day GitHub issue, so a node
that went dark at 11 p.m. was noticed the next afternoon at best. This posts
one line to a chat webhook the moment something needs a person.

Configure with the OPS_ALERT_WEBHOOK_URL environment variable (or
ops_alerts.webhook_url in config). The payload carries both "content"
(Discord) and "text" (Slack), so either kind of incoming webhook works.
Unconfigured, alerts only go to the log -- nothing breaks.

Sending is fire-and-forget on a daemon thread: an alert must never slow or
break the code path that raised it.
"""

from __future__ import annotations

import logging
import os
import threading

import requests

logger = logging.getLogger("cloud.ops_alerts")

_TIMEOUT_S = 10
#: Discord rejects content over 2000 characters.
_MAX_LEN = 1900


def webhook_url(config: dict | None = None) -> str:
    url = os.environ.get("OPS_ALERT_WEBHOOK_URL", "").strip()
    if not url and config:
        url = str((config.get("ops_alerts") or {}).get("webhook_url") or "").strip()
    return url if url.startswith("https://") else ""


def _post(url: str, text: str) -> None:
    try:
        resp = requests.post(url, json={"content": text, "text": text},
                             timeout=_TIMEOUT_S)
        if resp.status_code >= 300:
            logger.warning("Ops alert webhook returned %s", resp.status_code)
    except requests.RequestException as exc:
        logger.warning("Ops alert webhook failed: %s", type(exc).__name__)


def send(text: str, config: dict | None = None, *, wait: bool = False) -> bool:
    """Post one alert line. Returns True when a webhook was configured."""
    text = str(text or "").strip()[:_MAX_LEN]
    if not text:
        return False
    logger.warning("OPS ALERT: %s", text)
    url = webhook_url(config)
    if not url:
        return False
    if wait:
        _post(url, text)
    else:
        threading.Thread(target=_post, args=(url, text), daemon=True,
                         name="ops-alert").start()
    return True
