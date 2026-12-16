"""Weather from Open-Meteo, and the cloud rule from the electronics plan.

  * Over 70% cloud: pause observing, leave the lid open for gaps.
  * 90% or more for 45 minutes, with the next 2 hours as cloudy: close.
    Reopen once it's under 70% for 20 minutes.
  * 50% or more chance of rain in the next hour: close.
  * Gusts over the limit now or in the next hour: close.
  * No fresh forecast: don't open; very old forecast: close.

Open-Meteo is free and needs no account. Its cloud figure is a model
estimate for the area, so the numbers are settings to tune after real nights.
"""

import json
import time
import urllib.parse
import urllib.request

API = "https://api.open-meteo.com/v1/forecast"


def fetch_open_meteo(lat, lon, timeout=15):
    """Returns a snapshot dict: now values plus the next few hours."""
    query = urllib.parse.urlencode({
        "latitude": "%.4f" % lat,
        "longitude": "%.4f" % lon,
        "current": "cloud_cover,precipitation,wind_gusts_10m,temperature_2m,relative_humidity_2m",
        "hourly": "cloud_cover,precipitation_probability,wind_gusts_10m",
        "forecast_hours": 4,
        "timeformat": "unixtime",
        "timezone": "UTC",
        "wind_speed_unit": "kmh",
    })
    req = urllib.request.Request(API + "?" + query, headers={"User-Agent": "ttn-pod1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - fixed https URL
        data = json.load(resp)
    return snapshot_from_open_meteo(data)


def snapshot_from_open_meteo(data, now=None):
    now = time.time() if now is None else now
    cur = data.get("current", {})
    hourly = data.get("hourly", {})
    hours = []
    for i, t in enumerate(hourly.get("time", [])):
        hours.append({
            "time": t,
            "cloud": _get(hourly, "cloud_cover", i),
            "rain_pct": _get(hourly, "precipitation_probability", i),
            "gust": _get(hourly, "wind_gusts_10m", i),
        })
    return {
        "fetched": now,
        "cloud": cur.get("cloud_cover"),
        "precip_mm": cur.get("precipitation"),
        "gust": cur.get("wind_gusts_10m"),
        "temp_c": cur.get("temperature_2m"),
        "rh": cur.get("relative_humidity_2m"),
        "hours": hours,
    }


def _get(hourly, key, i):
    values = hourly.get(key) or []
    return values[i] if i < len(values) else None


def _hours_between(snap, start, end):
    """Hourly entries whose hour overlaps [start, end)."""
    return [h for h in snap.get("hours", [])
            if h["time"] is not None and h["time"] + 3600 > start and h["time"] < end]


class CloudRule:
    """Turns weather snapshots into open / pause / close, with the timers."""

    def __init__(self, wcfg):
        self.w = wcfg
        self.cloudy_since = None
        self.clear_since = None
        self.closed_for_clouds = False

    def verdict(self, snap, now=None):
        now = time.time() if now is None else now
        w = self.w
        v = {"ok_to_open": False, "pause": False, "close": False,
             "reasons": [], "cloud": None, "rain_pct": None, "gust": None, "age_min": None}
        if not snap:
            self.cloudy_since = self.clear_since = None
            v["reasons"].append("no forecast yet")
            return v
        age_min = (now - snap["fetched"]) / 60.0
        v["age_min"] = round(age_min, 1)
        if age_min > w["stale_close_min"]:
            self.cloudy_since = self.clear_since = None
            v["close"] = True
            v["reasons"].append("forecast too old")
            return v
        if age_min > w["stale_min"]:
            self.cloudy_since = self.clear_since = None
            v["reasons"].append("forecast getting old")
            return v

        cloud = snap.get("cloud")
        v["cloud"] = cloud
        next_hour = _hours_between(snap, now, now + 3600)
        next_two = _hours_between(snap, now, now + 2 * 3600)

        rain_vals = [h["rain_pct"] for h in next_hour if h["rain_pct"] is not None]
        rain_pct = max(rain_vals) if rain_vals else None
        v["rain_pct"] = rain_pct
        gust_vals = [h["gust"] for h in next_hour if h["gust"] is not None]
        if snap.get("gust") is not None:
            gust_vals.append(snap["gust"])
        gust = max(gust_vals) if gust_vals else None
        v["gust"] = gust

        if cloud is None:
            v["reasons"].append("no cloud figure")

        # Cloud timers.
        if cloud is not None and cloud >= w["close_cloud_pct"]:
            if self.cloudy_since is None:
                self.cloudy_since = now
        else:
            self.cloudy_since = None
        if cloud is not None and cloud < w["reopen_below_pct"]:
            if self.clear_since is None:
                self.clear_since = now
        else:
            self.clear_since = None

        future = [h["cloud"] for h in next_two if h["cloud"] is not None]
        stays_cloudy = bool(future) and min(future) >= w["close_cloud_pct"]
        if (not self.closed_for_clouds and self.cloudy_since is not None
                and now - self.cloudy_since >= w["close_cloud_min"] * 60 and stays_cloudy):
            self.closed_for_clouds = True
        if (self.closed_for_clouds and self.clear_since is not None
                and now - self.clear_since >= w["reopen_clear_min"] * 60):
            self.closed_for_clouds = False

        if self.closed_for_clouds:
            v["close"] = True
            v["reasons"].append("overcast, and the next 2 hours look the same")
        if rain_pct is not None and rain_pct >= w["rain_close_pct"]:
            v["close"] = True
            v["reasons"].append("%d%% chance of rain in the next hour" % rain_pct)
        if gust is not None and gust > w["gust_close_kmh"]:
            v["close"] = True
            v["reasons"].append("gusts %d km/h" % gust)
        if cloud is not None and cloud > w["pause_cloud_pct"]:
            v["pause"] = True
            if not v["close"]:
                v["reasons"].append("%d%% cloud: observing paused" % cloud)
        v["ok_to_open"] = cloud is not None and not v["close"]
        return v


class Weather:
    """Fetches in the background on a timer; hands out the latest snapshot."""

    def __init__(self, cfg, fetcher=None):
        self.cfg = cfg
        self.fetcher = fetcher or fetch_open_meteo
        self.snapshot = None
        self.last_try = 0.0
        self.last_error = ""
        self.rule = CloudRule(cfg["weather"])

    def refresh_if_due(self, now=None):
        now = time.time() if now is None else now
        if self.cfg["latitude"] is None or self.cfg["longitude"] is None:
            self.last_error = "set latitude and longitude in the config"
            return
        failed_recently = self.last_error and now - self.last_try < 120
        due = self.snapshot is None or now - self.snapshot["fetched"] >= self.cfg["weather"]["refresh_min"] * 60
        if not due or failed_recently:
            return
        self.last_try = now
        try:
            self.snapshot = self.fetcher(self.cfg["latitude"], self.cfg["longitude"])
            self.last_error = ""
        except Exception as exc:  # network down, bad answer: stay closed-safe
            self.last_error = str(exc)[:120]

    def verdict(self, now=None):
        return self.rule.verdict(self.snapshot, now)


class FakeWeather:
    """Weather you set by hand, for the simulator and tests."""

    def __init__(self, cfg, cloud=10, rain_pct=0, gust=5):
        self.cfg = cfg
        self.cloud = cloud
        self.rain_pct = rain_pct
        self.gust = gust
        self.age_min = 0.0          # how old the pretend forecast is
        self.last_error = ""
        self.rule = CloudRule(cfg["weather"])

    def snapshot_now(self, now):
        base = int(now // 3600 * 3600)
        return {"fetched": now - self.age_min * 60, "cloud": self.cloud, "precip_mm": 0, "gust": self.gust,
                "temp_c": 5, "rh": 70,
                "hours": [{"time": base + i * 3600, "cloud": self.cloud,
                           "rain_pct": self.rain_pct, "gust": self.gust} for i in range(4)]}

    @property
    def snapshot(self):
        return self.snapshot_now(time.time())

    def refresh_if_due(self, now=None):
        pass

    def verdict(self, now=None):
        now = time.time() if now is None else now
        return self.rule.verdict(self.snapshot_now(now), now)
