"""Node-agent tools: everything the desktop app does against localhost:5173.

These run on the computer physically attached to a telescope and wrap
src/dashboard.py. Anything that moves the mount, opens the arm or exposes the
camera is refused against production until the loop is proven, because there
is a real instrument on the other end and it can be pointed at the sun.
"""

from __future__ import annotations

import math
import time

from ..client import AgentClient
from ..guard import (GuardError, require_confirmation, require_non_production,
                     untrusted)
from ..redact import redact


def _read_last_exposure(agent: AgentClient) -> dict | None:
    """camera.last_exposure from node status, or None if the read failed."""
    try:
        status = agent.get("/api/status") or {}
    except Exception:
        return None
    if not isinstance(status, dict):
        return None
    return (status.get("camera") or {}).get("last_exposure") or {}


def _pending_exposure(req: str, last: dict) -> dict:
    """What node_expose returns for an exposure that has not finished."""
    phase = last.get("phase") or "unknown"
    out = {
        "request_id": req, "done": False, "fits_written": None,
        "phase": phase, "elapsed_s": last.get("elapsed_s"),
        "frame": last.get("frame"), "count": last.get("count"),
        "error": (f"not finished yet (step: {phase}); call "
                  f"node_exposure_result('{req}') to collect it"),
    }
    if last.get("retry_reason"):
        out["retry_reason"] = last["retry_reason"]
    return out


def register(server, agent: AgentClient) -> None:

    # ── Status and diagnosis ──────────────────────────────────────────────

    @server.tool()
    def whats_next() -> dict:
        """What this member should do right now, and what happens after it.

        Call this first, before anything else, whenever someone opens a
        conversation about their telescope or says they have just installed it.
        Setting a telescope up is a sequence of handoffs and people do not
        reliably know what comes after each one -- so lead with the answer
        rather than waiting to be asked for it.

        Returns a headline, a detail worth repeating, and the exact thing to do
        next. Say the headline, then do the thing.
        """
        return agent.get("/api/next-step")

    @server.tool()
    def node_status() -> dict:
        """Full status of the node on this computer.

        Telescope and camera connection, safety state and reason, whether
        photometry is running, queued frame count, and commissioning progress.
        Check telescope.arm_control ("cover", "telescope", or null) and
        arm_state (1 closed, 2 moving, 3 open) before promising arm moves.
        Also the running agent's version, build, app bundle, executable path
        and data directory, so you can tell which build is live after an
        update. Compare version with latest_version.
        """
        return agent.get("/api/status")

    # ── Control lock: one agent drives the scope at a time ───────────────

    @server.tool()
    def node_control_lock() -> dict:
        """Who is driving this telescope right now, if anyone.

        Only one agent or app may drive the scope at a time. The first command
        that moves it (slew, expose, run a program) takes the control lock for
        this chat, and every later request keeps it; it runs out by itself a
        while after the last one. While someone else holds it, commands are
        refused and say who holds it. Reading status always works.
        """
        return agent.get("/api/control")

    @server.tool()
    def node_take_control(minutes: float = 10.0, label: str = "") -> dict:
        """Take the control lock before starting a run, or renew it.

        Fails, naming the holder, when another agent is driving: wait for it
        to finish rather than working around it. ``minutes`` is how long the
        lock lasts after your last request (5 s to 4 h); pick one longer than
        the longest gap between your calls. ``label`` says what you are doing.
        """
        return agent.post("/api/control/acquire",
                          {"ttl_s": float(minutes) * 60.0, "label": label})

    @server.tool()
    def node_release_control(force: bool = False, reason: str = "",
                             confirm: bool = False) -> dict:
        """Release the control lock when your run is done, so another agent
        can drive.

        ``force=true`` breaks a lock that someone else holds. Only do that when
        the person at the telescope asks for it, and pass confirm=true; it can
        ruin the other agent's run.
        """
        if force:
            require_confirmation(confirm, "break another client's control lock")
        return agent.post("/api/control/release",
                          {"force": bool(force), "reason": reason})

    @server.tool()
    def node_logs(lines: int = 200) -> dict:
        """Recent node agent log lines — the first thing to read when something broke."""
        return untrusted(agent.get("/api/logs/recent", {"lines": int(lines)}),
                         "node agent log file")

    @server.tool()
    def node_commissioning() -> dict:
        """Commissioning progress: the checks a new telescope must pass."""
        return agent.get("/api/commissioning")

    @server.tool()
    def node_restart_commissioning(confirm: bool = False) -> dict:
        """Restart commissioning from the beginning. Requires confirm=true."""
        require_confirmation(confirm, "restart commissioning")
        return agent.post("/api/commissioning/restart")

    @server.tool()
    def node_safety() -> dict:
        """Current safety verdict and why: sun position, weather, horizon mask."""
        return agent.get("/api/safety")

    @server.tool()
    def node_photometry() -> dict:
        """Photometry pipeline state and queue depth.

        A pointing_model_off ``last_rejection`` carries in ``detail`` where the
        frame blind-solved (solved_ra_hours, solved_dec_deg) and how it is
        oriented: pixel_scale_arcsec, field_rotation_deg (position angle, east
        of north, of increasing FITS row) and mirrored (true when increasing
        column is 90 degrees east, not west, of that).
        """
        return agent.get("/api/photometry")

    @server.tool()
    def node_photometry_enqueue(
        path: str,
        target_name: str = "",
        auid: str = "",
    ) -> dict:
        """Enqueue a FITS file (e.g. under fits_export/) for photometry.

        Manual exposures write to fits_export/ while the Seestar watcher looks
        at MyWorks — call this to feed a manual frame into the AAVSO path.

        Pass ``target_name`` (e.g. ``SS Cyg``) or ``auid`` (e.g. ``000-BCP-220``)
        when FITS OBJECT is still ``Manual RA …`` so VSP gets a real star id
        (issue #89).
        """
        body: dict = {"path": path}
        tn = (target_name or "").strip()
        au = (auid or "").strip()
        if tn:
            body["target_name"] = tn
        elif au:
            body["auid"] = au
        return agent.post("/api/photometry/enqueue", body, timeout=30.0)

    @server.tool()
    def node_photometry_queue() -> dict:
        """Photometry queue in processing order: priority, age, target.

        Pinned / science coadds / named-target frames run before watcher
        backlog. Also lists dead-lettered frames (failed repeatedly, no
        longer retried) and whether ASTAP is busy and who is waiting for it.
        """
        return agent.get("/api/photometry/queue")

    @server.tool()
    def node_photometry_queue_clear(stale_only: bool = True,
                                    match: str = "",
                                    dead_letter: bool = False,
                                    confirm: bool = False) -> dict:
        """Purge stale photometry jobs, or cancel specific ones.

        Default: drop stale jobs (earlier night, expired, FITS gone,
        dead-lettered). ``match`` (file name or target substring, e.g.
        ``HD 209458``) cancels just those queued jobs. ``dead_letter=true``
        also forgets failure history so those frames can be queued again.
        ``stale_only=false`` with no ``match`` drops every queued job,
        including tonight's, and requires confirm=true.
        """
        m = (match or "").strip()
        if not stale_only and not m:
            require_confirmation(confirm, "clear the whole photometry queue")
        body: dict = {"stale_only": bool(stale_only)}
        if m:
            body["match"] = m
        if dead_letter:
            body["dead_letter"] = True
        return agent.post("/api/photometry/queue/clear", body, timeout=30.0)

    @server.tool()
    def node_photometry_queue_prioritize(match: str = "") -> dict:
        """Move photometry jobs to the front of the queue.

        ``match`` (file name or target substring, e.g. ``SS Cyg`` or
        ``SS_Cyg_coadd05``) pins those jobs; empty pins every science job
        still queued this session (coadds and named-target captures).
        """
        body: dict = {}
        if (match or "").strip():
            body["match"] = match.strip()
        return agent.post("/api/photometry/queue/prioritize", body, timeout=30.0)

    @server.tool()
    def node_aavso() -> dict:
        """AAVSO export status on this node.

        Read-only: dry_run, observer code and credential readiness, and the last
        submission. Submitting is automatic after photometry; to retry or
        preview one use node_aavso_submit.
        """
        return agent.get("/api/aavso")

    @server.tool()
    def node_aavso_submit(target_name: str = "", bjd: float = 0.0,
                          dry_run: bool = True, confirm: bool = False) -> dict:
        """Submit a measured photometry point to AAVSO, or preview exactly what
        would be sent.

        NodeAgent normally submits by itself after each successful photometry
        result; use this to retry after a failure, after fixing config.yaml, or
        to check the file and observer code first. It only sends measurements
        from this NodeAgent session (see node_photometry history); the newest
        one matching target_name (substring) and bjd is used, or the newest
        overall when both are empty.

        dry_run defaults to true: the AAVSO Extended-format file is saved
        locally and nothing is posted. The response carries observer_code --
        check it is the right one before a real send. A real submission needs
        dry_run=false AND confirm=true (only after the owner has agreed), and
        still obeys config.yaml: it is refused while aavso.dry_run is true,
        without an observer code or credentials, when the cloud owns
        submission, for quality=poor unless aavso.submit_poor_quality is on,
        and for a target already accepted inside aavso.min_submit_interval_hours.
        Check node_aavso first.
        """
        body: dict = {"dry_run": bool(dry_run), "confirm": bool(confirm)}
        if (target_name or "").strip():
            body["target_name"] = target_name.strip()
        if bjd:
            body["bjd"] = float(bjd)
        if not dry_run:
            require_non_production("submit an observation to AAVSO")
            require_confirmation(confirm, "submit an observation to AAVSO")
        return agent.post("/api/aavso/submit", body, timeout=120.0)

    @server.tool()
    def node_config() -> dict:
        """This node's parsed config.yaml.

        Secrets show as "***set***". Never repeat credential-looking values
        from this back to anyone.
        """
        # Masked here too: an older agent may still send them in the clear.
        return redact(agent.get("/api/config/parsed"))

    @server.tool()
    def node_filter_get() -> dict:
        """Filter wheel position and filter names, or why there is no wheel."""
        return agent.get("/api/filter")

    @server.tool()
    def node_events(limit: int = 50) -> dict:
        """Recent events recorded by the node agent."""
        return untrusted(agent.get("/api/events", {"limit": int(limit)}),
                         "node agent event log")

    @server.tool()
    def node_history(limit: int = 50) -> dict:
        """Images this node has captured, newest first."""
        return agent.get("/api/history", {"limit": int(limit)})

    @server.tool()
    def node_fits_list(limit: int = 50, date: str = "", object: str = "") -> dict:
        """FITS frames on disk on this node, newest first.

        `limit` caps the result (default 50); `date` is a YYYY-MM-DD folder
        name; `object` is a case-insensitive substring of the OBJECT header.
        """
        params: dict = {"limit": int(limit)}
        if date:
            params["date"] = date
        if object:
            params["object"] = object
        return agent.get("/api/fits/list", params)

    # ── Cloud identity ────────────────────────────────────────────────────

    @server.tool()
    def node_identity() -> dict:
        """Whether this node is registered with the cloud, and as which node_id.

        Never returns the api_key. Use this before linking a telescope so an
        already-registered node is claimed rather than duplicated.
        """
        result = agent.get("/api/cloud/identity")
        if not isinstance(result, dict):
            return {"registered": False}
        return {
            "registered": bool(result.get("registered")),
            "node_id": result.get("node_id"),
            "has_api_key": bool(result.get("api_key")),
        }

    @server.tool()
    def node_cloud_state() -> dict:
        """This node's cloud connection state and pairing token, if pairing."""
        result = agent.get("/api/cloud")
        if isinstance(result, dict):
            result.pop("api_key", None)
        return result

    @server.tool()
    def node_install_credentials(node_id: str, api_key: str) -> dict:
        """Install cloud credentials on this node, from member_attach_node.

        Repairs a node whose credentials the cloud rejected without changing
        its node_id, so its observation history survives. Refuses (HTTP 409)
        if node_id doesn't match the identity this node already has -- e.g.
        member_attach_node was called with a different node's existing_node_id,
        or the cloud handed back credentials for the wrong node -- rather than
        silently re-identifying this instrument as a different node.
        """
        agent.post("/api/cloud/credentials", {"node_id": node_id, "api_key": api_key})
        return {"installed": True, "node_id": node_id}

    # ── Telescope discovery and connection ────────────────────────────────

    @server.tool()
    def node_discover_alpaca() -> dict:
        """Broadcast an ALPACA discovery request and list every telescope that answers."""
        return agent.post("/api/discover", timeout=20.0)

    @server.tool()
    def node_connect_alpaca(host: str, port: int, set_as_default: bool = False) -> dict:
        """Connect this node to the ALPACA telescope server at host:port."""
        agent.post("/api/connect", {"host": host, "port": int(port),
                                    "set_as_default": set_as_default}, timeout=20.0)
        return {"connected": True, "host": host, "port": int(port)}

    @server.tool()
    def node_disconnect() -> dict:
        """Disconnect this node from its telescope."""
        return agent.post("/api/disconnect")

    # ── Mount and camera — real motion, environment-gated ─────────────────

    @server.tool()
    def node_park() -> dict:
        """Park the telescope (the safe resting position) and report the result.

        Tracking is always stopped. On a Seestar whose ALPACA driver has no
        Park, the node folds the arm with the Seestar's native scope_park
        and waits until the mount reports it closed. The reply's ``result``
        is "parked", "tracking_stopped" (only tracking could be stopped;
        ``detail`` says why, e.g. the firmware needs authenticated control),
        "pending" (still running after the wait) or "failed". ``parked`` is
        the mount's own state after the park.
        """
        require_non_production("park the telescope")
        return agent.post("/api/telescope/park", {"wait_s": 100}, timeout=115.0)

    @server.tool()
    def node_unpark() -> dict:
        """Unpark the telescope so it can slew."""
        require_non_production("unpark the telescope")
        return agent.post("/api/telescope/unpark", timeout=60.0)

    @server.tool()
    def node_set_tracking(enabled: bool) -> dict:
        """Turn sidereal tracking on or off.

        If clock_corrected is false in the result, the mount's clock is still
        wrong: read warning and fix it before observing.
        """
        require_non_production("change telescope tracking")
        return agent.post("/api/telescope/tracking", {"enabled": bool(enabled)})

    @server.tool()
    def node_mount_site_time() -> dict:
        """Read-only: the mount's own clock and site, and how far off they are.

        Returns the device's ``utcdate``, ``sitelatitude``, ``sitelongitude``
        (east-positive) and ``siteelevation``, plus ``clock_offset_s`` (device
        UTC minus this node's UTC; positive = mount clock ahead), the
        configured site, and the last automatic sync. A Seestar that lost its
        clock on a power cycle reports ``tracking: true`` but trails stars
        (issue #149) -- a large offset or wrong site here is that failure.
        Never moves or writes to the mount.
        """
        return agent.get("/api/telescope/site-time")

    @server.tool()
    def node_mount_sync_site_time() -> dict:
        """Push the configured site and this node's UTC time to the mount now.

        Sets SiteLatitude, SiteLongitude, SiteElevation (skipped if the driver
        refuses it), plus UTCDate only when the mount clock is off or
        unreadable, then reads them back with the clock offset.
        On a Seestar with native control enabled, a sync tries the native
        time setter if the ALPACA read-back still shows an offset (automatic
        syncs do this too). Check clock_corrected and warning as well as ok.
        This also runs automatically on connect, schedule start, before
        slews and after tracking is enabled. It does not move the mount.
        """
        return agent.post("/api/telescope/site-time/sync", timeout=60.0)

    @server.tool()
    def node_site() -> dict:
        """The observatory site in use and where it came from.

        ``source`` is manual, config, cloud, cloud_session, ip_geolocation (a
        guess that can be tens of km out) or unset.
        """
        return agent.get("/api/site")

    @server.tool()
    def node_set_site(latitude: float, longitude: float, elevation: float,
                      confirm: bool = False) -> dict:
        """Set the observatory site: degrees (east positive) and metres.

        Saves it, updates the live sun/horizon safety checks, re-syncs the
        mount and tells the cloud. A wrong site makes those safety checks
        wrong, so use the owner's real coordinates. Requires confirm=true.
        """
        require_non_production("change the observatory site")
        require_confirmation(confirm, "change the observatory site")
        return agent.post("/api/site",
                          {"latitude": latitude, "longitude": longitude,
                           "elevation": elevation}, timeout=60.0)

    @server.tool()
    def node_slew(ra_hours: float, dec_deg: float) -> dict:
        """Slew the telescope to given coordinates. RA in hours, Dec in degrees.

        This physically moves the mount. Check node_safety first — the horizon
        mask and sun-avoidance exist to stop a slew that would damage the
        instrument or the observer's eyes.
        """
        require_non_production("slew the telescope")
        return agent.post("/api/slew", {"ra": ra_hours, "dec": dec_deg}, timeout=120.0)

    @server.tool()
    def node_mount_sync(ra_hours: float, dec_deg: float,
                        confirm: bool = False,
                        allow_large_offset: bool = False) -> dict:
        """Sync the mount to a solved sky position (Alpaca SyncToCoordinates).

        Use when a plate solve shows the mount's reported RA/Dec is off from
        where the telescope really points (issue #297): pass the SOLVED
        position of the frame centre. It does not move the mount; it tells it
        "you are pointed here", so later slews land correctly.

        Units: ra_hours is RIGHT ASCENSION IN HOURS, 0 <= ra < 24 (same as
        node_slew). A solve reported in degrees must be divided by 15 first
        (RA 37.151 deg = 2.4767 h). dec_deg is degrees, -90..90.

        Requires confirm=true. Refused while a science capture runs, after a
        stand-down, while the mount slews, when the system is unsafe or the
        position is below the horizon, and when the requested position is more
        than 15 degrees from the mount's current readback (a wrong solve or the
        wrong RA unit). Returns the mount position before and after.

        allow_large_offset=true lifts the 15 degree limit (issue #339). Use it
        only when a plate solve of a frame taken at the mount's current
        position shows the field that far from the readback, such as a
        pointing_model_off rejection, which reports the solved coordinates.
        """
        require_non_production("sync the telescope mount")
        require_confirmation(confirm, "sync the telescope mount to new coordinates")
        for name, value in (("ra_hours", ra_hours), ("dec_deg", dec_deg)):
            if isinstance(value, bool) or not math.isfinite(float(value)):
                raise GuardError(f"{name} must be a finite number")
        if not (0.0 <= ra_hours < 24.0):
            raise GuardError(
                "ra_hours must be in hours, 0 <= ra < 24. If this came from a "
                "plate solve in degrees, divide by 15.")
        if not (-90.0 <= dec_deg <= 90.0):
            raise GuardError("dec_deg must be in degrees, -90 to 90")
        body = {"ra": float(ra_hours), "dec": float(dec_deg), "confirm": True}
        if allow_large_offset:
            body["allow_large_offset"] = True
        return agent.post("/api/telescope/sync", body, timeout=60.0)

    @server.tool()
    def node_nudge(direction: str, arcsec: float = 60.0) -> dict:
        """Nudge the telescope by 1-3600 arcsec.

        Direction: north|south|east|west (or N|S|E|W). The result gives the
        ``arcsec`` commanded and the target position.
        """
        require_non_production("nudge the telescope")
        # Older node agents read only "step" and single letters.
        short = {"north": "N", "south": "S", "east": "E", "west": "W"}.get(
            direction.strip().lower(), direction)
        return agent.post("/api/telescope/nudge",
                          {"direction": short, "arcsec": arcsec,
                           "step": arcsec})

    @server.tool()
    def node_expose(
        seconds: float,
        count: int = 1,
        target_name: str = "",
        auid: str = "",
    ) -> dict:
        """Take an exposure with the node's camera.

        Optional ``target_name`` / ``auid`` writes a real OBJECT (not
        ``Manual RA …``) so photometry/VSP can resolve comparison stars (#89).

        For up to 60 s of total exposure this waits for the FITS (allowing for
        readout and download, not just the exposure time) and returns
        ``fits_written`` (the saved paths) and ``error``. Longer runs, or a
        wait that runs out, return ``request_id`` with ``done: false`` and the
        step the node is on (``phase``: waiting_for_mount,
        waiting_for_camera, exposing, downloading, retrying,
        reconnecting_camera); call ``node_exposure_result(request_id)`` to
        collect the result. Either way check ``node_status`` →
        ``camera.blank_frame``: if set, no light is reaching the sensor (cap,
        arm, dew, filter, cloud), so stop and tell the owner.
        """
        require_non_production("expose the camera")
        body: dict = {"seconds": seconds, "count": int(count)}
        tn = (target_name or "").strip()
        au = (auid or "").strip()
        if tn:
            body["target_name"] = tn
        elif au:
            body["auid"] = au
        started = agent.post("/api/camera/expose", body,
                             timeout=max(60.0, seconds * count + 30.0))
        req = started.get("request_id") if isinstance(started, dict) else None
        if not req or seconds * count > 60:
            if req:
                return {**started, "done": False,
                        "next": f"node_exposure_result('{req}')"}
            return started
        # Issue #272: the wait used to be exposure time + 60 s, so a frame
        # whose readout or download ran long came back as "still not
        # finished" with no way to find it. Allow each frame its readout
        # timeout too, and keep polling through a slow status read.
        try:
            readout = float(started.get("readout_timeout") or 45.0)
        except (TypeError, ValueError):
            readout = 45.0
        deadline = time.monotonic() + (seconds + readout) * max(1, int(count)) + 60
        last: dict = {}
        while time.monotonic() < deadline:
            time.sleep(1.0)
            seen = _read_last_exposure(agent)
            if seen is None:
                continue  # status read failed or timed out; try again
            if seen.get("request_id") != req:
                if last:
                    break  # a newer exposure replaced this one
                continue
            last = seen
            if last.get("done"):
                return {**started, "done": True,
                        "fits_written": last.get("fits_written"),
                        "error": last.get("error"),
                        "elapsed_s": last.get("elapsed_s")}
        return {**started, **_pending_exposure(req, last)}

    @server.tool()
    def node_exposure_result(request_id: str) -> dict:
        """The result of a node_expose that returned before its FITS was saved.

        Returns ``done``, ``fits_written`` and ``error`` once the node has
        finished; until then ``done: false`` with the step it is on
        (``phase``) and how long it has been at it. Read-only.
        """
        req = (request_id or "").strip()
        seen = _read_last_exposure(agent)
        if seen is None:
            return {"ok": False, "request_id": req, "done": None,
                    "error": "could not read the node's status; try again"}
        if seen.get("request_id") != req:
            return {"ok": False, "request_id": req, "done": None,
                    "error": ("the node's last exposure is "
                              f"{seen.get('request_id') or 'none'}, not {req}: "
                              "a later exposure replaced it. Look for its FITS "
                              "with node_fits_list (its file name contains "
                              "the request id)")}
        if seen.get("done"):
            return {"ok": True, "request_id": req, "done": True,
                    "fits_written": seen.get("fits_written"),
                    "error": seen.get("error"),
                    "elapsed_s": seen.get("elapsed_s")}
        return {"ok": True, **_pending_exposure(req, seen)}

    @server.tool()
    def node_abort_exposure() -> dict:
        """Abort the exposure in progress. Always allowed — this stops activity."""
        return agent.post("/api/camera/abort")

    @server.tool()
    def node_arm_open() -> dict:
        """Open the enclosure arm.

        Works through the ALPACA cover device when there is one, or through
        the telescope's own ALPACA Unpark when there is not (for example a
        Seestar). A Seestar whose arm stays closed after Unpark is then sent
        a goto to 60 degrees altitude, which opens it and leaves it tracking;
        this is refused while unsafe or stood down. Success does not always
        mean the motion has finished: read arm_state from node_status
        (1 closed, 2 moving, 3 open).
        """
        require_non_production("open the enclosure")
        return agent.post("/api/arm/open", timeout=60.0)

    @server.tool()
    def node_arm_close() -> dict:
        """Close the enclosure arm. Always allowed — this is the safe direction.

        Success means the command was accepted: confirm with node_status.
        """
        return agent.post("/api/arm/close", timeout=60.0)

    @server.tool()
    def node_filter_set(name: str) -> dict:
        """Rotate the filter wheel to a named filter (see node_filter_get).

        Changes the photometric band of later frames. Refused while the
        telescope is exposing or running something.
        """
        require_non_production("move the filter wheel")
        return agent.post("/api/filter", {"name": name}, timeout=60.0)

    @server.tool()
    def node_safety_reset() -> dict:
        """Clear a latched safety stop, after the cause has actually been fixed."""
        require_non_production("clear the safety latch")
        return agent.post("/api/safety/reset")

    # ── Routines ──────────────────────────────────────────────────────────

    @server.tool()
    def node_autofocus_start() -> dict:
        """Start an autofocus run."""
        require_non_production("run autofocus")
        return agent.post("/api/focus/auto")

    @server.tool()
    def node_autofocus_status() -> dict:
        """Progress of the autofocus run."""
        return agent.get("/api/focus/auto/status")

    @server.tool()
    def node_autofocus_cancel() -> dict:
        """Cancel the autofocus run.

        The sweep moves the focuser back to where it started; check
        node_autofocus_status (focuser_restored, start_position) or
        node_focuser_status, and use node_focuser_move(restore=True) if it
        did not get back.
        """
        return agent.delete("/api/focus/auto")

    @server.tool()
    def node_focuser_status() -> dict:
        """Current focuser position, and where the last autofocus started."""
        return agent.get("/api/focus/position")

    @server.tool()
    def node_focuser_move(position: int | None = None,
                          restore: bool = False) -> dict:
        """Move the focuser to an absolute step position.

        restore=True returns it to where the last autofocus run started -- the
        known-good focus to go back to after a cancelled or failed sweep.
        Refused while autofocus, a schedule or a science exposure is running.
        """
        require_non_production("move the focuser")
        body: dict = {"restore": True} if restore else {"position": position}
        return agent.post("/api/focus/move", body, timeout=90.0)

    @server.tool()
    def node_center_start(ra_hours: float, dec_deg: float) -> dict:
        """Plate-solve and centre the telescope on given coordinates."""
        require_non_production("centre the telescope")
        return agent.post("/api/center/run", {"ra": ra_hours, "dec": dec_deg},
                          timeout=120.0)

    @server.tool()
    def node_center_status() -> dict:
        """Progress of the centring run.

        Angles carry their unit in the key name: ``*_ra_deg`` and ``*_dec_deg``
        are degrees, ``*_ra_hours`` are hours, ``slew_ra_hours`` /
        ``slew_dec_deg`` are the exact command sent to the mount, and
        ``error_arcmin`` is arcminutes (issue #265). ``state`` is one of
        idle, running, cancelling or done, and ``phase`` says what the run is
        doing (starting, slewing, exposing, solving). ``error`` says why a run
        stopped, including a correction that made the pointing error worse.
        """
        return agent.get("/api/center/status")

    @server.tool()
    def node_center_cancel() -> dict:
        """Cancel the centring run, abort its slew and its retry frame.

        ``stopped: true`` means the run has ended and the mount itself
        reported it is no longer slewing. ``stopped: false`` means the run is
        still unwinding, or it ended but the mount did not confirm it stopped
        (``mount_stopped`` false: AbortSlew failed or it still slews; null:
        the mount cannot say). Check the mount before moving it.
        """
        return agent.delete("/api/center/run")

    @server.tool()
    def node_horizon_mask() -> dict:
        """The node's horizon mask — the altitude profile it refuses to slew below."""
        return agent.get("/api/safety/horizon-mask")

    @server.tool()
    def node_horizon_scan_start() -> dict:
        """Scan the local horizon to build a mask. Moves the mount through a survey."""
        require_non_production("run a horizon scan")
        return agent.post("/api/safety/horizon-scan")

    @server.tool()
    def node_horizon_scan_status() -> dict:
        """Progress of the horizon scan."""
        return agent.get("/api/safety/horizon-scan/status")

    @server.tool()
    def node_horizon_scan_cancel() -> dict:
        """Cancel the horizon scan."""
        return agent.delete("/api/safety/horizon-scan")

    @server.tool()
    def node_schedule_run() -> dict:
        """Run tonight's observing schedule now.

        With no items body the node refills from the accepted cloud plan
        (after cancel the local queue is empty — issue #67).
        """
        require_non_production("run the observing schedule")
        return agent.post("/api/schedule/run", timeout=60.0)

    @server.tool()
    def node_schedule_resync() -> dict:
        """Reload the local schedule from the accepted cloud plan.

        Non-admin path for when cancel emptied the local runner while the
        cloud still has tonight's items. Prefer this over admin_replan.
        """
        require_non_production("resync the observing schedule from cloud")
        return agent.post("/api/schedule/resync", timeout=60.0)

    @server.tool()
    def node_schedule_status() -> dict:
        """Progress through tonight's schedule.

        ``abort_latched`` is true while an abort holds unattended plans and
        interrupts; ``interrupts_queued`` counts interrupts waiting to run.
        """
        return agent.get("/api/schedule/status")

    @server.tool()
    def node_rearm(reason: str = "") -> dict:
        """Clear this node's stand-down latch for directed work.

        Use when a slew is refused with "Stood down" and the refusal says what
        armed it. This starts no schedule and does not accept tonight: cloud
        plans still wait for tonight to be accepted, and the node's
        ``cloud.auto_run_plans`` setting is left as it is. Needs no cloud
        sign-in. Stand down again with stand_down if needed.
        """
        require_non_production("re-arm the node after a stand-down")
        body: dict = {"reason": (reason or "re-armed from MCP for directed work")[:200]}
        return agent.post("/api/standdown/rearm", body)

    @server.tool()
    def node_standdown_status() -> dict:
        """Whether the node is stood down, by what, and whether tonight is observing."""
        return agent.get("/api/standdown")

    @server.tool()
    def node_schedule_abort() -> dict:
        """Abort the running schedule. Always allowed — this stops activity.

        The abort holds: cloud plans and cloud interrupts will not start again
        until node_schedule_run or node_schedule_resync, a re-arm after a
        stand-down, a fresh tonight accept, or local noon. Queued interrupts
        are dropped. node_schedule_status shows ``abort_latched``.
        """
        return agent.delete("/api/schedule/abort")
