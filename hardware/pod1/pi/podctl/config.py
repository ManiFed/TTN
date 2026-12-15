"""Settings for the Pi side of the pod.

Defaults live here. Put your own values in a JSON file (see
config.example.json) and pass it with --config; anything you leave out keeps
its default.
"""

import copy
import json

DEFAULTS = {
    # Where the pod is. Needed for night time and the weather. Decimal
    # degrees, west negative. The pod refuses to run "auto" without them.
    "latitude": None,
    "longitude": None,

    "serial_port": "/dev/serial0",
    "baud": 115200,

    "web_port": 8080,
    # If set, the page's buttons ask for this PIN once per browser.
    "web_pin": "",

    # "manual": the lid moves only when you press Open or Close.
    # "auto":   the lid opens at night when the weather is good.
    "start_mode": "manual",

    # Auto mode treats it as night when the sun is below this.
    "night_sun_below_deg": -12.0,

    # After the lid guard closes on its own (rain, power, silent Pi), auto
    # mode waits this long after everything is clear before asking again.
    "reopen_delay_min": 10,

    "weather": {
        "refresh_min": 10,
        "stale_min": 45,           # older than this: don't open
        "stale_close_min": 60,     # older than this: close
        "pause_cloud_pct": 70,     # above: pause observing, lid stays open
        "close_cloud_pct": 90,     # at or above for close_cloud_min, with the
        "close_cloud_min": 45,     # next 2 hours as cloudy: close
        "reopen_below_pct": 70,    # under this for reopen_clear_min: reopen
        "reopen_clear_min": 20,
        "rain_close_pct": 50,      # rain chance in the next hour: close
        "gust_close_kmh": 40,      # wind gusts now or next hour: close
    },

    "inside": {
        "read_every_s": 10,
        "dew_margin_c": 2.0,       # inside temp within this of the dew point: close
        "rh_close_pct": 92,
        "too_hot_c": 45,
        "too_cold_c": -10,
        "fan_on_c": 30,
        "fan_off_c": 26,
        "fan_min_c": 5,            # never run the fan below this
    },

    "seestar": {
        # Used only to check whether the Seestar is switched on.
        "host": "",
        "port": 4700,
        # Leave off until the bench test finds a press that turns it on.
        "auto_power_on": False,
        "press_ms": 1000,
        "boot_wait_s": 90,
        "max_tries_per_night": 2,
        # Pause Seestar charging while the lid moves (power budget).
        "pause_charging_while_moving": True,
    },

    "leds": {
        "count": 60,
        "brightness": 0.33,        # keeps a 1 m strip near 1.2 A
        "gpio": 18,
        "order": "GRB",            # SK6812 and WS2812B strips are GRB
        "dark_while_observing": True,
    },

    "demo": {
        "open_s": 40,
        "closed_s": 20,
    },

    "pins": {
        "relay_seestar": 17,
        "relay_fan": 27,
        "relay_spare": 22,
        "rain": 23,
        "battery_low": 24,
    },
    # The DRC-100A's battery-low contact closes to ground (reads 0) when the
    # battery is low. If the bench test shows the opposite, set False.
    "battery_low_reads_low": True,
    "shutdown_on_battery_low": True,
}


def _merge(base, extra):
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def load(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    if path:
        with open(path, encoding="utf-8") as f:
            _merge(cfg, json.load(f))
    return cfg
