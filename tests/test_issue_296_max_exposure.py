#!/usr/bin/env python3
"""Regression tests for issue #296.

On Starfront 2026-12-11, MCP ``node_expose`` (POST /api/camera/expose)
accepted and captured a 60 s frame although the node config set
``photometry.max_exposure_s: 30``.  The endpoint now rejects any single
exposure longer than the configured cap with a structured 400 error.
"""

import pathlib
import tempfile
import time
import unittest

from src import dashboard


class _FakeCam:
    def __init__(self):
        self.expose_calls = []

    def set_binning(self, *_a, **_k):
        pass

    def expose(self, *_a, **kwargs):
        self.expose_calls.append(kwargs.get("duration"))

    def abort_exposure(self):
        pass

    def ccd_temperature(self):
        return -10.0

    def image_array(self):
        return [[1.0]]


def _fake_capture_image(fits_path=None, exp_dur=None, target=None):
    if fits_path:
        pathlib.Path(fits_path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(fits_path).write_text("fake-fits")
    return "ZmFrZQ=="


class MaxExposureLimitTest(unittest.TestCase):
    def setUp(self):
        dashboard.app.testing = True
        self.client = dashboard.app.test_client()
        self._prev = {
            "_cam": dashboard._cam,
            "_tel": dashboard._tel,
            "_capture_image": dashboard._capture_image,
            "_enqueue_photometry": dashboard._enqueue_photometry,
            "_load_config": dashboard._load_config,
            "_store_history_image": dashboard._store_history_image,
        }
        self._prev_camera_state = dict(dashboard._state["camera"])
        self._tmp = tempfile.TemporaryDirectory()
        self.max_exposure_s = 30
        dashboard._load_config = lambda: {
            "photometry": {
                "fits_export": {"export_dir": self._tmp.name},
                "max_exposure_s": self.max_exposure_s,
            },
        }
        dashboard._capture_image = _fake_capture_image
        dashboard._enqueue_photometry = lambda *a, **k: None
        # Keep accepted captures out of the checkout's data/camera_history.json
        # and data/images/ (CodeRabbit review on #299).
        dashboard._store_history_image = lambda *a, **k: "img_test"
        dashboard._tel = None
        self.cam = _FakeCam()
        dashboard._cam = self.cam
        with dashboard._state_lock:
            dashboard._state["camera"].update({
                "exposing": False, "exposure_start_ts": None,
                "exposure_duration": None, "error": None,
            })

    def tearDown(self):
        self._wait_until_idle()
        for k, v in self._prev.items():
            setattr(dashboard, k, v)
        with dashboard._state_lock:
            dashboard._state["camera"].update(self._prev_camera_state)
        dashboard._expose_cancel.clear()
        self._tmp.cleanup()

    def _wait_until_idle(self, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with dashboard._state_lock:
                if not dashboard._state["camera"]["exposing"]:
                    return True
            time.sleep(0.02)
        return False

    def test_within_limit_exposure_is_accepted(self):
        for body in ({"seconds": 10}, {"duration": 30}, {"seconds": 30}):
            with self.subTest(body=body):
                resp = self.client.post("/api/camera/expose", json=body)
                self.assertEqual(resp.status_code, 200, resp.get_json())
                self.assertTrue(self._wait_until_idle())

    def test_over_limit_exposure_is_rejected(self):
        # The Starfront case: 60 s requested via the MCP "seconds" key.
        resp = self.client.post("/api/camera/expose", json={"seconds": 60})
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertIs(data["ok"], False)
        self.assertEqual(data["code"], "exposure_exceeds_max")
        self.assertEqual(data["requested_exposure_s"], 60.0)
        self.assertEqual(data["max_exposure_s"], 30.0)
        self.assertIn("max_exposure_s", data["error"])
        self.assertEqual(self.cam.expose_calls, [],
                         "rejected request must not touch the camera")
        with dashboard._state_lock:
            self.assertFalse(dashboard._state["camera"]["exposing"],
                             "rejected request must not hold the capture latch")

    def test_over_limit_via_duration_key_is_rejected(self):
        resp = self.client.post("/api/camera/expose", json={"duration": 60})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["code"], "exposure_exceeds_max")

    def test_limit_follows_config(self):
        self.max_exposure_s = 120
        resp = self.client.post("/api/camera/expose", json={"seconds": 60})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(self._wait_until_idle())

    def test_invalid_configured_limit_falls_back_to_default(self):
        for bad in ("abc", 0, -5, float("nan")):
            with self.subTest(bad=bad):
                self.max_exposure_s = bad
                self.assertEqual(dashboard._configured_max_exposure_s(), 30.0)

    def test_non_finite_duration_is_rejected(self):
        resp = self.client.post("/api/camera/expose",
                                data='{"seconds": Infinity}',
                                content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data["code"], "exposure_exceeds_max")
        self.assertIsNone(data["requested_exposure_s"])


if __name__ == "__main__":
    unittest.main()
