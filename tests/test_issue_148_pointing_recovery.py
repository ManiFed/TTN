"""Issues #148/#149: recover from a grossly wrong pointing; safe recenters."""

import unittest
from unittest import mock

from alpaca import platesolve
from alpaca.client import AlpacaError
from src import dashboard


class Mount:
    """Mount whose frame lands (off_ra, off_dec) degrees from the command."""

    def __init__(self, off_ra=8.0, off_dec=30.0):
        self.off = [off_ra, off_dec]
        self.pos = (0.0, 0.0)
        self.cmd = (0.0, 0.0)
        self.syncs = 0

    def slew(self, ra_h, dec):
        self.cmd = (ra_h * 15.0, dec)
        self.pos = (self.cmd[0] + self.off[0], dec + self.off[1])

    def sync(self, ra_h, dec):
        self.syncs += 1
        self.off = [0.0, 0.0]


def run(mount, **kw):
    kw.setdefault("capture_fn", lambda: None)
    return platesolve.center_on_target(
        mount.slew, kw.pop("capture_fn"), lambda *_: mount.pos,
        325.0, 43.6, settle_s=0, **kw)


class PointingRecoveryTest(unittest.TestCase):
    def test_large_error_syncs_once_then_centers(self):
        mount = Mount()
        self.assertTrue(run(mount, sync_fn=mount.sync).success)
        self.assertEqual(mount.syncs, 1)

    def test_small_error_never_syncs(self):
        mount = Mount(0.5, 0.5)
        self.assertTrue(run(mount, sync_fn=mount.sync).success)
        self.assertEqual(mount.syncs, 0)

    def test_capture_1035_is_a_clean_failure(self):
        def capture():
            raise AlpacaError("imagearray -> ErrorNumber 1035", code=1035)

        with self.assertRaisesRegex(platesolve.CenteringError, "1035"):
            run(Mount(), capture_fn=capture)

    def test_failed_hinted_solve_retries_wider(self):
        radii = []

        def solve(*_a, search_radius, **_k):
            radii.append(search_radius)
            return (325.0, 43.6) if search_radius == 60.0 else None

        with mock.patch.object(platesolve, "solve_image_array", solve), \
                mock.patch.object(platesolve, "resolve_solver_path", lambda *_: "astap"):
            result = platesolve.center_on_target_device(
                mock.Mock(), mock.Mock(), 325.0, 43.6, settle_s=0, search_radius=10.0)
        self.assertTrue(result.success)
        self.assertEqual(radii, [10.0, 60.0])


class RecenterTargetTest(unittest.TestCase):
    CFG = {"photometry": {"target": {"name": "T CrB", "ra_deg": 239.9, "dec_deg": 25.9}}}

    def test_config_coords_only_apply_to_their_own_target(self):
        self.assertEqual(dashboard._config_target_coords(self.CFG, "R Aur"), (None, None))
        self.assertEqual(dashboard._config_target_coords(self.CFG, "t crb"), (239.9, 25.9))

    def test_recenter_does_not_slew_below_horizon(self):
        with mock.patch.object(dashboard, "_tel", mock.Mock()), \
                mock.patch.object(dashboard, "_cam", mock.Mock()), \
                mock.patch.object(dashboard, "_science_capture_active", return_value=False), \
                mock.patch.object(dashboard, "_stand_down_latched", return_value=False), \
                mock.patch.object(dashboard, "_slew_rejection", return_value="below horizon"), \
                mock.patch.object(dashboard, "_run_centering_bg") as center:
            dashboard._recenter_and_retry_target("T CrB", {}, self.CFG, 10.0)
        center.assert_not_called()


if __name__ == "__main__":
    unittest.main()
