"""Sign this telescope computer in as a guest, using the node's own key.

Shared by the setup assistant and `connect_my_telescope`, so the two cannot
disagree about what "linked" means. The session token is saved by the client
and never returned to the caller.
"""

from __future__ import annotations

import requests

from .client import API_PREFIX, CLOUD_TIMEOUT, CloudClient

LINKED, OWNED, FAILED = "linked", "owned", "failed"


def link_guest(client: CloudClient, node_id: str, api_key: str, *,
               display_name: str = "", latitude=None, longitude=None,
               post=requests.post) -> tuple[str, str]:
    """Return (LINKED | OWNED | FAILED, plain-language detail)."""
    if not (node_id and api_key):
        return FAILED, ("This computer has not registered with the network yet. "
                        "Check the internet connection and try again.")
    body = {"display_name": display_name}
    if latitude is not None and longitude is not None:
        body.update(latitude=latitude, longitude=longitude)
    try:
        resp = post(f"{client.base}{API_PREFIX}/nodes/guest", json=body,
                    headers={"X-Node-Id": node_id, "X-Api-Key": api_key},
                    timeout=CLOUD_TIMEOUT)
    except requests.RequestException:
        return FAILED, "Could not reach The Telescope Net. Check the internet connection."
    if resp.status_code == 409:
        return OWNED, "This telescope already belongs to an account."
    if resp.status_code == 429:
        return FAILED, "Too many new accounts from this network. Try again in an hour."
    try:
        token = resp.json().get("token") if resp.ok else None
    except ValueError:
        token = None
    if not token:
        return FAILED, "The network could not set up this telescope. Try again shortly."
    client.set_token(token)
    return LINKED, "This telescope is linked. No password needed."
