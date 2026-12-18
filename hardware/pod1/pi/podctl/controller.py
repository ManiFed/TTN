"""The Pi's decisions: when to ask the lid guard to open, plus relays, fan,
lights, Seestar power and a clean shutdown on a flat battery.

Three modes:
  manual  the lid moves only when you press Open or Close on the page. After
          the lid guard closes on its own you have to press Open again.
  auto    the lid opens at night when the forecast, the rain sensor and the
          air inside the box all allow it, and closes otherwise.
  demo    for the NEAF booth: opens and closes on a loop with show lights.
          Ignores the forecast and the time of day, but the lid guard still
          refuses to open in rain, on battery or without the Pi.

Whatever the mode, the Pico lid guard has the last word: the Pi can only ask.
"""

import collections
import time

from . import lights
from .hw import dew_point_c
from .sky import sun_altitude_deg

MOVING = ("opening", "closing", "homing", "jogging")
OPENISH = ("open", "opening", "stopped")
MODES = ("manual", "auto", "demo")


class Controller:
    def __init__(self, cfg, link, hw, weather):
        self.cfg = cfg
        self.link = link
        self.hw = hw
        self.weather = weather
        self.mode = cfg["start_mode"] if cfg["start_mode"] in MODES else "manual"
        self.manual_target = "closed"
        self.alerts = collections.deque(maxlen=60)
        self._alert_seen = {}

        self.last_hb = 0.0
        self.last_open_req = 0.0
        self.last_close_req = 0.0
        self.last_pico_block = None     # last time the guard had a close reason
        self.seen_clear = False         # the guard has had no reasons at least once
        self.prev_lid = None
        self.prev_last_close = ""

        self.inside = None
        self.inside_time = 0.0
        self.fan_on = False
        self.relay_override = {"seestar": None, "fan": None, "spare": None}
        self.scene_override = None

        self.demo_started = 0.0
        self.battery_low_since = None
        self.shutdown_sent = False

        self.seestar_tries = 0
        self.seestar_missed = 0
        self.seestar_next_check = 0.0
        self.seestar_last = None

        self.summary = {}

    # ---------------------------------------------------------- helpers --
    def alert(self, text, now=None):
        now = time.time() if now is None else now
        last = self._alert_seen.get(text)
        if last is not None and now - last < 600:
            return
        self._alert_seen[text] = now
        self.alerts.append((now, text))

    def sun_alt(self, now):
        lat, lon = self.cfg["latitude"], self.cfg["longitude"]
        if lat is None or lon is None:
            return None
        return sun_altitude_deg(lat, lon, now)

    # ----------------------------------------------------- page commands --
    def request(self, action, now=None, **kw):
        """Handle a button on the page. Returns (ok, message)."""
        now = time.time() if now is None else now
        st = self.link.get_status()
        if action in ("manual", "auto", "demo"):
            if action == "auto" and (self.cfg["latitude"] is None or self.cfg["longitude"] is None):
                return False, "Set latitude and longitude in the config first."
            self.mode = action
            self.manual_target = "closed"
            if action == "demo":
                self.demo_started = now
            return True, "Mode: " + action
        if action == "open":
            if self.mode != "manual":
                self.mode = "manual"
            if self.hw.read_battery_low():
                return False, "Battery low."
            if st is None:
                return False, "The lid guard isn't answering."
            if st["why"]:
                return False, "The lid guard won't open: " + st["why"]
            self.manual_target = "open"
            self._ask_open(now, force=True)
            return True, "Opening"
        if action == "close":
            if self.mode != "manual":
                self.mode = "manual"
            self.manual_target = "closed"
            self._ask_close(now, force=True)
            return True, "Closing"
        if action == "stop":
            self.mode = "manual"
            self.manual_target = "hold"
            self.link.send("STOP")
            return True, "Stopped where it is. A safety warning will still close the lid."
        if action == "clear":
            self.manual_target = "closed"
            self.link.send("CLEAR")
            return True, "Cleared; the lid guard is homing (closing) now."
        if action == "press":
            ms = int(kw.get("ms") or self.cfg["seestar"]["press_ms"])
            self.link.send("PRESS %d" % ms)
            return True, "Pressing the Seestar button for %d ms" % ms
        if action == "relay":
            name, value = kw.get("name"), kw.get("value")
            if name not in self.relay_override:
                return False, "No relay called %s" % name
            self.relay_override[name] = {"on": True, "off": False}.get(value)
            return True, "%s relay: %s" % (name, value or "auto")
        if action == "scene":
            name = kw.get("name") or None
            self.scene_override = name if name in (None, "starting", "closed", "moving", "observing",
                                                   "paused", "rain", "power", "fault", "demo") else None
            return True, "Lights: %s" % (self.scene_override or "auto")
        return False, "Unknown action"

    def _ask_open(self, now, force=False):
        if force or now - self.last_open_req >= 10:
            self.last_open_req = now
            self.link.send("OPEN")

    def _ask_close(self, now, force=False):
        if force or now - self.last_close_req >= 3:
            self.last_close_req = now
            self.link.send("CLOSE")

    # -------------------------------------------------------------- step --
    def step(self, now=None):
        now = time.time() if now is None else now
        cfg = self.cfg

        if now - self.last_hb >= 2:
            self.last_hb = now
            self.link.send("HB")

        st = self.link.get_status()
        wv = self.weather.verdict(now)
        sun = self.sun_alt(now)
        night = sun is not None and sun < cfg["night_sun_below_deg"]

        # Inside the box.
        if now - self.inside_time >= cfg["inside"]["read_every_s"]:
            self.inside_time = now
            self.inside = self.hw.read_inside()
        inside_bad = self._inside_problems()

        rain_pi = self.hw.read_rain()
        batt_low = self.hw.read_battery_low()

        # Watch the lid guard for closes it made on its own.
        if st is not None:
            if not st["reasons"]:
                self.seen_clear = True
            # Start-up reasons (the rain sensor's first answer, our first
            # heartbeat) don't count as a safety close.
            if st["reasons"] and self.seen_clear:
                self.last_pico_block = now
                if self.manual_target == "open":
                    # "Pi must ask again": a safety close drops your Open.
                    self.manual_target = "closed"
                    self.alert("Open request dropped: %s. Press Open again when it's clear."
                               % ", ".join(r.replace("-", " ") for r in st["reasons"]), now)
            if (self.mode == "manual" and self.manual_target == "open"
                    and st["lid"] in ("closed", "stopped")
                    and st["why"] == "rain-sensor-degraded"):
                self.manual_target = "hold"
                self.alert("Open request dropped: rain sensor degraded. Press Open again when it's clear.", now)
            if (self.prev_lid in OPENISH and st["lid"] == "closing"
                    and st["last_close"] not in ("", "pi")):
                self.manual_target = "closed"
                self.alert("Lid closed on its own: %s" % st["last_close"].replace("-", " "), now)
            if st["fault"]:
                self.alert("Lid guard fault: %s. Fix it, then press Clear." % st["fault"], now)
            elif st["lockout"]:
                self.alert("Opening blocked: %s. Press Clear when it's sorted." % st["lockout"], now)
            self.prev_lid = st["lid"]
        else:
            self.alert("The lid guard isn't answering on the serial link.", now)

        # Battery low: close, then shut the Pi down cleanly.
        if batt_low:
            self.manual_target = "closed"
            if self.battery_low_since is None:
                self.battery_low_since = now
                self.alert("Battery low: closing and shutting down.", now)
        else:
            self.battery_low_since = None

        # What do we want?
        paused = False
        keep_open = False
        want_open, why = False, ""
        if self.battery_low_since is not None:
            why = "battery low"
        elif self.mode == "manual":
            want_open = self.manual_target == "open"
            why = {"open": "", "hold": "manual: stopped"}.get(self.manual_target, "manual: closed")
        elif self.mode == "demo":
            cycle = cfg["demo"]["open_s"] + cfg["demo"]["closed_s"]
            phase = (now - self.demo_started) % cycle
            want_open = phase < cfg["demo"]["open_s"]
            why = "" if want_open else "demo: closed part of the loop"
        else:  # auto
            blockers = []
            if sun is None:
                blockers.append("no location set")
            elif not night:
                blockers.append("daytime (sun %.0f°)" % sun)
            # A getting-old forecast (or a missing cloud figure) stops a new
            # opening but doesn't close a lid that's already open; only
            # wv["close"] does that.
            weather_hold = not wv["ok_to_open"] and not wv["close"]
            if not wv["ok_to_open"]:
                blockers.extend(wv["reasons"] or ["weather"])
            blockers.extend(inside_bad)
            if rain_pi:
                blockers.append("rain sensor wet")
            if (self.last_pico_block is not None
                    and now - self.last_pico_block < cfg["reopen_delay_min"] * 60):
                blockers.append("waiting after a safety close")
            want_open = not blockers
            why = "; ".join(blockers)
            paused = want_open and wv["pause"]
            others = len(blockers) - len(wv["reasons"] or ["weather"])
            if (weather_hold and others == 0 and st is not None
                    and st["lid"] in ("open", "opening") and st["want"]):
                keep_open = True
                why = "staying open: " + why

        hold = ((self.mode == "manual" and self.manual_target == "hold" or keep_open)
                and self.battery_low_since is None)
        if st is not None and not hold:
            if want_open:
                if st["lid"] in ("closed", "stopped") and not st["want"] and not st["why"]:
                    self._ask_open(now)
            else:
                if st["want"] or st["lid"] in OPENISH:
                    self._ask_close(now)

        # Shutdown once closed (or after two minutes regardless).
        if (self.battery_low_since is not None and cfg["shutdown_on_battery_low"]
                and not self.shutdown_sent):
            closed = st is not None and st["lid"] == "closed"
            if closed or now - self.battery_low_since > 120:
                self.shutdown_sent = True
                self.alert("Shutting the Pi down.", now)
                self.hw.shutdown()

        # Relays.
        moving = st is not None and st["lid"] in MOVING
        seestar_power = not (moving and cfg["seestar"]["pause_charging_while_moving"])
        self._fan(self.inside)
        self._relay("seestar", seestar_power)
        self._relay("fan", self.fan_on)
        self._relay("spare", False)

        # Seestar power-on after an outage (auto mode, at night).
        self._seestar_power(now, night and self.mode == "auto", moving, st is not None and not batt_low)

        # Lights.
        observing = (st is not None and st["lid"] == "open" and st["want"] and not st["why"]
                     and want_open and self.mode != "demo" and not paused)
        pod = {"lid": st["lid"] if st else None, "fault": st["fault"] if st else "",
               "lockout": st["lockout"] if st else "", "reasons": st["reasons"] if st else [],
               "paused": paused, "demo": self.mode == "demo"}
        name = self.scene_override or lights.scene(pod)
        lcfg = cfg["leds"]
        self.hw.show(lights.limit(lights.frame(name, lcfg["count"], now, lcfg["dark_while_observing"]),
                                  lcfg["brightness"]))

        dew = None
        if self.inside:
            dew = round(dew_point_c(*self.inside), 1)
        self.summary = {
            "time": now,
            "mode": self.mode,
            "manual_target": self.manual_target,
            "want_open": want_open,
            "not_open_because": why,
            "observing_ok": bool(observing),
            "paused": paused,
            "lights": name,
            "sun_alt": None if sun is None else round(sun, 1),
            "night": night,
            "weather": wv,
            "weather_error": getattr(self.weather, "last_error", ""),
            "inside": None if not self.inside else {"temp_c": self.inside[0], "rh": self.inside[1], "dew_c": dew},
            "inside_problems": inside_bad,
            "rain_pi": rain_pi,
            "battery_low": batt_low,
            "relays": dict(self.hw.relays),
            "relay_override": dict(self.relay_override),
            "seestar_reachable": self.seestar_last,
            "pico": st,
            "alerts": [{"time": t, "text": x} for t, x in list(self.alerts)[-15:]],
            "events": [{"time": t, "text": x} for t, x in list(self.link.events)[-15:]],
        }
        return self.summary

    def _inside_problems(self):
        if not self.inside:
            return ["no indoor sensor reading"]
        c = self.cfg["inside"]
        temp, rh = self.inside
        out = []
        if temp - dew_point_c(temp, rh) < c["dew_margin_c"] or rh >= c["rh_close_pct"]:
            out.append("dew risk inside")
        if temp >= c["too_hot_c"]:
            out.append("too hot inside")
        if temp <= c["too_cold_c"]:
            out.append("too cold inside")
        return out

    def _fan(self, inside):
        if not inside:
            self.fan_on = False
            return
        c = self.cfg["inside"]
        temp = inside[0]
        if temp < c["fan_min_c"] or temp <= c["fan_off_c"]:
            self.fan_on = False
        elif temp >= c["fan_on_c"]:
            self.fan_on = True

    def _relay(self, name, auto_value):
        override = self.relay_override[name]
        self.hw.set_relay(name, auto_value if override is None else override)

    def _seestar_power(self, now, active, moving, can_check):
        s = self.cfg["seestar"]
        if not active:
            self.seestar_tries = 0
            self.seestar_missed = 0
            return
        if not can_check or not s["host"] or now < self.seestar_next_check or moving:
            return
        self.seestar_next_check = now + 60
        self.seestar_last = self.hw.seestar_reachable(s["host"], s["port"])
        if self.seestar_last:
            self.seestar_missed = 0
            return
        self.seestar_missed += 1
        if self.seestar_missed < 3 or not s["auto_power_on"]:
            if self.seestar_missed >= 3:
                self.alert("The Seestar isn't answering (auto power-on is off).", now)
            return
        if self.seestar_tries >= s["max_tries_per_night"]:
            self.alert("The Seestar didn't come back after %d presses." % self.seestar_tries, now)
            return
        self.seestar_tries += 1
        self.seestar_missed = 0
        self.link.send("PRESS %d" % s["press_ms"])
        self.seestar_next_check = now + s["boot_wait_s"]
        self.alert("Pressed the Seestar's power button (try %d)." % self.seestar_tries, now)
