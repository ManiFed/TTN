"""
The Alpaca front end of the simulated observatory, plus a control API.

``ObservatoryServer`` serves one ``Observatory`` on one port:

* ``/management/...`` and ``/api/v1/<device>/<n>/<attr>``: ASCOM Alpaca, the
  subset the NodeAgent uses and a little more.
* ``/sim/v1/...``: the control API, for tests and agents to read the ground
  truth and to set faults and weather. It is not part of Alpaca, and the
  NodeAgent never calls it.
* optional UDP discovery on 32227, answering ``alpacadiscovery1``.

Safety: the device names itself like a Seestar so the NodeAgent's identity
check accepts it. So it listens on 127.0.0.1 and does not answer discovery
unless asked to (``--host``/``--discovery``), which keeps a simulator from
being picked up by a NodeAgent on a real observing network.
"""

from __future__ import annotations

import collections
import ipaddress
import json
import logging
import random
import socket
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from .. import skymath
from . import faults as faults_mod
from .devices import Observatory, ObservatoryConfig
from .errors import (AlpacaError, ACTION_NOT_IMPLEMENTED, INVALID_OPERATION,
                     INVALID_VALUE, NOT_CONNECTED, NOT_IMPLEMENTED)

logger = logging.getLogger("sim.observatory")

DISCOVERY_PORT = 32227
SERVER_VERSION = "1.0"


def _ci(d: dict) -> dict:
    """Case-insensitive view of query/form parameters (first value wins)."""
    return {k.lower(): (v[0] if isinstance(v, list) else v) for k, v in d.items()}


def _num(params: dict, key: str, cast=float):
    if key.lower() not in params:
        raise AlpacaError(INVALID_VALUE, f"Missing parameter {key}")
    raw = params[key.lower()]
    try:
        if cast is bool:
            return str(raw).strip().lower() in ("true", "1", "yes")
        return cast(float(raw)) if cast is int else cast(raw)
    except (TypeError, ValueError):
        raise AlpacaError(INVALID_VALUE, f"Invalid value for {key}: {raw!r}")


class AlpacaDevices:
    """Maps Alpaca attributes onto the observatory models."""

    TYPES = ("telescope", "camera", "filterwheel", "focuser")

    def __init__(self, obs: Observatory):
        self.obs = obs

    def configured(self) -> list:
        c = self.obs.cfg
        names = {"telescope": c.name, "camera": f"{c.name} Camera",
                 "filterwheel": f"{c.name} Filter Wheel",
                 "focuser": f"{c.name} Focuser"}
        return [{"DeviceName": names[t], "DeviceType": t.capitalize()
                 if t != "filterwheel" else "FilterWheel",
                 "DeviceNumber": 0, "UniqueID": f"{c.serial}-{t}"
                 if t != "telescope" else c.serial}
                for t in self.TYPES]

    # ── Common members ───────────────────────────────────────────────────────
    def _common_get(self, dev: str, attr: str):
        c = self.obs.cfg
        if attr == "name":
            return {d["DeviceType"].lower(): d["DeviceName"]
                    for d in self.configured()}[dev]
        if attr == "description":
            return f"{self.obs.profile.model} ({dev}), Telescope Net sim"
        if attr == "driverinfo":
            return "Telescope Net simulated Seestar (sim/observatory)"
        if attr == "driverversion":
            return SERVER_VERSION
        if attr == "interfaceversion":
            return {"telescope": 3, "camera": 3, "filterwheel": 2, "focuser": 3}[dev]
        if attr == "supportedactions":
            return []
        if attr == "connecting":
            return False
        raise KeyError(attr)

    def _is_connected(self, dev: str) -> bool:
        if dev == "camera":
            return self.obs.camera.connected
        return self.obs.mount.connected if dev == "telescope" else self._aux_connected.get(dev, False)

    _aux_connected: dict = {}

    def _set_connected(self, dev: str, on: bool) -> None:
        obs = self.obs
        if dev == "camera":
            cd = obs.faults.get("camera_disconnected")
            if on and cd is not None:
                n = obs.faults.bump("camera_disconnected")
                if n <= int(cd["failures"]):
                    obs.log("fault_camera_connect_failed", attempt=n)
                    raise AlpacaError(NOT_CONNECTED,
                                      "Camera not connected: device did not respond")
            obs.camera.connected = on
        elif dev == "telescope":
            obs.mount.connected = on
        else:
            self._aux_connected[dev] = on
        obs.log("connected", device=dev, value=on)

    # ── Dispatch ─────────────────────────────────────────────────────────────
    def get(self, dev: str, attr: str, params: dict):
        if attr == "connected":
            return self._is_connected(dev)
        try:
            return self._common_get(dev, attr)
        except KeyError:
            pass
        if not self._is_connected(dev):
            raise AlpacaError(NOT_CONNECTED, f"{dev} is not connected")
        return getattr(self, f"_get_{dev}")(attr, params)

    def put(self, dev: str, attr: str, params: dict):
        if attr == "connected":
            self._set_connected(dev, _num(params, "Connected", bool))
            return None
        if attr in ("connect", "disconnect"):
            self._set_connected(dev, attr == "connect")
            return None
        if attr == "action":
            raise AlpacaError(ACTION_NOT_IMPLEMENTED, "No custom actions")
        if attr.startswith("command"):
            raise AlpacaError(NOT_IMPLEMENTED, f"{attr} is not implemented")
        if not self._is_connected(dev):
            raise AlpacaError(NOT_CONNECTED, f"{dev} is not connected")
        return getattr(self, f"_put_{dev}")(attr, params)

    # ── Telescope ────────────────────────────────────────────────────────────
    def _get_telescope(self, attr: str, params: dict):
        obs, m, p = self.obs, self.obs.mount, self.obs.profile
        ra_h, dec = m.reported_radec()
        simple = {
            "alignmentmode": 0 if m.mount_type == "alt_az" else 2,
            "aperturediameter": p.aperture_mm / 1000.0,
            "aperturearea": 3.14159265 * (p.aperture_mm / 2000.0) ** 2,
            "focallength": p.focal_mm / 1000.0,
            "rightascension": ra_h, "declination": dec,
            "atpark": m.at_park, "athome": False, "slewing": self._slewing(),
            "tracking": m.tracking, "trackingrate": 0, "trackingrates": [0],
            "sitelatitude": m.believed_lat, "sitelongitude": m.believed_lon,
            "siteelevation": m.believed_elevation,
            "equatorialsystem": 1, "doesrefraction": False,
            "ispulseguiding": False, "sideofpier": -1,
            "declinationrate": 0.0, "rightascensionrate": 0.0,
            "guideratedeclination": 0.0, "guideraterightascension": 0.0,
            "slewsettletime": 0,
            "canpark": obs.faults.get("park_not_implemented") is None,
            "canunpark": True, "canfindhome": False, "cansetpark": False,
            "canslew": True, "canslewasync": True, "canslewaltaz": True,
            "canslewaltazasync": True, "cansync": True, "cansyncaltaz": False,
            "cansettracking": True, "canpulseguide": False,
            "cansetguiderates": False, "cansetpierside": False,
            "cansetrightascensionrate": False, "cansetdeclinationrate": False,
        }
        if attr in simple:
            return simple[attr]
        if attr in ("altitude", "azimuth"):
            alt, az = m.reported_altaz()
            return alt if attr == "altitude" else az
        if attr == "utcdate":
            t = obs.clock() + m.clock_offset_s
            return datetime.fromtimestamp(t, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        if attr == "siderealtime":
            t = obs.clock() + m.clock_offset_s
            return skymath.lst_deg(datetime.fromtimestamp(t, tz=timezone.utc),
                                   m.believed_lon) / 15.0
        if attr == "canmoveaxis":
            return int(params.get("axis", 0)) in (0, 1)
        if attr in ("targetrightascension", "targetdeclination"):
            if m.target is None:
                raise AlpacaError(0x402, "Target not set")
            return m.target[0] / 15.0 if attr == "targetrightascension" else m.target[1]
        if attr == "axisrates":
            return [{"Minimum": 0.0, "Maximum": obs.cfg.slew_rate_deg_s}]
        raise AlpacaError(NOT_IMPLEMENTED, f"Property {attr} is not implemented")

    def _slewing(self) -> bool:
        stuck = self.obs.faults.get("slew_never_finishes")
        if stuck is not None and self.obs.faults.counters.get("slew_stuck_armed"):
            return True
        return self.obs.mount.slewing

    def _put_telescope(self, attr: str, params: dict):
        obs, m = self.obs, self.obs.mount
        if attr in ("slewtocoordinatesasync", "slewtocoordinates"):
            ra = _num(params, "RightAscension")
            dec = _num(params, "Declination")
            d = m.slew_to_radec(ra, dec)
            obs.on_goto(ra, dec)
            if obs.faults.get("slew_never_finishes") is not None:
                obs.faults.counters["slew_stuck_armed"] = 1
            if attr == "slewtocoordinates":
                time.sleep(d + m.settle_s)
            return None
        if attr in ("slewtoaltazasync", "slewtoaltaz"):
            d = m.slew_to_altaz(_num(params, "Altitude"), _num(params, "Azimuth"))
            if attr == "slewtoaltaz":
                time.sleep(d + m.settle_s)
            return None
        if attr == "slewtotargetasync":
            if m.target is None:
                raise AlpacaError(0x402, "Target not set")
            m.slew_to_radec(m.target[0] / 15.0, m.target[1])
            return None
        if attr == "synctocoordinates":
            if obs.faults.get("sync_invalid_operation") is not None:
                obs.log("fault_sync_invalid_operation")
                raise AlpacaError(INVALID_OPERATION, "SyncToCoordinates failed: invalid operation")
            m.sync(_num(params, "RightAscension"), _num(params, "Declination"))
            return None
        if attr == "abortslew":
            obs.faults.counters.pop("slew_stuck_armed", None)
            m.abort_slew()
            return None
        if attr == "moveaxis":
            m.move_axis(_num(params, "Axis", int), _num(params, "Rate"))
            return None
        if attr == "tracking":
            m.set_tracking(_num(params, "Tracking", bool))
            return None
        if attr == "park":
            if obs.faults.get("park_not_implemented") is not None:
                raise AlpacaError(NOT_IMPLEMENTED, "Method Park not implemented in this driver")
            m.park()
            return None
        if attr == "unpark":
            m.unpark()
            return None
        if attr == "findhome":
            raise AlpacaError(NOT_IMPLEMENTED, "FindHome is not implemented")
        if attr in ("sitelatitude", "sitelongitude", "siteelevation"):
            key = {"sitelatitude": "SiteLatitude", "sitelongitude": "SiteLongitude",
                   "siteelevation": "SiteElevation"}[attr]
            v = _num(params, key)
            if attr == "sitelatitude":
                if not -90 <= v <= 90:
                    raise AlpacaError(INVALID_VALUE, "Latitude out of range")
                m.believed_lat = v
            elif attr == "sitelongitude":
                if not -180 <= v <= 180:
                    raise AlpacaError(INVALID_VALUE, "Longitude out of range")
                m.believed_lon = v
            else:
                m.believed_elevation = v
            obs.log("site_set", attr=attr, value=v)
            return None
        if attr == "utcdate":
            raw = params.get("utcdate", "")
            try:
                t = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            except ValueError:
                raise AlpacaError(INVALID_VALUE, f"Bad UTCDate {raw!r}")
            m.clock_offset_s = t - obs.clock()
            obs.log("clock_set", offset_s=round(m.clock_offset_s, 3))
            return None
        if attr in ("targetrightascension", "targetdeclination"):
            v = _num(params, "TargetRightAscension" if attr.endswith("ascension")
                     else "TargetDeclination")
            ra, dec = m.target if m.target else (0.0, 0.0)
            m.target = ((v * 15.0, dec) if attr == "targetrightascension" else (ra, v))
            return None
        raise AlpacaError(NOT_IMPLEMENTED, f"Method {attr} is not implemented")

    # ── Camera ───────────────────────────────────────────────────────────────
    def _get_camera(self, attr: str, params: dict):
        cam, p = self.obs.camera, self.obs.profile
        simple = {
            "cameraxsize": p.width, "cameraysize": p.height,
            "pixelsizex": p.pixel_um, "pixelsizey": p.pixel_um,
            "sensorname": p.sensor_name, "sensortype": p.sensor_type,
            "bayeroffsetx": 0, "bayeroffsety": 0,
            "maxadu": p.max_adu, "fullwellcapacity": float(p.max_adu * p.gain_e_per_adu),
            "electronsperadu": p.gain_e_per_adu,
            "exposuremin": 0.0, "exposuremax": p.max_exposure_s,
            "exposureresolution": 0.001,
            "binx": cam.bin_x, "biny": cam.bin_y, "maxbinx": 2, "maxbiny": 2,
            "canasymmetricbin": False,
            "startx": cam.start_x, "starty": cam.start_y,
            "numx": cam.num_x, "numy": cam.num_y,
            "gain": cam.gain, "gainmin": 0, "gainmax": 300,
            "offset": cam.offset, "offsetmin": 0, "offsetmax": 100,
            "canabortexposure": True, "canstopexposure": True,
            "canasymmetricbin": False, "canfastreadout": False,
            "cangetcoolerpower": False, "cansetccdtemperature": False,
            "canpulseguide": False, "hasshutter": False,
            "ccdtemperature": 12.0, "heatsinktemperature": 12.0,
            "cooleron": False, "setccdtemperature": 0.0,
            "lastexposureduration": cam.exposure_s,
            "percentcompleted": self._percent(),
            "readoutmode": 0, "readoutmodes": ["Normal"],
            "subexposureduration": 0.0, "ispulseguiding": False,
        }
        if attr in simple:
            return simple[attr]
        if attr == "camerastate":
            return cam.camera_state()
        if attr == "imageready":
            return cam.image_ready()
        if attr == "lastexposurestarttime":
            if not cam.t_start:
                raise AlpacaError(0x402, "No exposure taken yet")
            return datetime.fromtimestamp(cam.t_start, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f")[:-3]
        raise AlpacaError(NOT_IMPLEMENTED, f"Property {attr} is not implemented")

    def _percent(self) -> int:
        cam = self.obs.camera
        if cam.state != 2 or cam.exposure_s <= 0:
            return 100 if cam.image is not None else 0
        return int(min(100, max(0, 100 * (self.obs.clock() - cam.t_start) / cam.exposure_s)))

    def _put_camera(self, attr: str, params: dict):
        cam, p = self.obs.camera, self.obs.profile
        if attr == "startexposure":
            cam.start(_num(params, "Duration"), _num(params, "Light", bool))
            return None
        if attr in ("abortexposure", "stopexposure"):
            cam.abort()
            return None
        if attr in ("binx", "biny"):
            v = _num(params, "BinX" if attr == "binx" else "BinY", int)
            if v not in (1, 2):
                raise AlpacaError(INVALID_VALUE, f"Binning {v} not supported")
            cam.bin_x = cam.bin_y = v       # symmetric binning only
            cam.start_x = cam.start_y = 0
            cam.num_x, cam.num_y = p.width // v, p.height // v
            return None
        if attr in ("startx", "starty", "numx", "numy"):
            key = {"startx": "StartX", "starty": "StartY", "numx": "NumX", "numy": "NumY"}[attr]
            setattr(cam, {"startx": "start_x", "starty": "start_y",
                          "numx": "num_x", "numy": "num_y"}[attr], _num(params, key, int))
            return None
        if attr == "gain":
            cam.gain = _num(params, "Gain", int)
            return None
        if attr == "offset":
            cam.offset = _num(params, "Offset", int)
            return None
        if attr in ("setccdtemperature", "cooleron"):
            raise AlpacaError(NOT_IMPLEMENTED, "This camera has no cooler")
        raise AlpacaError(NOT_IMPLEMENTED, f"Method {attr} is not implemented")

    # ── Filter wheel ─────────────────────────────────────────────────────────
    def _get_filterwheel(self, attr: str, params: dict):
        c = self.obs.cfg
        if attr == "position":
            return self.obs.filter_position
        if attr == "names":
            return list(c.filters)
        if attr == "focusoffsets":
            return [0] * len(c.filters)
        raise AlpacaError(NOT_IMPLEMENTED, f"Property {attr} is not implemented")

    def _put_filterwheel(self, attr: str, params: dict):
        if attr == "position":
            v = _num(params, "Position", int)
            if not 0 <= v < len(self.obs.cfg.filters):
                raise AlpacaError(INVALID_VALUE, f"Filter position {v} out of range")
            self.obs.filter_position = v
            self.obs.log("filter", position=v, name=self.obs.cfg.filters[v])
            return None
        raise AlpacaError(NOT_IMPLEMENTED, f"Method {attr} is not implemented")

    # ── Focuser ──────────────────────────────────────────────────────────────
    def _get_focuser(self, attr: str, params: dict):
        f, c = self.obs.focuser, self.obs.cfg
        simple = {"position": f.position(), "ismoving": f.is_moving(),
                  "maxstep": c.focus_max, "maxincrement": c.focus_max,
                  "absolute": True, "stepsize": 1.0, "tempcomp": False,
                  "tempcompavailable": False, "temperature": 12.0}
        if attr in simple:
            return simple[attr]
        raise AlpacaError(NOT_IMPLEMENTED, f"Property {attr} is not implemented")

    def _put_focuser(self, attr: str, params: dict):
        f = self.obs.focuser
        if attr == "move":
            f.move(_num(params, "Position", int))
            return None
        if attr == "halt":
            f.halt()
            return None
        if attr == "tempcomp":
            if _num(params, "TempComp", bool):
                raise AlpacaError(NOT_IMPLEMENTED, "No temperature compensation")
            return None
        raise AlpacaError(NOT_IMPLEMENTED, f"Method {attr} is not implemented")


class _Handler(BaseHTTPRequestHandler):
    server_version = "TTNSimAlpaca/" + SERVER_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet by default
        logger.debug("%s %s", self.address_string(), fmt % args)

    # ── Plumbing ─────────────────────────────────────────────────────────────
    @property
    def sim(self) -> "ObservatoryServer":
        return self.server.sim  # type: ignore[attr-defined]

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, default=float).encode())

    def _params(self) -> dict:
        q = parse_qs(urlparse(self.path).query)
        if self.command == "PUT" or self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            ctype = (self.headers.get("Content-Type") or "").lower()
            if raw and "json" in ctype:
                try:
                    data = json.loads(raw)
                    return {"__json__": data, **_ci(q)}
                except ValueError:
                    return {"__json__": None, **_ci(q)}
            q.update(parse_qs(raw.decode("utf-8", "replace")))
        return _ci(q)

    def _envelope(self, params: dict, value=None, err: Optional[AlpacaError] = None,
                  raw_value: Optional[bytes] = None) -> None:
        self.sim.server_tx += 1
        try:
            ctid = int(params.get("clienttransactionid", 0))
        except ValueError:
            ctid = 0
        head = {"ClientTransactionID": ctid, "ServerTransactionID": self.sim.server_tx,
                "ErrorNumber": err.number if err else 0,
                "ErrorMessage": err.message if err else ""}
        if raw_value is not None:
            head.update({"Type": 2, "Rank": 2})
            body = json.dumps(head)[:-1].encode() + b', "Value": ' + raw_value + b"}"
            self._send(200, body)
            return
        if value is not None or err is None:
            head["Value"] = value
        self._json(head)

    def _network_faults(self) -> bool:
        """Apply network faults. True when the request was swallowed."""
        f = self.sim.obs.faults
        nd = f.get("network_drop")
        if nd is not None and time.time() - (f.since("network_drop") or 0) < float(nd["seconds"]):
            time.sleep(min(10.0, float(nd["seconds"])))
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return True
        he = f.get("http_errors")
        if he is not None and self.sim.rng.random() < float(he["rate"]):
            self._send(500, b"Internal Server Error (simulated)", "text/plain")
            return True
        return False

    # ── Verbs ────────────────────────────────────────────────────────────────
    def do_GET(self):
        self._route("GET")

    def do_PUT(self):
        self._route("PUT")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, verb: str) -> None:
        path = urlparse(self.path).path.rstrip("/").lower()
        parts = [p for p in path.split("/") if p]
        params = self._params()
        sim = self.sim
        sim.obs.tick()
        try:
            if parts[:1] == ["sim"]:
                return self._control(verb, parts[2:] if len(parts) > 1 else [], params)
            if parts[:1] == ["management"]:
                return self._management(parts[1:], params)
            if parts[:2] == ["api", "v1"] and len(parts) == 5:
                if self._network_faults():
                    return
                dev, num, attr = parts[2], parts[3], parts[4]
                if dev not in AlpacaDevices.TYPES or num != "0":
                    return self._send(400, f"Unknown device {dev}/{num}".encode(), "text/plain")
                return self._alpaca(verb, dev, attr, params)
            if parts in ([], ["setup"]) or parts[:1] == ["setup"]:
                return self._send(200, self._setup_html().encode(), "text/html")
            self._send(404, b"Not found", "text/plain")
        except BrokenPipeError:
            pass

    def _alpaca(self, verb: str, dev: str, attr: str, params: dict) -> None:
        devices = self.sim.devices
        try:
            if verb == "GET":
                if dev == "camera" and attr == "imagearray":
                    if not self.sim.obs.camera.connected:
                        raise AlpacaError(NOT_CONNECTED, "camera is not connected")
                    return self._envelope(params, raw_value=self.sim.obs.camera.image_body())
                return self._envelope(params, devices.get(dev, attr, params))
            if verb == "PUT":
                devices.put(dev, attr, params)
                return self._envelope(params, None)
            self._send(405, b"Method not allowed", "text/plain")
        except AlpacaError as exc:
            self.sim.note_error(verb, dev, attr, exc)
            self._envelope(params, err=exc)
        except Exception as exc:  # a bug in the sim: report it the Alpaca way
            logger.exception("sim error on %s %s/%s", verb, dev, attr)
            err = AlpacaError(0x4FF, f"Simulator error: {exc}")
            self.sim.note_error(verb, dev, attr, err)
            self._envelope(params, err=err)

    def _management(self, parts: list, params: dict) -> None:
        if parts == ["apiversions"]:
            return self._envelope(params, [1])
        if parts == ["v1", "description"]:
            return self._envelope(params, {
                "ServerName": self.sim.obs.cfg.name,
                "Manufacturer": "The Telescope Net",
                "ManufacturerVersion": SERVER_VERSION,
                "Location": "sim/observatory"})
        if parts == ["v1", "configureddevices"]:
            return self._envelope(params, self.sim.devices.configured())
        self._send(404, b"Not found", "text/plain")

    # ── Control API ──────────────────────────────────────────────────────────
    def _control(self, verb: str, parts: list, params: dict) -> None:
        obs = self.sim.obs
        body = params.get("__json__") or {}
        what = parts[0] if parts else ""
        try:
            if what == "state" and verb == "GET":
                return self._json(obs.truth())
            if what == "frame" and verb == "GET":
                return self._json(obs.camera.image_meta or {})
            if what == "errors" and verb == "GET":
                return self._json({"errors": list(self.sim.errors)})
            if what == "faults":
                if verb == "GET":
                    return self._json({"active": obs.faults.active(),
                                       **faults_mod.catalog_json()})
                if verb == "POST":
                    enable = body.get("enable") or {}
                    if isinstance(enable, str):
                        enable = {enable: {}}
                    elif isinstance(enable, list):
                        enable = {name: {} for name in enable}
                    disable = body.get("disable") or []
                    if isinstance(disable, str):
                        disable = [disable]
                    names = list(enable) + ([body["name"]] if body.get("name") else [])
                    unknown = [n for n in names if n not in faults_mod.CATALOG]
                    if body.get("scenario") and body["scenario"] not in faults_mod.SCENARIOS:
                        unknown.append(body["scenario"])
                    if unknown:
                        return self._json({"error": "unknown fault or scenario",
                                           "unknown": unknown}, 400)
                    if body.get("clear"):
                        obs.faults.clear()
                    if body.get("scenario"):
                        obs.faults.apply_scenario(body["scenario"])
                    for name, p in enable.items():
                        obs.faults.enable(name, **(p or {}))
                    if body.get("name"):
                        obs.faults.enable(body["name"], **(body.get("params") or {}))
                    for name in disable:
                        obs.faults.disable(name)
                    obs.sync_faults()
                    obs.log("faults_changed", active=sorted(obs.faults.active()))
                    return self._json({"active": obs.faults.active()})
                if verb == "DELETE":
                    name = params.get("name")
                    if name:
                        obs.faults.disable(name)
                    else:
                        obs.faults.clear()
                    obs.sync_faults()
                    return self._json({"active": obs.faults.active()})
            if what == "weather":
                if verb == "POST":
                    for k, v in body.items():
                        if hasattr(obs.weather, k):
                            setattr(obs.weather, k, float(v))
                    obs.log("weather", **obs.weather.to_dict())
                return self._json(obs.weather.to_dict())
            if what == "variables" and verb == "GET":
                return self._json([v.to_dict() for v in obs.sky.variables])
            if what == "plant" and verb == "POST":
                var, new = obs.sky.plant(float(body["ra_deg"]), float(body["dec_deg"]),
                                         name=str(body.get("name") or ""))
                if obs.comparisons is not None:
                    obs.comparisons.add_field(var.ra_deg, var.dec_deg)
                return self._json({"variable": var.to_dict(), "new": new})
            if what == "comparisons" and verb == "GET":
                ra = float(params.get("ra_deg", 0))
                dec = float(params.get("dec_deg", 0))
                radius = float(params.get("radius_deg", 1.0))
                return self._json(obs.sky.comparison_entries(ra, dec, radius))
            if what == "reset" and verb == "POST":
                self.sim.reset()
                return self._json({"ok": True})
            self._send(404, b"Unknown control endpoint", "text/plain")
        except (KeyError, ValueError, TypeError) as exc:
            self._json({"error": f"{type(exc).__name__}: {exc}"}, code=400)

    def _setup_html(self) -> str:
        o = self.sim.obs
        return (f"<html><body><h1>{o.cfg.name}</h1>"
                "<p>Telescope Net simulated observatory. Ground truth: "
                "<a href='/sim/v1/state'>/sim/v1/state</a>, faults: "
                "<a href='/sim/v1/faults'>/sim/v1/faults</a>.</p></body></html>")


def discovery_bind_address(host: str) -> str:
    """Where the discovery socket listens for a server served on ``host``.

    A loopback server keeps discovery on loopback, so nothing off this
    machine can find it. A server exposed on any other address listens on
    every interface: NodeAgent broadcasts to 255.255.255.255, and a socket
    bound to one LAN address never sees those packets.
    """
    try:
        if ipaddress.ip_address(host).is_loopback:
            return host
    except ValueError:
        if host == "localhost":
            return "127.0.0.1"
    return ""


class ObservatoryServer:
    """One simulated observatory on one port."""

    def __init__(self, cfg: Optional[ObservatoryConfig] = None, *,
                 host: str = "127.0.0.1", port: int = 0,
                 discovery: bool = False, discovery_port: int = DISCOVERY_PORT):
        self.cfg = cfg or ObservatoryConfig()
        self.host = host
        self.obs = Observatory(self.cfg)
        self.devices = AlpacaDevices(self.obs)
        self.devices._aux_connected = {}
        self.server_tx = 0
        self.rng = random.Random(self.cfg.seed)
        self._httpd = ThreadingHTTPServer((host, port), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.sim = self  # type: ignore[attr-defined]
        self.port = self._httpd.server_address[1]
        self._threads: list = []
        self._stop = threading.Event()
        self.discovery = discovery
        self.discovery_port = discovery_port
        self._udp: Optional[socket.socket] = None
        # The last Alpaca errors the sim returned, so an agent or a test can
        # see why a client's command failed without reading the client's log.
        self.errors: collections.deque = collections.deque(maxlen=50)

    def note_error(self, verb: str, dev: str, attr: str, exc: AlpacaError) -> None:
        self.errors.append({"unix": round(time.time(), 3), "verb": verb,
                            "device": dev, "attr": attr,
                            "number": exc.number, "message": exc.message})

    @property
    def base_url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        return f"http://{host}:{self.port}"

    def reset(self) -> None:
        """Back to a fresh, parked, disconnected observatory with no faults."""
        old = self.obs
        self.obs = Observatory(self.cfg, clock=old.clock)
        self.devices = AlpacaDevices(self.obs)
        self.devices._aux_connected = {}
        self.errors.clear()

    def start(self) -> "ObservatoryServer":
        t = threading.Thread(target=self._httpd.serve_forever, daemon=True,
                             name=f"sim-alpaca-{self.port}")
        t.start()
        self._threads.append(t)
        ticker = threading.Thread(target=self._tick_loop, daemon=True,
                                  name=f"sim-tick-{self.port}")
        ticker.start()
        self._threads.append(ticker)
        if self.discovery:
            self._start_discovery()
        return self

    def _tick_loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self.obs.tick()
            except Exception:
                logger.exception("tick failed")

    def _start_discovery(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        # Binding to every interface ('') is required for an exposed server:
        # NodeAgent announces itself with a 255.255.255.255 broadcast, which
        # a socket bound to one LAN address never receives. Only the HTTP API
        # is pinned to self.host; discovery stays opt-in (--discovery).
        s.bind((discovery_bind_address(self.host),
                self.discovery_port))  # lgtm[py/bind-socket-all-network-interfaces]
        s.settimeout(0.5)
        self._udp = s

        def loop():
            while not self._stop.is_set():
                try:
                    data, addr = s.recvfrom(1024)
                except socket.timeout:
                    continue
                except OSError:
                    return
                if data.strip().lower().startswith(b"alpacadiscovery1"):
                    try:
                        s.sendto(json.dumps({"AlpacaPort": self.port}).encode(), addr)
                    except OSError:
                        pass

        t = threading.Thread(target=loop, daemon=True, name=f"sim-discovery-{self.port}")
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._udp is not None:
            self._udp.close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
