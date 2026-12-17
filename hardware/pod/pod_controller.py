#!/usr/bin/env python3
"""TTN Pod demo controller (Raspberry Pi 5).

Opens and closes the two dome shells with servos, runs the light ring,
and closes on its own when the rain sensor gets wet. Serves a tiny web
page on port 8080 with Open / Close buttons, for the NEAF demo.

Wiring (see ASSEMBLY.md, step 6):
  PCA9685 on I2C (SDA GPIO2, SCL GPIO3), servos on channels 0 (east) and 1 (west)
  MLX90614 sky sensor on the same I2C bus (address 0x5A)
  Rain sensor digital out -> GPIO17 (LOW = wet on the common FC-37 board)
  WS2812B data <- SPI MOSI (GPIO10) through the 74AHCT125 level shifter

Install on the Pi:
  sudo raspi-config  (Interface Options: enable I2C and SPI)
  python3 -m venv ~/pod && ~/pod/bin/pip install adafruit-circuitpython-servokit \
      adafruit-circuitpython-neopixel-spi adafruit-circuitpython-mlx90614 gpiozero lgpio
  ~/pod/bin/python pod_controller.py

Status: v0.1, untested on hardware. Find each servo's real closed/open
angles with --calibrate before running the dome for real.
"""

import argparse
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

# Closed / open servo angles per shell. Calibrate these (--calibrate).
# "open" = the angle where the ear just touches the printed stop, plus ~3
# degrees, so the servo presses the shell lightly onto the stop.
SHELLS = {
    "east": {"channel": 0, "closed": 10, "open": 145},
    "west": {"channel": 1, "closed": 170, "open": 35},
}
STEP_DEG = 1.0        # smooth motion: degrees per step
STEP_S = 0.02         # seconds per step (~2.7 s for a full swing)
# The shell tips over center about 40% of the way open (gravity flips from
# pulling it shut to pulling it open). Go slowly through that zone so the
# gearbox backlash doesn't clunk.
SLOW_ZONE = (0.28, 0.52)  # fraction of the swing
SLOW_STEP_DEG = 0.35
# At both ends gravity holds the shell (on the rim when closed, on the stop
# when open), so the servos are switched off there: no hum, no heat, and a
# power cut can't drop the shells.
RELEASE_AT_ENDS = True
LED_COUNT = 88        # 60/m strip around a ~1.47 m ring
CLEAR_SKY_DELTA = -18  # sky colder than ambient by this many C = clear

COLORS = {
    "closed": (255, 140, 0),    # amber
    "open": (0, 200, 60),       # green
    "moving": (255, 255, 255),
    "fault": (255, 0, 0),
}


class Pod:
    def __init__(self, hardware=True):
        self.lock = threading.Lock()
        self.state = "closed"   # closed | open | ajar (a move was aborted midway)
        self.moving = None       # target of a move in progress, else None
        self.abort = threading.Event()  # set by a close request to cut short an open
        self.angles = {k: v["closed"] for k, v in SHELLS.items()}
        self.hw = hardware
        if hardware:
            import board
            import busio
            import neopixel_spi
            import adafruit_mlx90614
            from adafruit_servokit import ServoKit
            from gpiozero import DigitalInputDevice

            self.kit = ServoKit(channels=16)
            for s in SHELLS.values():
                self.kit.servo[s["channel"]].set_pulse_width_range(500, 2500)
            i2c = busio.I2C(board.SCL, board.SDA)
            self.mlx = adafruit_mlx90614.MLX90614(i2c)
            self.rain = DigitalInputDevice(17, pull_up=True)  # active = pin LOW = wet
            self.pixels = neopixel_spi.NeoPixel_SPI(board.SPI(), LED_COUNT, brightness=0.4, auto_write=False)  # keeps the 12 V 5 A brick within budget
        # No servo write here: assume the shells are physically closed at boot.
        # (Writing the closed angle would snap an open dome shut at full speed.)
        self.set_ring("closed")

    # --- outputs -------------------------------------------------------
    def set_ring(self, name):
        if self.hw:
            self.pixels.fill(COLORS[name])
            self.pixels.show()

    def _write_servos(self):
        if self.hw:
            for k, s in SHELLS.items():
                self.kit.servo[s["channel"]].angle = self.angles[k]

    def _release_servos(self):
        """Stop sending pulses: the servos go limp and draw ~no current."""
        if self.hw:
            for s in SHELLS.values():
                self.kit.servo[s["channel"]].angle = None

    @staticmethod
    def _fraction_open(k, angle):
        s = SHELLS[k]
        return (angle - s["closed"]) / (s["open"] - s["closed"])

    def move(self, target):
        """Swing both shells together to 'open' or 'closed'.

        A close request aborts an open that is still in progress.
        """
        if target == "closed":
            self.abort.set()
        with self.lock:
            if target == "closed":
                self.abort.clear()
            if self.state == target:
                return
            self.moving = target
            self.set_ring("moving")
            goal = {k: SHELLS[k][target] for k in SHELLS}
            aborted = False
            while any(abs(self.angles[k] - goal[k]) > 0.01 for k in SHELLS):
                if target == "open" and (self.abort.is_set() or self.is_wet()):
                    aborted = True
                    break
                for k in SHELLS:
                    d = goal[k] - self.angles[k]
                    f = self._fraction_open(k, self.angles[k])
                    step = SLOW_STEP_DEG if SLOW_ZONE[0] <= f <= SLOW_ZONE[1] else STEP_DEG
                    self.angles[k] += max(-step, min(step, d))
                self._write_servos()
                time.sleep(STEP_S)
            self.moving = None
            self.state = "ajar" if aborted else target
            if RELEASE_AT_ENDS and not aborted:
                time.sleep(0.3)  # let it settle on the stop / rim first
                self._release_servos()
            self.set_ring("open" if self.state == "ajar" else target)

    # --- inputs --------------------------------------------------------
    def is_wet(self):
        return bool(self.hw and self.rain.is_active)

    def sky_reading(self):
        try:
            if self.hw:
                sky, amb = self.mlx.object_temperature, self.mlx.ambient_temperature
                return {"sky_c": round(sky, 1), "ambient_c": round(amb, 1),
                        "clear": (sky - amb) < CLEAR_SKY_DELTA}
        except OSError:
            pass
        return {"sky_c": None, "ambient_c": None, "clear": None}

    def status(self):
        return {"state": self.state, "moving": self.moving, "wet": self.is_wet(), **self.sky_reading()}


def rain_watch(pod):
    """Close the moment the rain sensor is wet. Runs forever."""
    while True:
        if pod.is_wet() and (pod.state != "closed" or pod.moving == "open"):
            pod.move("closed")
        time.sleep(0.2)


PAGE = """<!doctype html><meta name=viewport content="width=device-width">
<title>TTN Pod</title><body style="font-family:sans-serif;background:#0B1020;color:#eee;text-align:center">
<h1>TTN Pod</h1><p id=s>...</p>
<button onclick="go('open')" style="font-size:28px;padding:20px 40px">Open</button>
<button onclick="go('close')" style="font-size:28px;padding:20px 40px">Close</button>
<script>
const T=new URLSearchParams(location.search).get('token')||'';
function go(a){fetch('/'+a,{method:'POST',headers:{'X-Pod-Token':T}}).then(r)}
function r(){fetch('/status',{headers:{'X-Pod-Token':T}}).then(x=>x.json()).then(j=>s.textContent=JSON.stringify(j))}
setInterval(r,1000);r()
</script>"""


def serve(pod, port, token):
    class H(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode())

        def _authed(self):
            return secrets.compare_digest(self.headers.get("X-Pod-Token", ""), token)

        def do_GET(self):
            if self.path == "/status":
                if not self._authed():
                    return self._send(401, json.dumps({"error": "bad token"}))
                self._send(200, json.dumps(pod.status()))
            else:
                self._send(200, PAGE, "text/html")

        def do_POST(self):
            if not self._authed():
                return self._send(401, json.dumps({"error": "bad token"}))
            if self.path == "/open":
                if pod.is_wet():
                    return self._send(409, json.dumps({"error": "rain sensor is wet"}))
                threading.Thread(target=pod.move, args=("open",), daemon=True).start()
            elif self.path == "/close":
                threading.Thread(target=pod.move, args=("closed",), daemon=True).start()
            else:
                return self._send(404, "{}")
            self._send(202, json.dumps({"ok": True}))

        def log_message(self, *a):
            pass

    print(f"TTN Pod: open http://<pi-address>:{port}/?token={token}")
    HTTPServer(("0.0.0.0", port), H).serve_forever()


def calibrate():
    """Type an angle for each servo and watch where the shell ends up."""
    from adafruit_servokit import ServoKit
    kit = ServoKit(channels=16)
    for name, s in SHELLS.items():
        kit.servo[s["channel"]].set_pulse_width_range(500, 2500)
        print(f"{name} shell (channel {s['channel']}). Enter angles 0-180, blank to move on.")
        while True:
            v = input("angle> ").strip()
            if not v:
                break
            kit.servo[s["channel"]].angle = float(v)
    print("Put the closed/open angles you found into SHELLS at the top of this file.")


def cycle_test(pod, n, pause_s=5.0):
    """Open and close n times, logging each move. The NEAF gate is 200
    in a row with no skip, stall, or hot servo. Stops on rain or Ctrl-C."""
    import csv
    log = f"cycle_log_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    with open(log, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["cycle", "move", "seconds", "end_state", "sky_c", "ambient_c"])
        for i in range(1, n + 1):
            for target in ("open", "closed"):
                if target == "open" and pod.is_wet():
                    print("rain sensor wet: stopping"); return
                t0 = time.time()
                pod.move(target)
                dt = time.time() - t0
                r = pod.sky_reading()
                w.writerow([i, target, f"{dt:.2f}", pod.state, r["sky_c"], r["ambient_c"]])
                f.flush()
                if pod.state != target:
                    print(f"cycle {i}: ended {pod.state}, expected {target}: closing and stopping")
                    # Nothing else closes the dome here: rain_watch only runs in server mode.
                    pod.move("closed")
                    return
                if target == "open":
                    until = time.monotonic() + pause_s
                    while True:
                        if pod.is_wet():
                            pod.move("closed")
                            print("rain sensor wet: closing and stopping")
                            return
                        remaining = until - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(0.2, remaining))
                else:
                    time.sleep(pause_s)
            print(f"cycle {i}/{n} ok")
    print(f"done, log in {log}. Now touch both servos: they should be barely warm.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--token", help="access token for the web page (default: random each start)")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--cycle", type=int, metavar="N", help="open/close N times and log it (endurance test)")
    ap.add_argument("--no-hardware", action="store_true", help="run the web page with no hardware attached")
    a = ap.parse_args()
    if a.calibrate:
        calibrate()
    elif a.cycle:
        cycle_test(Pod(hardware=not a.no_hardware), a.cycle, pause_s=0 if a.no_hardware else 5.0)
    else:
        p = Pod(hardware=not a.no_hardware)
        threading.Thread(target=rain_watch, args=(p,), daemon=True).start()
        serve(p, a.port, a.token or secrets.token_urlsafe(8))
