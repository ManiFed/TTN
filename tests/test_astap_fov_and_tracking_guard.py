#!/usr/bin/env python3
"""ASTAP gets an explicit -fov; tracking refuses mid-slew with a clear 409;
pointing-WCS flux rejections carry the solve failure."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
from astropy.io import fits

import src.dashboard as dash
import src.photometry as phot


class AstapFovTests(unittest.TestCase):
    def _cmd(self, **kw):
        with patch("src.photometry.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            phot._run_astap_unlocked("x.fits", 10.0, 20.0, "astap", 10, **kw)
        return run.call_args[0][0]

    def test_fov_flag_added_when_known(self):
        cmd = self._cmd(fov_deg=0.7176)
        self.assertEqual(cmd[cmd.index("-fov") + 1], "0.7176")

    def test_no_fov_flag_by_default(self):
        self.assertNotIn("-fov", self._cmd())

    def test_absurd_fov_ignored(self):
        self.assertNotIn("-fov", self._cmd(fov_deg=0.0))
        self.assertNotIn("-fov", self._cmd(fov_deg=500.0))

    def test_image_height_fov_from_header(self):
        with tempfile.NamedTemporaryFile(suffix=".fits") as tmp:
            fits.PrimaryHDU(np.zeros((1080, 1920), dtype="f4")).writeto(
                tmp.name, overwrite=True)
            self.assertAlmostEqual(
                phot._image_height_fov_deg(tmp.name, 2.393), 0.7179, places=3)
            self.assertIsNone(phot._image_height_fov_deg(tmp.name, None))
            self.assertIsNone(phot._image_height_fov_deg(tmp.name, 0))
        self.assertIsNone(phot._image_height_fov_deg("/no/such.fits", 2.4))


class TrackingGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = dash.app.test_client()

    def test_slewing_returns_409_without_calling_setter(self):
        tel = MagicMock()
        tel.is_slewing.return_value = True
        with patch.object(dash, "_tel", tel):
            resp = self.client.post("/api/telescope/tracking",
                                    json={"enabled": True})
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.get_json()["retryable"])
        tel.set_tracking.assert_not_called()

    def test_idle_sets_tracking(self):
        tel = MagicMock()
        tel.is_slewing.return_value = False
        with patch.object(dash, "_tel", tel), \
                patch.object(dash, "_sync_mount_site_time"):
            resp = self.client.post("/api/telescope/tracking",
                                    json={"enabled": True})
        self.assertEqual(resp.status_code, 200)
        tel.set_tracking.assert_called_once_with(True)

    def test_failure_returns_generic_error_without_exception_details(self):
        tel = MagicMock()
        tel.is_slewing.return_value = False
        tel.set_tracking.side_effect = RuntimeError("ErrorNumber 1279")
        with patch.object(dash, "_tel", tel):
            resp = self.client.post("/api/telescope/tracking",
                                    json={"enabled": True})
        self.assertEqual(resp.status_code, 500)
        body = resp.get_json()
        self.assertEqual(body["error"], "Unable to set telescope tracking")
        self.assertNotIn("detail", body)
        self.assertNotIn("1279", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
