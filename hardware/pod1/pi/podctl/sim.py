"""A pretend pod: motor, lid, switches, rain sensor and power, driven by the
REAL lid guard code from ../../pico/lidguard.py.

Used by `python3 -m podctl --sim` (a laptop, no hardware) and by the tests.
The simulator page can make it rain, cut the power, unplug the rain sensor,
stop the Pi's heartbeat, jam the lid or break a switch wire.
"""

import importlib.util
import os
import queue
import threading
import time
import types

from .link import PicoLink

_PICO_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "pico")


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_PICO_DIR, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lidguard = _load("pod1_lidguard", "lidguard.py")
_pico_config = _load("pod1_pico_config", "config.py")


def pico_config(**overrides):
    """A copy of pico/config.py's settings, with any overrides applied."""
    cfg = types.SimpleNamespace(**{k: v for k, v in vars(_pico_config).items() if k.isupper()})
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class World:
    """The physical pod: a lid on a geared motor between two switches."""

    MOTOR_RPM = 117.0        # 5203 output shaft at 12 V, no load
    STALL_AMPS = 9.2

    def __init__(self, cfg, start_angle=35.0):
        self.cfg = cfg
        self.counts_per_deg = cfg.ENCODER_COUNTS_PER_MOTOR_OUTPUT_REV * cfg.LID_GEAR_RATIO / 360.0
        self.angle = start_angle
        self.raw = 0.0
        self.amps = 0.0
        self.rain = False
        self.ac_ok = True
        self.button = False
        self.rg9_alive = True
        self.service_switch_on = True
        self.jam_at = None           # degrees: something stops the lid opening
        self.jam_close_at = None     # degrees: something stops the lid closing
        self.broken_wire = None      # "closed" or "open"
        self.encoder_backwards = False
        self.motor_backwards = False  # DIR wired the wrong way round

    def closed_sw(self):
        return self.broken_wire == "closed" or self.angle <= 0.3

    def open_sw(self):
        return self.broken_wire == "open" or self.angle >= self.cfg.OPEN_ANGLE_DEG - 0.3

    def step(self, dt_s, duty, direction, awake):
        powered = awake and self.service_switch_on and direction != 0 and duty > 0
        if not powered:
            self.amps = 0.0
            return
        if self.motor_backwards:
            direction = -direction
        deg_per_s = self.MOTOR_RPM * 6.0 / self.cfg.LID_GEAR_RATIO * duty * 1.15
        new = self.angle + direction * deg_per_s * dt_s
        blocked = False
        lo, hi = -2.0, self.cfg.OPEN_ANGLE_DEG + 12.0     # box rim, hard stop
        # Something in the lid's way: jam_at stops it opening past that
        # angle, jam_close_at stops it closing past that angle.
        if self.jam_at is not None and direction > 0 and self.angle < self.jam_at <= new + 1e-9:
            new, blocked = self.jam_at, True
        elif self.jam_at is not None and direction > 0 and abs(self.angle - self.jam_at) < 1e-9:
            new, blocked = self.jam_at, True
        if self.jam_close_at is not None and direction < 0 and new - 1e-9 <= self.jam_close_at <= self.angle:
            new, blocked = self.jam_close_at, True
        if new < lo:
            new, blocked = lo, True
        if new > hi:
            new, blocked = hi, True
        moved = new - self.angle
        self.angle = new
        sign = -1 if self.encoder_backwards else 1
        self.raw += sign * moved * self.counts_per_deg
        load = 0.25 + 1.2 * duty
        self.amps = self.STALL_AMPS * duty * 1.15 if blocked and abs(moved) < 1e-6 else load


class SimPico:
    """Runs the lid guard against the World, the way main.py does on the Pico."""

    def __init__(self, cfg=None, start_angle=35.0, now_ms=0):
        self.cfg = cfg or pico_config()
        self.world = World(self.cfg, start_angle)
        self.guard = lidguard.LidGuard(self.cfg, now_ms)
        self.inp = lidguard.Inputs()
        self.zero = 0
        self.now = now_ms
        self.to_pi = []
        self.last_status = now_ms
        self.last_state = None
        self.pressing_until = None
        self.presses = []
        self._emit("EV lid guard started")

    def _emit(self, line):
        self.to_pi.append(line)

    def from_pi(self, line):
        reply = self.guard.command(self.now, line)
        if reply:
            self._emit(reply)
            if reply.startswith("ACK PRESS"):
                ms = int(reply.split()[2])
                self.presses.append(ms)
                self.pressing_until = self.now + ms

    def tick(self, dt_ms=10):
        self.now += dt_ms
        w = self.world
        inp = self.inp
        inp.closed_sw = w.closed_sw()
        inp.open_sw = w.open_sw()
        inp.rain_pin = w.rain
        inp.ac_ok = w.ac_ok
        inp.button = w.button
        inp.amps = w.amps
        inp.count = self.cfg.ENCODER_SIGN * (int(round(w.raw)) - self.zero)

        # The RG-9: answers "R 0" / "R 1" if alive.
        if self.guard.rg9.tick(self.now) and w.rg9_alive:
            self.guard.rg9.feed_line(self.now, "R %d" % (1 if w.rain else 0))

        out = self.guard.tick(self.now, inp)
        if out.zero_count:
            self.zero = int(round(w.raw))
        w.step(dt_ms / 1000.0, out.duty, out.direction, out.awake)

        if self.pressing_until is not None and self.now >= self.pressing_until:
            self.pressing_until = None
            self._emit("EV press done")
        for ev in self.guard.take_events():
            self._emit("EV " + ev)
        if self.guard.state != self.last_state or self.now - self.last_status >= self.cfg.STATUS_EVERY_MS:
            self.last_state = self.guard.state
            self.last_status = self.now
            self._emit(self.guard.status_line(self.now, inp))

    def take_lines(self):
        lines, self.to_pi = self.to_pi, []
        return lines

    def run_ms(self, ms, dt_ms=10):
        for _ in range(int(ms // dt_ms)):
            self.tick(dt_ms)


class SimLink(PicoLink):
    """A PicoLink whose far end is a SimPico running in its own thread."""

    def __init__(self, pico, realtime=True):
        super().__init__()
        self.pico = pico
        self.inbox = queue.Queue()
        self.heartbeat_blocked = False   # the simulator's "freeze the Pi" switch
        self._stop = False
        if realtime:
            threading.Thread(target=self._run, daemon=True).start()

    def send(self, line):
        if self.heartbeat_blocked:
            return
        self.inbox.put(line)

    def pump(self, dt_ms=10):
        """Advance the pretend Pico by one tick (tests call this directly)."""
        while not self.inbox.empty():
            self.pico.from_pi(self.inbox.get_nowait())
        self.pico.tick(dt_ms)
        for line in self.pico.take_lines():
            self.handle_line(line)

    def _run(self):
        while not self._stop:
            self.pump(10)
            time.sleep(0.01)

    def close(self):
        self._stop = True


class Simulator:
    """The knobs the simulator page turns."""

    def __init__(self, link, hw, weather):
        self.link = link
        self.world = link.pico.world
        self.hw = hw
        self.weather = weather

    def state(self):
        w = self.world
        return {
            "rain": w.rain, "power_cut": not w.ac_ok, "button": w.button,
            "rain_sensor_unplugged": not w.rg9_alive, "pi_frozen": self.link.heartbeat_blocked,
            "jam_at": w.jam_at, "jam_close_at": w.jam_close_at, "broken_wire": w.broken_wire,
            "service_switch_on": w.service_switch_on,
            "battery_low": self.hw.battery_low,
            "inside": list(self.hw.inside) if self.hw.inside else None,
            "cloud": self.weather.cloud, "rain_pct": self.weather.rain_pct,
            "gust": self.weather.gust, "angle": round(w.angle, 1),
            "presses": list(self.link.pico.presses[-5:]),
            "leds": ["#%02x%02x%02x" % c for c in self.hw.leds[::3]],
        }

    def set(self, body):
        w = self.world
        if "rain" in body:
            w.rain = bool(body["rain"])
            self.hw.rain = w.rain
        if "power_cut" in body:
            w.ac_ok = not body["power_cut"]
        if "button" in body:
            w.button = bool(body["button"])
        if "rain_sensor_unplugged" in body:
            w.rg9_alive = not body["rain_sensor_unplugged"]
        if "pi_frozen" in body:
            self.link.heartbeat_blocked = bool(body["pi_frozen"])
        if "jam_at" in body:
            w.jam_at = None if body["jam_at"] in (None, "") else float(body["jam_at"])
        if "jam_close_at" in body:
            w.jam_close_at = None if body["jam_close_at"] in (None, "") else float(body["jam_close_at"])
        if "broken_wire" in body:
            w.broken_wire = body["broken_wire"] if body["broken_wire"] in ("closed", "open") else None
        if "service_switch_on" in body:
            w.service_switch_on = bool(body["service_switch_on"])
        if "battery_low" in body:
            self.hw.battery_low = bool(body["battery_low"])
        if "inside" in body:
            t, rh = body["inside"]
            self.hw.inside = (float(t), float(rh))
        for key in ("cloud", "rain_pct", "gust"):
            if key in body:
                setattr(self.weather, key, int(body[key]))
        return {"ok": True, "sim": self.state()}
