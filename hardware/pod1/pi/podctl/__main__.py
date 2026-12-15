"""Run the pod.

  python3 -m podctl --sim                 laptop simulator, page on :8080
  sudo python3 -m podctl --config pod.json        the real pod
  sudo python3 -m podctl --config pod.json --bench
                                          real hardware, manual mode, no
                                          internet weather (bench testing)

Bench helpers (stage by stage, see BENCH_TEST.md):
  python3 -m podctl monitor --config pod.json      show the Pico's lines,
                                                    type HB/OPEN/CLOSE/... to send
  python3 -m podctl sensors --config pod.json      read SHT45, rain pin, battery pin
  python3 -m podctl relay seestar on --config pod.json
  sudo python3 -m podctl leds rain --config pod.json
"""

import argparse
import sys
import threading
import time

from . import config as config_mod
from . import lights


def build(cfg, sim, bench):
    from .controller import Controller
    from .weather import FakeWeather, Weather
    if sim:
        from .hw import SimHardware
        from .sim import SimLink, SimPico, Simulator
        link = SimLink(SimPico())
        hw = SimHardware(cfg["leds"]["count"])
        weather = FakeWeather(cfg)
        if cfg["latitude"] is None:
            # Somewhere dark-ish so "auto" works in the simulator.
            cfg["latitude"], cfg["longitude"] = 40.7, -74.0
        simulator = Simulator(link, hw, weather)
    else:
        from .hw import RealHardware
        from .link import SerialLink
        link = SerialLink(cfg["serial_port"], cfg["baud"])
        hw = RealHardware(cfg)
        weather = FakeWeather(cfg) if bench else Weather(cfg)
        simulator = None
    if bench:
        cfg["start_mode"] = "manual"
    return Controller(cfg, link, hw, weather), link, hw, weather, simulator


def run(args):
    from .web import PodServer
    cfg = config_mod.load(args.config)
    ctl, link, hw, weather, simulator = build(cfg, args.sim, args.bench)
    lock = threading.Lock()

    def weather_loop():
        while True:
            weather.refresh_if_due()
            time.sleep(15)
    threading.Thread(target=weather_loop, daemon=True).start()

    server = PodServer(ctl, lock, args.port or cfg["web_port"], cfg["web_pin"], simulator)
    server.serve_in_background()
    where = "simulator" if args.sim else ("bench" if args.bench else "pod")
    print("Telescope Net %s running: http://<this computer>:%d/" % (where, server.port), flush=True)
    try:
        while True:
            with lock:
                ctl.step()
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        # Leave the lid as it is (the guard closes on its own once the
        # heartbeat stops), lights off.
        try:
            hw.show([(0, 0, 0)] * cfg["leds"]["count"])
        except Exception:
            pass
        server.shutdown()
        link.close()


def monitor(args):
    from .link import SerialLink
    cfg = config_mod.load(args.config)

    class Printing(SerialLink):
        def handle_line(self, line):
            if not line.startswith("ST ") or args.all:
                print("<", line.strip(), flush=True)
            super().handle_line(line)

    link = Printing(cfg["serial_port"], cfg["baud"])
    print("Listening on %s. Type a command: OPEN, CLOSE, STOP, CLEAR, JOG OPEN 300,"
          " JOG CLOSE 300, PRESS 800, or just Enter for the latest status."
          " Status lines are hidden; use --all to see them. Ctrl+C to quit." % cfg["serial_port"])
    stop = threading.Event()

    def heartbeat():
        while not stop.is_set():
            if args.heartbeat:
                link.send("HB")
            time.sleep(2)
    threading.Thread(target=heartbeat, daemon=True).start()
    try:
        for line in sys.stdin:
            line = line.strip()
            if line:
                link.send(line)
                time.sleep(0.6)
            st = link.get_status()
            if st:
                print("  lid=%s count=%d angle=%s amps=%.2f switches(closed/open)=%d/%d reasons=%s why=%s" % (
                    st["lid"], st["count"], st["angle"], st["amps"], st["csw"], st["osw"],
                    ",".join(st["reasons"]) or "none", st["why"] or "-"), flush=True)
            else:
                print("  no status from the Pico in the last 3 s", flush=True)
    except KeyboardInterrupt:
        pass
    stop.set()
    link.close()


def sensors(args):
    from .hw import RealHardware, dew_point_c
    cfg = config_mod.load(args.config)
    hw = RealHardware(cfg)
    for _ in range(args.count):
        inside = hw.read_inside()
        if inside:
            t, rh = inside
            print("SHT45 %.1f °C  %.0f%%  dew point %.1f °C" % (t, rh, dew_point_c(t, rh)))
        else:
            print("SHT45 no reading: %s" % hw.inside_error)
        print("rain pin: %s   battery low pin: %s" % (
            "WET" if hw.read_rain() else "dry", "LOW" if hw.read_battery_low() else "fine"))
        time.sleep(1)


def relay(args):
    from .hw import RealHardware
    cfg = config_mod.load(args.config)
    hw = RealHardware(cfg)
    hw.set_relay(args.name, args.state == "on")
    print("%s relay %s. Holding for %d s, then off." % (args.name, args.state, args.hold))
    time.sleep(args.hold)
    hw.set_relay(args.name, False)


def leds(args):
    from .hw import RealHardware
    cfg = config_mod.load(args.config)
    hw = RealHardware(cfg)
    if hw.led_error:
        print("LED strip didn't start: %s" % hw.led_error)
        print("Run with sudo, and check dtparam=audio=off in /boot/firmware/config.txt.")
        return
    lcfg = cfg["leds"]
    end = time.time() + args.seconds
    while time.time() < end:
        hw.show(lights.limit(lights.frame(args.scene, lcfg["count"], time.time(), False), lcfg["brightness"]))
        time.sleep(0.05)
    hw.show([(0, 0, 0)] * lcfg["count"])


def main(argv=None):
    ap = argparse.ArgumentParser(prog="podctl", description="Telescope Net pod controller")
    ap.add_argument("--config", help="JSON settings file (see config.example.json)")
    ap.add_argument("--sim", action="store_true", help="no hardware: simulated pod")
    ap.add_argument("--bench", action="store_true", help="real hardware, manual mode, no weather")
    ap.add_argument("--port", type=int, help="web page port (default from config, 8080)")
    sub = ap.add_subparsers(dest="cmd")
    m = sub.add_parser("monitor", help="talk to the Pico over the serial wire")
    m.add_argument("--all", action="store_true", help="also print status lines")
    m.add_argument("--no-heartbeat", dest="heartbeat", action="store_false",
                   help="don't send HB every 2 s (the guard closes after 60 s)")
    s = sub.add_parser("sensors", help="read SHT45, rain pin and battery pin")
    s.add_argument("--count", type=int, default=5)
    r = sub.add_parser("relay", help="switch one relay for a few seconds")
    r.add_argument("name", choices=("seestar", "fan", "spare"))
    r.add_argument("state", choices=("on", "off"))
    r.add_argument("--hold", type=int, default=5)
    led = sub.add_parser("leds", help="show one light scene")
    led.add_argument("scene", choices=("starting", "closed", "moving", "observing", "paused",
                                       "rain", "power", "fault", "demo"))
    led.add_argument("--seconds", type=int, default=10)
    for p in (m, s, r, led):
        p.add_argument("--config", default=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    {"monitor": monitor, "sensors": sensors, "relay": relay, "leds": leds}.get(args.cmd, run)(args)


if __name__ == "__main__":
    main()
