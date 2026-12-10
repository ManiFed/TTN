"""The first-run setup assistant: one page, and the three endpoints it needs.

Everything a script can do is done elsewhere without being asked (the installer
registers Claude and installs the star catalog; the supervisor finds the
telescope). What is left for a person is shown here, one step at a time, and
the page watches the node so steps tick themselves off.

Everyday use is Claude. Once setup is finished the assistant deletes itself.
"""

from __future__ import annotations

import logging
from pathlib import Path

from flask import jsonify, request, send_from_directory

from telescope_mcp import session_store
from telescope_mcp.client import CloudClient
from telescope_mcp.guest_link import FAILED, OWNED, link_guest
from telescope_mcp import codex_config
from telescope_mcp.register_client import installed_clients

logger = logging.getLogger("setup_assistant")

UI_DIR = Path(__file__).resolve().parent / "setup_ui"


def _coordinates(config: dict) -> tuple[float, float]:
    obs = config.get("observatory") or {}
    try:
        return float(obs.get("latitude") or 0), float(obs.get("longitude") or 0)
    except (TypeError, ValueError):
        return 0.0, 0.0


def _valid_location(lat, lon) -> tuple[float, float] | None:
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return lat, lon


def _save_location(lat: float, lon: float) -> None:
    from src.config_patch import apply_config_patch
    where = {"latitude": lat, "longitude": lon}
    # Both: `safety.observer` takes precedence where it exists, so leaving an old
    # one behind would point the mount from the wrong place.
    apply_config_patch({"observatory": where, "safety": {"observer": dict(where)}})


def register(app, *, telescope_state, load_config, cloud, set_observer,
             client_factory=CloudClient, save_location=_save_location,
             link=link_guest) -> None:

    @app.route("/")
    @app.route("/setup")
    def setup_page():
        return send_from_directory(UI_DIR, "index.html")

    @app.route("/api/setup/status")
    def setup_status():
        lat, lon = _coordinates(load_config())
        try:
            claude = "claude" in " ".join(installed_clients()).lower()
        except Exception:
            claude = False
        try:
            chatgpt = bool(codex_config.present())
        except Exception:
            chatgpt = False
        client = client_factory()
        return jsonify({
            "telescope": telescope_state(),
            "location": {"latitude": lat or None, "longitude": lon or None},
            "linked": bool(session_store.load(expected_base=client.base)),
            "assistants": {"claude": claude, "chatgpt": chatgpt},
            # Kept for older pages: true when either assistant is here.
            "claude_installed": claude or chatgpt,
        })

    @app.route("/api/setup/link", methods=["POST"])
    def setup_link():
        body = request.get_json(silent=True) or {}
        where = _valid_location(body.get("latitude"), body.get("longitude"))
        if where is None:
            return jsonify({"ok": False,
                            "detail": "Enter the latitude and longitude where "
                                      "the telescope sits."}), 400
        lat, lon = where

        # Written locally first, and identically to the cloud: a cloud location
        # that differs from the local one looks like the node has moved, which
        # starts a horizon scan and slews the mount.
        save_location(lat, lon)
        set_observer(lat, lon)

        node = cloud()
        if node is None:
            return jsonify({"ok": False,
                            "detail": "The node software is still starting. "
                                      "Try again in a few seconds."}), 503
        node._config.setdefault("observatory", {}).update(latitude=lat, longitude=lon)
        node_id, api_key = node.credentials()
        if not (node_id and api_key):
            # A guest has no password to repair a lost key with, so running
            # setup is how such a computer gets going again.
            if not node.forget_lost_identity():
                return jsonify({"ok": False,
                                "detail": "Could not check this telescope's "
                                          "saved sign-in just now. Check the "
                                          "internet connection and try "
                                          "again."}), 503
            node._register_next_attempt = 0.0
            node._ensure_registered()
            node_id, api_key = node.credentials()

        status, detail = link(
            client_factory(), node_id, api_key,
            display_name=str(body.get("display_name") or "").strip()[:80],
            latitude=lat, longitude=lon)
        if status == FAILED:
            logger.warning("Setup could not link this node: %s", detail)
            return jsonify({"ok": False, "detail": detail}), 502
        if status == OWNED:
            detail = ("This telescope already has an account. Ask Claude to "
                      "sign you in after setup.")
        return jsonify({"ok": True, "owned": status == OWNED, "detail": detail})
