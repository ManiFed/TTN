#!/usr/bin/env python3
"""Manual fits_export frames must reach photometry (issue #70).

Also covers issue #89 (target name / AUID override for Manual RA frames),
issue #79 (ASTAP fail + fallback WCS must still reach VSP when override/AUID
is set; measured=None must not be reported as override-ignored),
and issue #87 (AAVSO WebObs HTTP status+body logging).
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import src.dashboard as dash


class FitsAlreadyPhotometeredTest(unittest.TestCase):
    def test_detects_enriched_export(self):
        from astropy.io import fits
        import numpy as np
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "enriched.fits")
            hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
            hdu.header["SWCREATE"] = "The Telescope Net Node node_x"
            hdu.header["DATE-BLD"] = "2026-09-08T00:00:00Z"
            hdu.header["HISTORY"] = "Differential photometry: mag=10.0+/-0.01 snr=50 quality=ok"
            hdu.writeto(path)
            self.assertTrue(dash._fits_already_photometered(path))

    def test_manual_frame_not_marked(self):
        from astropy.io import fits
        import numpy as np
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "manual.fits")
            hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
            hdu.header["OBJECT"] = "Manual RA 15.8h"
            hdu.writeto(path)
            self.assertFalse(dash._fits_already_photometered(path))


class PhotometryEnqueueApiTest(unittest.TestCase):
    def test_enqueue_accepts_fits_export_path(self):
        from astropy.io import fits
        import numpy as np
        client = dash.app.test_client()
        with tempfile.TemporaryDirectory() as td:
            export = os.path.join(td, "fits_export", dash._fits_export_night_utc())
            os.makedirs(export)
            path = os.path.join(export, "Manual.fits")
            fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32)).writeto(path)
            enqueued = []
            with patch.object(dash, "_fits_export_dir", return_value=os.path.join(td, "fits_export")), \
                 patch.object(dash, "_enqueue_photometry",
                              side_effect=lambda p, target_name=None, auid=None:
                                  enqueued.append((p, target_name, auid))):
                resp = client.post("/api/photometry/enqueue", json={"path": path})
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.get_json()["ok"])
            self.assertEqual(enqueued, [(os.path.realpath(path), None, None)])

    def test_enqueue_rejects_outside_roots(self):
        from astropy.io import fits
        import numpy as np
        client = dash.app.test_client()
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "elsewhere.fits")
            fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32)).writeto(path)
            with patch.object(dash, "_fits_export_dir", return_value=os.path.join(td, "fits_export")):
                resp = client.post("/api/photometry/enqueue", json={"path": path})
            self.assertEqual(resp.status_code, 403)


class OnNewFitsExportSkipTest(unittest.TestCase):
    def test_skips_photometered_exports(self):
        called = []
        with patch.object(dash, "_fits_already_photometered", return_value=True), \
             patch.object(dash, "_on_new_fits", side_effect=lambda info: called.append(info)):
            dash._on_new_fits_export({"path": "/tmp/x.fits"})
        self.assertEqual(called, [])

    def test_forwards_manual_frames(self):
        called = []
        with patch.object(dash, "_fits_already_photometered", return_value=False), \
             patch.object(dash, "_on_new_fits", side_effect=lambda info: called.append(info)):
            dash._on_new_fits_export({"path": "/tmp/manual.fits"})
        self.assertEqual(len(called), 1)


class CommissioningEvidenceWiringTest(unittest.TestCase):
    """Issue #88: commissioning's science_frame evidence must fire whichever
    path (MyWorks primary watcher or fits_export) legitimately ingests the
    first real science FITS — not just the primary watch path."""

    def test_fits_export_only_frame_flips_science_frame_ok(self):
        from astropy.io import fits
        import numpy as np

        with tempfile.TemporaryDirectory() as td:
            export_dir = os.path.join(td, "fits_export")
            date_dir = os.path.join(export_dir, "2026-09-13")
            os.makedirs(date_dir)
            path = os.path.join(date_dir, "manual.fits")
            hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
            hdu.header["OBJECT"] = "Manual RA 15.8h"
            hdu.writeto(path)

            calls = []

            class _FakeCommissioning:
                def observe_fits(self, fits_path, source="unknown"):
                    calls.append((fits_path, source))

            with patch.object(dash, "_fits_export_dir", return_value=export_dir), \
                 patch.object(dash, "_commissioning", _FakeCommissioning()), \
                 patch.object(dash, "_enqueue_photometry"):
                dash._on_new_fits_export({"path": path, "header": {}})

            # observe_fits is dispatched on a background thread; give it a
            # moment to land before asserting.
            import time as _time
            for _ in range(50):
                if calls:
                    break
                _time.sleep(0.02)

            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0], (path, "fits_export"))

    def test_myworks_frame_still_reports_myworks_source(self):
        from astropy.io import fits
        import numpy as np

        with tempfile.TemporaryDirectory() as td:
            watch_dir = os.path.join(td, "myworks")
            os.makedirs(watch_dir)
            path = os.path.join(watch_dir, "science.fits")
            hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
            hdu.writeto(path)

            calls = []

            class _FakeCommissioning:
                def observe_fits(self, fits_path, source="unknown"):
                    calls.append((fits_path, source))

            with dash._state_lock:
                dash._state["image_watcher"]["watch_path"] = watch_dir
            try:
                with patch.object(dash, "_fits_export_dir",
                                   return_value=os.path.join(td, "fits_export")), \
                     patch.object(dash, "_commissioning", _FakeCommissioning()), \
                     patch.object(dash, "_enqueue_photometry"):
                    dash._on_new_fits({"path": path, "header": {}, "size_kb": 1.0})

                import time as _time
                for _ in range(50):
                    if calls:
                        break
                    _time.sleep(0.02)

                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0], (path, "myworks"))
            finally:
                with dash._state_lock:
                    dash._state["image_watcher"]["watch_path"] = ""

    def test_enhanced_reexport_does_not_spuriously_reinvoke(self):
        """The dedup filter that stops fits_export watching its own output
        must still short-circuit before commissioning is ever notified for
        that re-export — the original ingest already reported it."""
        called = []
        with patch.object(dash, "_fits_already_photometered", return_value=True), \
             patch.object(dash, "_notify_commissioning_fits",
                           side_effect=lambda p: called.append(p)), \
             patch.object(dash, "_on_new_fits",
                           side_effect=lambda info: called.append(info)):
            dash._on_new_fits_export({"path": "/tmp/enhanced.fits"})
        self.assertEqual(called, [])


class PhotometryTargetOverrideApiTest(unittest.TestCase):
    """Issue #89: MCP/manual photometry must accept target name / AUID override."""

    def test_enqueue_passes_target_name_override(self):
        from astropy.io import fits
        import numpy as np
        client = dash.app.test_client()
        with tempfile.TemporaryDirectory() as td:
            export = os.path.join(td, "fits_export", dash._fits_export_night_utc())
            os.makedirs(export)
            path = os.path.join(export, "Manual_RA.fits")
            hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
            hdu.header["OBJECT"] = "Manual RA 21.7147h"
            hdu.writeto(path)
            enqueued = []
            with patch.object(dash, "_fits_export_dir",
                              return_value=os.path.join(td, "fits_export")), \
                 patch.object(dash, "_enqueue_photometry",
                              side_effect=lambda p, target_name=None, auid=None:
                                  enqueued.append((p, target_name, auid))):
                resp = client.post("/api/photometry/enqueue", json={
                    "path": path,
                    "target_name": "SS Cyg",
                    "auid": "000-BCP-220",
                })
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["target_name"], "SS Cyg")
            self.assertEqual(body["auid"], "000-BCP-220")
            self.assertEqual(
                enqueued,
                [(os.path.realpath(path), "SS Cyg", "000-BCP-220")],
            )

    def test_enqueue_accepts_auid_alone(self):
        from astropy.io import fits
        import numpy as np
        client = dash.app.test_client()
        with tempfile.TemporaryDirectory() as td:
            export = os.path.join(td, "fits_export", dash._fits_export_night_utc())
            os.makedirs(export)
            path = os.path.join(export, "Manual.fits")
            fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32)).writeto(path)
            enqueued = []
            with patch.object(dash, "_fits_export_dir",
                              return_value=os.path.join(td, "fits_export")), \
                 patch.object(dash, "_enqueue_photometry",
                              side_effect=lambda p, target_name=None, auid=None:
                                  enqueued.append((p, target_name, auid))):
                resp = client.post("/api/photometry/enqueue", json={
                    "path": path, "auid": "000-BCP-220",
                })
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertEqual(body["target_name"], "000-BCP-220")
            self.assertEqual(body["auid"], "000-BCP-220")
            self.assertEqual(
                enqueued,
                [(os.path.realpath(path), "000-BCP-220", "000-BCP-220")],
            )

    def test_enqueue_job_dict_carries_override(self):
        got = []

        class _Q:
            def put_nowait(self, job):
                got.append(job)

            def qsize(self):
                return len(got)

        with patch.object(dash, "_phot_queue", _Q()):
            dash._enqueue_photometry("/tmp/x.fits", target_name="SS Cyg")
        self.assertEqual(got, [{"path": "/tmp/x.fits", "target_name": "SS Cyg"}])

    def test_run_photometry_bg_injects_override_and_refuses_mismatch(self):
        calls = []

        def fake_pipeline_ex(fits_path, cfg):
            calls.append(cfg["photometry"]["target"]["name"])
            return ({
                "target_name": "Manual RA 21.7147h",
                "magnitude": 1.0,
                "uncertainty": 0.1,
                "snr": 10,
                "quality_flag": "poor",
                "bjd": 2460000.5,
                "sky_mag": None,
            }, None)

        with patch.object(dash, "_load_config", return_value={"photometry": {}}), \
             patch("src.photometry.run_pipeline_ex", side_effect=fake_pipeline_ex):
            with dash._state_lock:
                dash._state["photometry"]["last_result"] = "sentinel"
            dash._run_photometry_bg("/tmp/manual.fits", target_name="SS Cyg")
            with dash._state_lock:
                self.assertIsNone(dash._state["photometry"]["last_result"])
        self.assertEqual(calls, ["SS Cyg"])

    def test_run_photometry_bg_measured_none_is_not_override_ignored(self):
        """Issue #79: pipeline None after override must not look like ignore."""
        events = []

        def fake_pipeline_ex(fits_path, cfg):
            self.assertEqual(cfg["photometry"]["target"]["name"], "SS Cyg")
            self.assertEqual(cfg["photometry"]["target"]["auid"], "000-BCP-220")
            # Stale coords must be cleared on per-frame override.
            self.assertNotIn("ra_deg", cfg["photometry"]["target"])
            self.assertNotIn("dec_deg", cfg["photometry"]["target"])
            return None, {
                "stage": "zero_point",
                "reason_code": "no_zero_point",
                "message": "no usable comparison stars",
                "target_name": "SS Cyg",
            }

        class _Tel:
            def event(self, name, severity="info", detail=None):
                events.append((name, severity, detail))

        with patch.object(dash, "_load_config", return_value={
                "photometry": {
                    "target": {"name": "", "ra_deg": 10.0, "dec_deg": 20.0},
                },
             }), \
             patch("src.photometry.run_pipeline_ex", side_effect=fake_pipeline_ex), \
             patch.object(dash, "_telemetry", _Tel()):
            with dash._state_lock:
                dash._state["photometry"]["last_result"] = "sentinel"
                dash._state["photometry"]["last_rejection"] = None
            dash._run_photometry_bg(
                "/tmp/manual.fits",
                target_name="SS Cyg",
                auid="000-BCP-220",
            )
            with dash._state_lock:
                self.assertIsNone(dash._state["photometry"]["last_result"])
                rej = dash._state["photometry"]["last_rejection"]
        self.assertIsNotNone(rej)
        self.assertEqual(rej["reason_code"], "no_zero_point")
        self.assertFalse(
            any(name == "photometry_override_ignored" for name, *_ in events),
            events,
        )

    def test_frame_has_target_recognizes_auid(self):
        cfg = {"photometry": {"target": {"auid": "000-BCP-220"}}}
        self.assertTrue(dash._frame_has_target("/nonexistent.fits", cfg))

    def test_enqueue_job_dict_carries_name_and_auid(self):
        got = []

        class _Q:
            def put_nowait(self, job):
                got.append(job)

            def qsize(self):
                return len(got)

        with patch.object(dash, "_phot_queue", _Q()):
            dash._enqueue_photometry(
                "/tmp/x.fits", target_name="SS Cyg", auid="000-BCP-220")
        self.assertEqual(
            got,
            [{"path": "/tmp/x.fits", "target_name": "SS Cyg", "auid": "000-BCP-220"}],
        )

    def test_api_expose_source_reads_target_override_keys(self):
        import inspect
        src = inspect.getsource(dash.api_expose)
        self.assertIn("target_name", src)
        self.assertIn("auid", src)
        self.assertIn("expose_target", src)


class PhotometryConfigAuidOverrideTest(unittest.TestCase):
    def _write_manual_fits(self, td):
        from astropy.io import fits
        import numpy as np
        path = os.path.join(td, "manual.fits")
        hdu = fits.PrimaryHDU(np.zeros((32, 32), dtype=np.float32))
        hdu.header["OBJECT"] = "Manual RA 21.7147h"
        hdu.header["RA"] = 325.72
        hdu.header["DEC"] = 43.58
        hdu.header["IMAGETYP"] = "LIGHT"
        hdu.writeto(path)
        return path

    def test_pipeline_prefers_config_name_over_fits_object(self):
        from src import photometry as phot
        with tempfile.TemporaryDirectory() as td:
            path = self._write_manual_fits(td)
            cfg = {"photometry": {
                "target": {"name": "SS Cyg", "auid": "000-BCP-220"},
                "solver": "none",
            }}
            with patch.object(phot, "_ensure_wcs", return_value=""):
                _meas, rej = phot.run_pipeline_ex(path, cfg)
            self.assertIsNotNone(rej)
            self.assertEqual(rej.get("target_name"), "SS Cyg")

    def test_pipeline_uses_auid_when_name_absent(self):
        from src import photometry as phot
        with tempfile.TemporaryDirectory() as td:
            path = self._write_manual_fits(td)
            cfg = {"photometry": {
                "target": {"auid": "000-BCP-220"},
                "solver": "none",
            }}
            with patch.object(phot, "_ensure_wcs", return_value=""):
                _meas, rej = phot.run_pipeline_ex(path, cfg)
            self.assertIsNotNone(rej)
            self.assertEqual(rej.get("target_name"), "000-BCP-220")

    def test_override_queries_vsp_before_off_frame_abort(self):
        """Issue #79: with AUID override, VSP runs even if target looks off-frame."""
        from src import photometry as phot
        import numpy as np
        from astropy.io import fits

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "off.fits")
            data = np.zeros((64, 64), dtype=np.float32)
            data[32, 32] = 5000.0
            hdu = fits.PrimaryHDU(data)
            hdu.header["OBJECT"] = "Manual RA 21.7147h"
            hdu.header["RA"] = 325.72
            hdu.header["DEC"] = 43.58
            hdu.header["IMAGETYP"] = "LIGHT"
            hdu.writeto(path)

            vsp_ids = []

            def fake_gather(target_name, ra_deg, dec_deg, *args, **kwargs):
                vsp_ids.append(target_name)
                return [{
                    "auid": "000-AAA-001",
                    "ra_deg": ra_deg,
                    "dec_deg": dec_deg,
                    "mag_v": 12.0,
                    "mag_err": 0.02,
                    "source": "aavso_V",
                }]

            cfg = {"photometry": {
                "target": {"name": "SS Cyg", "auid": "000-BCP-220",
                           "ra_deg": 325.68, "dec_deg": 43.59},
                "pixel_scale": 2.4,
                "comparison_catalogs": ["aavso"],
            }}

            self.assertTrue(phot._inject_pointing_wcs(path, 325.72, 43.58, 2.4))
            real_wcs_cls = phot.WCS

            class _Wrap(real_wcs_cls):
                def world_to_pixel(self, *a, **k):
                    return (-50.0, -50.0)

            with patch.object(phot, "_ensure_wcs", return_value="pointing"), \
                 patch.object(phot, "_gather_comparison_stars", side_effect=fake_gather), \
                 patch.object(phot, "WCS", _Wrap):
                meas, rej = phot.run_pipeline_ex(path, cfg)

            self.assertIsNone(meas)
            self.assertIsNotNone(rej)
            self.assertEqual(rej.get("reason_code"), "target_off_frame")
            self.assertEqual(vsp_ids, ["000-BCP-220"])
            detail = rej.get("detail") or {}
            self.assertEqual(detail.get("n_comp_candidates"), 1)
            self.assertEqual(detail.get("vsp_id"), "000-BCP-220")

    def test_pointing_wcs_never_quality_good(self):
        from src import photometry as phot
        flag, reasons = phot.evaluate_quality(
            {"snr": 100, "uncertainty": 0.01, "n_comparison_stars": 5,
             "airmass": 1.1, "zp_scatter": 0.02,
             "target_saturated": False, "target_blended": False,
             "wcs_source": "pointing"},
            {},
        )
        self.assertEqual(flag, "acceptable")
        self.assertTrue(any(r["check"] == "wcs_source" for r in reasons))


class AavsoHttpLoggingTest(unittest.TestCase):
    """Issue #87: every WebObs upload must log HTTP status + body snippet."""

    def test_post_to_webobs_logs_status_and_body(self):
        from src import aavso_submission as aavso
        from src import aavso_webobs
        import logging
        from unittest.mock import patch

        body = "Thanks! 1 observation(s) were uploaded successfully."
        result = aavso_webobs.Result(
            "accepted", accepted=1, message="accepted=1", http_status=200,
            response_text=body, content_type="text/html; charset=utf-8")

        logs = []

        class _H(logging.Handler):
            def emit(self, record):
                logs.append(record.getMessage())

        h = _H()
        aavso.logger.setLevel(logging.INFO)
        aavso.logger.addHandler(h)
        try:
            with patch.object(aavso_webobs, "submit", return_value=result):
                with tempfile.TemporaryDirectory() as td:
                    out = aavso._post_to_webobs(
                        "text", "u", "p", "https://example.test/webobs",
                        os.path.join(td, "x.txt"),
                        os.path.join(td, "x_response.txt"),
                    )
        finally:
            aavso.logger.removeHandler(h)
        self.assertEqual(out["status"], "accepted")
        self.assertTrue(
            any("WebObs HTTP 200" in m and "body=" in m for m in logs),
            logs,
        )


class McpTargetOverrideSurfaceTest(unittest.TestCase):
    def test_hardware_tools_accept_target_override(self):
        src = Path("telescope_mcp/tools/hardware.py").read_text()
        self.assertIn("target_name", src)
        self.assertIn("auid", src)
        self.assertIn("def node_expose(", src)
        self.assertIn("def node_photometry_enqueue(", src)
        # Regression: node_aavso must keep its @server.tool decorator.
        self.assertIn("@server.tool()\n    def node_aavso", src.replace("\r\n", "\n"))


class Issue87ResponsePathSurfaceTest(unittest.TestCase):
    """Issue #87: operators/MCP tooling must be able to audit a cloud AAVSO
    batch's outcome (status + persisted response body) without disk access."""

    def test_admin_aavso_batches_endpoint_selects_response_path(self):
        src = Path("cloud/server.py").read_text()
        # Find the admin aavso-batches listing query and confirm it selects
        # response_path alongside the other batch fields.
        idx = src.index("def api_admin_aavso_batches")
        chunk = src[idx:idx + 800]
        self.assertIn("response_path", chunk)

    def test_aavso_batches_table_has_response_path_column(self):
        src = Path("cloud/db.py").read_text()
        self.assertIn("response_path", src)

    def test_admin_aavso_batches_mcp_tool_proxies_admin_batches(self):
        src = Path("telescope_mcp/tools/admin.py").read_text()
        self.assertIn("def admin_aavso_batches(", src)
        self.assertIn('"/admin/aavso-batches"', src)


if __name__ == "__main__":
    unittest.main()
