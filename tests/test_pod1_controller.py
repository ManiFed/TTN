"""Pod #1 Pi controller (hardware/pod1/pi/podctl): the cloud rule, night
time, the inside-the-box checks, relays, lights and the web page, run against
the simulated lid guard. Network-free."""

import json
import os
import sys
import threading
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hardware", "pod1", "pi"))

from podctl import config as config_mod  # noqa: E402
from podctl import lights, link, sky  # noqa: E402
from podctl.controller import Controller  # noqa: E402
from podctl.hw import SimHardware, dew_point_c, sht_crc, sht_decode  # noqa: E402
from podctl.sim import SimLink, SimPico, Simulator  # noqa: E402
from podctl.weather import CloudRule, FakeWeather, snapshot_from_open_meteo  # noqa: E402

# A January night in New York, and 11 AM the next morning.
NIGHT = 1799910000          # 2027-01-14, 2 AM Eastern
DAY = NIGHT + 9 * 3600


class Pod:
    def __init__(self, mode="manual", **cfg_over):
        self.cfg = config_mod.load()
        self.cfg["latitude"], self.cfg["longitude"] = 40.7, -74.0
        self.cfg["start_mode"] = mode
        for k, v in cfg_over.items():
            self.cfg[k] = v
        self.link = SimLink(SimPico(), realtime=False)
        self.hw = SimHardware()
        self.weather = FakeWeather(self.cfg)
        self.ctl = Controller(self.cfg, self.link, self.hw, self.weather)
        self.sim = Simulator(self.link, self.hw, self.weather)
        self.t = NIGHT

    def run(self, seconds, step_ms=50):
        """Advance the pretend Pico and the controller together."""
        for _ in range(int(seconds * 1000 // step_ms)):
            self.t += step_ms / 1000.0
            self.link.pump(step_ms)
            self.ctl.step(self.t)
        return self.ctl.summary

    @property
    def lid(self):
        return self.link.pico.guard.state


def test_night_and_day():
    assert sky.sun_altitude_deg(40.7, -74.0, NIGHT) < -30
    assert sky.sun_altitude_deg(40.7, -74.0, DAY) > 15


def test_manual_open_close():
    pod = Pod()
    pod.run(3)
    assert pod.lid == "closed"
    ok, _ = pod.ctl.request("open", now=pod.t)
    assert ok
    pod.run(5)
    assert pod.lid == "open"
    assert pod.ctl.summary["observing_ok"]
    pod.ctl.request("close", now=pod.t)
    pod.run(5)
    assert pod.lid == "closed"


def test_manual_open_dropped_after_safety_close():
    """The user's rule: after a safety close the Pi must ask again."""
    pod = Pod()
    pod.run(3)
    pod.ctl.request("open", now=pod.t)
    pod.run(5)
    pod.sim.set({"rain": True})
    pod.run(5)
    assert pod.lid == "closed"
    pod.sim.set({"rain": False})
    pod.run(120)
    assert pod.lid == "closed"
    assert pod.ctl.manual_target == "closed"
    assert any("dropped" in text for _, text in pod.ctl.alerts)


def test_manual_open_interrupted_by_degraded_rain_needs_new_request():
    pod = Pod()
    pod.run(3)
    assert pod.ctl.request("open", now=pod.t)[0]
    pod.run(0.5)
    assert pod.lid == "opening"

    pico = pod.link.pico
    pico.guard.rg9.feed_line(pico.now, "R 0 TooCold")
    pod.run(1)
    assert pod.lid == "stopped"

    pico.guard.rg9.feed_line(pico.now, "R 0")
    pod.run(15)
    assert pod.lid == "stopped"
    assert pod.ctl.request("open", now=pod.t)[0]
    pod.run(5)
    assert pod.lid == "open"


def test_degraded_rain_does_not_close_an_already_open_manual_lid():
    pod = Pod()
    pod.run(3)
    assert pod.ctl.request("open", now=pod.t)[0]
    pod.run(5)
    assert pod.lid == "open"
    pico = pod.link.pico
    pico.guard.rg9.feed_line(pico.now, "R 0 TooCold")
    pod.run(5)
    assert pod.lid == "open"
    assert pod.ctl.manual_target == "open"


def test_stop_holds_then_close_works():
    pod = Pod()
    pod.run(3)
    pod.ctl.request("open", now=pod.t)
    pod.run(0.5)
    pod.ctl.request("stop", now=pod.t)
    pod.run(3)
    assert pod.lid == "stopped"
    pod.ctl.request("close", now=pod.t)
    pod.run(5)
    assert pod.lid == "closed"


def test_auto_opens_at_night_in_clear_weather_only():
    pod = Pod(mode="auto")
    pod.run(15)
    assert pod.lid == "open"
    pod.t = DAY
    pod.run(15)
    assert pod.lid == "closed"
    assert "daytime" in pod.ctl.summary["not_open_because"]


def test_auto_closes_for_rain_chance_and_gusts():
    pod = Pod(mode="auto")
    pod.run(15)
    assert pod.lid == "open"
    pod.weather.rain_pct = 60
    pod.run(10)
    assert pod.lid == "closed"
    pod.weather.rain_pct = 0
    pod.weather.gust = 55
    pod.run(10)
    assert pod.lid == "closed"
    pod.weather.gust = 5
    pod.run(10)
    assert pod.lid == "open"


def test_auto_keeps_an_open_lid_open_while_forecast_is_getting_old():
    """45 to 60 minutes old: don't open, but don't close an open lid either."""
    pod = Pod(mode="auto")
    pod.run(15)
    assert pod.lid == "open"
    pod.weather.age_min = 50
    pod.run(10)
    assert pod.lid == "open"
    assert "forecast getting old" in pod.ctl.summary["not_open_because"]
    pod.weather.age_min = 65
    pod.run(10)
    assert pod.lid == "closed"
    # A closed lid doesn't open on a getting-old forecast.
    pod.weather.age_min = 50
    pod.run(15)
    assert pod.lid == "closed"
    pod.weather.age_min = 0
    pod.run(15 + pod.cfg["reopen_delay_min"] * 60, step_ms=500)
    assert pod.lid == "open"


def test_auto_waits_after_a_safety_close():
    pod = Pod(mode="auto")
    pod.run(15)
    pod.sim.set({"power_cut": True})
    pod.run(10)
    assert pod.lid == "closed"
    pod.sim.set({"power_cut": False})
    pod.run(60)
    assert pod.lid == "closed"
    assert "waiting after a safety close" in pod.ctl.summary["not_open_because"]
    pod.run(10 * 60 + 15, step_ms=500)
    assert pod.lid == "open"


def test_auto_closes_for_dew_inside():
    pod = Pod(mode="auto")
    pod.run(15)
    assert pod.lid == "open"
    pod.hw.inside = (5.0, 95.0)
    pod.run(15)
    assert pod.lid == "closed"
    assert "dew risk inside" in pod.ctl.summary["inside_problems"]


@pytest.mark.parametrize("forecast_age_min", [0, 50])
def test_auto_closes_when_indoor_reading_drops_and_recovers(forecast_age_min):
    pod = Pod(mode="auto")
    pod.run(15)
    assert pod.lid == "open"
    assert pod.ctl.summary["observing_ok"]
    pod.weather.age_min = forecast_age_min
    pod.hw.inside = None

    for _ in range(201):
        pod.run(0.05)
        if pod.ctl.summary["inside"] is None:
            break
    assert pod.ctl.summary["inside"] is None
    assert pod.ctl.summary["pico"]["lid"] == "open"
    assert not pod.ctl.summary["observing_ok"]
    assert "no indoor sensor reading" in pod.ctl.summary["not_open_because"]
    pod.run(15)
    assert pod.lid == "closed"
    assert not pod.ctl.summary["observing_ok"]

    pod.hw.inside = (18.0, 55.0)
    pod.weather.age_min = 0
    pod.run(20)
    assert pod.lid == "open"
    assert pod.ctl.summary["observing_ok"]
    assert pod.ctl.summary["inside_problems"] == []


def test_manual_can_open_and_stay_open_without_indoor_reading():
    pod = Pod()
    pod.hw.inside = None
    pod.run(3)
    assert pod.ctl.request("open", now=pod.t)[0]
    pod.run(20)
    assert pod.lid == "open"
    assert pod.ctl.summary["observing_ok"]


def test_cloud_rule_pause_close_reopen():
    cfg = config_mod.load()
    rule = CloudRule(cfg["weather"])
    w = FakeWeather(cfg, cloud=80)
    t = NIGHT
    v = rule.verdict(w.snapshot_now(t), t)
    assert v["pause"] and v["ok_to_open"] and not v["close"]
    w.cloud = 95
    for _ in range(44):
        t += 60
        v = rule.verdict(w.snapshot_now(t), t)
    assert not v["close"]
    for _ in range(3):
        t += 60
        v = rule.verdict(w.snapshot_now(t), t)
    assert v["close"]
    w.cloud = 50
    for _ in range(19):
        t += 60
        v = rule.verdict(w.snapshot_now(t), t)
    assert v["close"]
    for _ in range(3):
        t += 60
        v = rule.verdict(w.snapshot_now(t), t)
    assert not v["close"] and v["ok_to_open"]


def test_cloud_rule_stale_or_missing_forecast_stays_shut():
    cfg = config_mod.load()
    rule = CloudRule(cfg["weather"])
    assert not rule.verdict(None, NIGHT)["ok_to_open"]
    snap = FakeWeather(cfg).snapshot_now(NIGHT)
    v = rule.verdict(snap, NIGHT + 50 * 60)
    assert not v["ok_to_open"] and not v["close"]
    v = rule.verdict(snap, NIGHT + 61 * 60)
    assert v["close"]


@pytest.mark.parametrize("weather, reason", [
    ({"rain_pct": 80}, "chance of rain"),
    ({"gust": 60}, "gusts"),
])
def test_missing_cloud_does_not_hide_a_weather_closure(weather, reason):
    cfg = config_mod.load()
    w = FakeWeather(cfg, cloud=None, **weather)
    v = w.verdict(NIGHT)
    assert v["close"] and not v["ok_to_open"]
    assert any(reason in item for item in v["reasons"])


def test_missing_cloud_interrupts_the_overcast_timer():
    w = FakeWeather(config_mod.load(), cloud=95)
    assert not w.verdict(NIGHT)["close"]
    w.cloud = None
    assert not w.verdict(NIGHT + 40 * 60)["close"]
    w.cloud = 95
    assert not w.verdict(NIGHT + 46 * 60)["close"]


def test_open_meteo_parsing():
    t0 = NIGHT - NIGHT % 3600
    data = {
        "current": {"time": NIGHT, "cloud_cover": 20, "precipitation": 0.0,
                    "wind_gusts_10m": 12, "temperature_2m": -3, "relative_humidity_2m": 80},
        "hourly": {"time": [t0 + i * 3600 for i in range(4)],
                   "cloud_cover": [20, 30, 40, 50],
                   "precipitation_probability": [0, 10, 60, 0],
                   "wind_gusts_10m": [12, 14, 16, 18]},
    }
    snap = snapshot_from_open_meteo(data, now=NIGHT)
    assert snap["cloud"] == 20 and snap["gust"] == 12
    assert len(snap["hours"]) == 4
    assert snap["hours"][2]["rain_pct"] == 60


def test_battery_low_closes_then_shuts_down():
    pod = Pod()
    pod.run(3)
    pod.ctl.request("open", now=pod.t)
    pod.run(5)
    pod.sim.set({"battery_low": True})
    pod.run(8)
    assert pod.lid == "closed"
    assert pod.hw.shutdown_requested


def test_battery_low_refuses_open_and_clears_manual_intent():
    pod = Pod(shutdown_on_battery_low=False)
    pod.run(3)
    assert pod.ctl.request("open", now=pod.t)[0]
    pod.run(5)
    pod.hw.battery_low = True
    current = pod.ctl.step(pod.t)
    assert current["pico"]["lid"] == "open"
    assert not current["observing_ok"]
    assert not pod.ctl.request("open", now=pod.t)[0]
    pod.run(8)
    assert pod.lid == "closed"
    pod.hw.battery_low = False
    pod.run(20)
    assert pod.lid == "closed"


def test_seestar_charging_paused_while_lid_moves_and_fan_thermostat():
    pod = Pod()
    pod.run(3)
    assert pod.hw.relays["seestar"]
    pod.ctl.request("open", now=pod.t)
    seen_off = False
    for _ in range(40):
        pod.run(0.1)
        if pod.lid in ("opening",) and not pod.hw.relays["seestar"]:
            seen_off = True
    assert seen_off
    pod.run(3)
    assert pod.hw.relays["seestar"]
    pod.hw.inside = (35.0, 30.0)
    pod.run(11)
    assert pod.hw.relays["fan"]
    pod.hw.inside = (25.0, 30.0)
    pod.run(11)
    assert not pod.hw.relays["fan"]


def test_seestar_auto_power_on_presses_and_gives_up():
    pod = Pod(mode="auto")
    pod.cfg["seestar"].update(host="192.168.1.50", auto_power_on=True, max_tries_per_night=2,
                              boot_wait_s=90)
    pod.hw.seestar_on = False
    pod.run(15 * 60, step_ms=500)
    assert len(pod.link.pico.presses) == 2
    assert pod.link.pico.presses == [2000, 2000]


def test_seestar_auto_power_on_does_not_press_on_low_battery():
    pod = Pod(mode="auto", shutdown_on_battery_low=False)
    pod.cfg["seestar"].update(host="simulated", auto_power_on=True)
    pod.hw.seestar_on = False
    pod.hw.battery_low = True
    pod.run(5 * 60, step_ms=500)
    assert pod.link.pico.presses == []


def test_demo_cycles():
    pod = Pod(mode="demo")
    pod.ctl.demo_started = pod.t
    pod.run(30)
    assert pod.lid == "open"
    assert pod.ctl.summary["lights"] == "demo"
    pod.run(25)
    assert pod.lid == "closed"


def test_lights_scenes():
    assert lights.scene({"lid": "open"}) == "observing"
    assert lights.scene({"lid": "closing", "reasons": ["rain"]}) == "rain"
    assert lights.scene({"lid": "closed", "fault": "x"}) == "fault"
    frame = lights.limit(lights.frame("rain", 10, 0.0), 0.33)
    assert len(frame) == 10 and all(max(c) <= 85 for c in frame)
    assert lights.frame("observing", 5, 0, True) == [(0, 0, 0)] * 5


def test_sht45_decode_and_crc():
    assert sht_crc(bytes([0xBE, 0xEF])) == 0x92      # Sensirion datasheet example
    raw_t, raw_rh = 0x6666, 0x8000
    data = bytes([raw_t >> 8, raw_t & 0xFF, sht_crc(bytes([raw_t >> 8, raw_t & 0xFF])),
                  raw_rh >> 8, raw_rh & 0xFF, sht_crc(bytes([raw_rh >> 8, raw_rh & 0xFF]))])
    t, rh = sht_decode(data)
    assert t == pytest.approx(-45 + 175 * 0x6666 / 65535, abs=0.01)
    assert rh == pytest.approx(-6 + 125 * 0.5, abs=0.1)
    bad = bytes([data[0], data[1], data[2] ^ 1]) + data[3:]
    assert sht_decode(bad) is None
    assert dew_point_c(20.0, 50.0) == pytest.approx(9.3, abs=0.2)


def test_parse_status_rejects_junk():
    assert link.parse_status("hello") is None
    assert link.parse_status("ST homed=x lid=open") is None


def test_truncated_status_does_not_replace_last_good_reading():
    pod = Pod()
    pod.run(3)
    original = pod.link.get_status()
    assert original["lid"] == "closed"
    pod.link.handle_line("ST lid=open homed=1")
    assert pod.link.get_status() == original


def test_web_page_and_pin():
    from podctl.web import PodServer
    pod = Pod()
    pod.run(3)
    lock = threading.Lock()
    server = PodServer(pod.ctl, lock, 0, pin="2468", sim=pod.sim)
    server.port = server.httpd.server_address[1]
    server.serve_in_background()
    base = "http://127.0.0.1:%d" % server.port
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "Telescope Net pod" in page
        assert 'id="pressMs" type="number" value="2000"' in page
        st = json.loads(urllib.request.urlopen(base + "/api/status").read())
        assert st["pico"]["lid"] == "closed" and st["pin_required"]
        req = urllib.request.Request(base + "/api/action", data=b'{"action":"open"}',
                                     headers={"Content-Type": "application/json"}, method="POST")
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        assert err.value.code == 403
        req.add_header("X-Pod-Pin", "2468")
        assert json.loads(urllib.request.urlopen(req).read())["ok"]
        safe = json.loads(urllib.request.urlopen(base + "/api/v1/safetymonitor/0/issafe").read())
        assert safe["Value"] is False and safe["ErrorNumber"] == 0
    finally:
        server.shutdown()
        server.httpd.server_close()


def test_real_hardware_reads_raw_pin_levels():
    """gpiozero reports a grounded pull-up input as value 1; the RG-9 and
    battery-low contacts are wired active-low, so the readers use the raw
    level. Runs only where gpiozero is installed (its mock pins, no Pi)."""
    pytest.importorskip("gpiozero")
    from gpiozero import Device
    from gpiozero.pins.mock import MockFactory

    from podctl.hw import RealHardware

    old = Device.pin_factory
    Device.pin_factory = MockFactory()
    try:
        cfg = config_mod.load()
        hw = RealHardware(cfg)
        rain = Device.pin_factory.pin(cfg["pins"]["rain"])
        batt = Device.pin_factory.pin(cfg["pins"]["battery_low"])
        assert not hw.read_rain() and not hw.read_battery_low()
        rain.drive_low()
        batt.drive_low()
        assert hw.read_rain() and hw.read_battery_low()
    finally:
        Device.pin_factory.close()
        Device.pin_factory = old
