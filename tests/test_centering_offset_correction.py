#!/usr/bin/env python3
"""Centering when the mount points off and refuses to sync (#148).

The 2026-10-05 night: an alt-az Seestar whose level or north reference was
off put every goto well away from the target, and SyncToCoordinates failed
with error 1035. Centering then corrects by offset. Two things made that
slow or hopeless: the solver was hinted with the commanded position, which
after a correction is the whole pointing error away from where the scope
looks, and the RA/Dec error of an alt-az axis error is not constant, so a
plain offset step converges slowly.
"""

from __future__ import annotations

import math
import unittest
from unittest.mock import patch

from alpaca import platesolve
from alpaca.platesolve import center_on_target

LAT = math.radians(31.5)


def _radec_to_altaz(ra, dec, lst):
    ha, d = math.radians(lst - ra), math.radians(dec)
    alt = math.asin(math.sin(d) * math.sin(LAT) + math.cos(d) * math.cos(LAT) * math.cos(ha))
    az = math.atan2(-math.cos(d) * math.sin(ha),
                    math.sin(d) * math.cos(LAT) - math.cos(d) * math.sin(LAT) * math.cos(ha))
    return math.degrees(alt), math.degrees(az) % 360.0


def _altaz_to_radec(alt, az, lst):
    a, z = math.radians(alt), math.radians(az)
    dec = math.asin(math.sin(a) * math.sin(LAT) + math.cos(a) * math.cos(LAT) * math.cos(z))
    ha = math.atan2(-math.sin(z) * math.cos(a),
                    math.sin(a) * math.cos(LAT) - math.cos(a) * math.sin(LAT) * math.cos(z))
    return (lst - math.degrees(ha)) % 360.0, math.degrees(dec)


def _sep(ra1, dec1, ra2, dec2):
    r1, d1, r2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    c = (math.sin(d1) * math.sin(d2)
         + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


class _AltAzMountWithAxisError:
    """Gotos land (d_alt, d_az) away from where they were sent."""

    def __init__(self, d_alt, d_az, lst=330.0):
        self.d_alt, self.d_az, self.lst = d_alt, d_az, lst
        self.pointing = None
        self.hints = []

    def slew(self, ra_h, dec):
        alt, az = _radec_to_altaz(ra_h * 15.0, dec, self.lst)
        self.pointing = _altaz_to_radec(alt + self.d_alt, az + self.d_az, self.lst)

    def solve(self, _image, hint_ra, hint_dec):
        # Like ASTAP: a field farther than the search radius from the hint
        # is "No solution found!"
        self.hints.append(_sep(hint_ra, hint_dec, *self.pointing))
        return self.pointing if self.hints[-1] <= 10.0 else None


def _refuse_sync(*_a):
    raise RuntimeError("synctocoordinates → ErrorNumber 1035: invalid operation")


class OffsetCorrectionTest(unittest.TestCase):
    def _center(self, mount, target, **kw):
        with patch.object(platesolve.time, "sleep"):
            return center_on_target(
                mount.slew, lambda: object(), mount.solve, *target,
                settle_s=0, sync_fn=_refuse_sync, **kw)

    def test_large_axis_error_with_sync_refused_centers(self):
        # About 9.5° off: within reach of the first hinted solve.
        mount = _AltAzMountWithAxisError(5.0, 15.0)
        target = _altaz_to_radec(60.0, 180.0, mount.lst)
        result = self._center(mount, target, max_iterations=6)
        self.assertTrue(result.success, result.iterations)
        self.assertLess(_sep(*mount.pointing, *target) * 60.0, 3.0)
        # Every solve after the first was hinted close to the real field.
        self.assertTrue(all(h < 3.0 for h in mount.hints[1:]), mount.hints)

    def test_hint_follows_the_measured_pointing_error(self):
        mount = _AltAzMountWithAxisError(5.0, 15.0)
        target = _altaz_to_radec(60.0, 180.0, mount.lst)
        self._center(mount, target, max_iterations=2)
        first_miss = mount.hints[0]
        self.assertGreater(first_miss, 5.0)
        # Hinting with the commanded position would miss by about as much
        # again; the prediction lands within a fraction of it.
        self.assertLess(mount.hints[1], 0.5 * first_miss)

    def test_equatorial_offset_still_one_step(self):
        """A constant RA/Dec offset (a clock error) needs a single correction."""
        target = (300.0, 20.0)
        pointing = {}

        def slew(ra_h, dec):
            pointing["p"] = ((ra_h * 15.0 + 7.0) % 360.0, dec - 4.0)

        def solve(_img, hint_ra, hint_dec):
            return pointing["p"]

        with patch.object(platesolve.time, "sleep"):
            result = center_on_target(slew, lambda: object(), solve, *target,
                                      settle_s=0, sync_fn=_refuse_sync,
                                      max_iterations=3)
        self.assertTrue(result.success)
        self.assertEqual(len(result.iterations), 2)

    def test_small_miss_without_sync_moves_by_the_solved_miss(self):
        """A miss inside max_correction_deg is corrected directly."""
        moves = []

        def slew(ra_h, dec):
            moves.append((ra_h * 15.0, dec))

        with patch.object(platesolve.time, "sleep"):
            center_on_target(slew, lambda: object(),
                             lambda *_a: (118.0, 40.0), 120.0, 40.0,
                             settle_s=0, max_iterations=2)
        self.assertAlmostEqual(moves[1][0] - moves[0][0], 2.0)

    def test_large_miss_without_sync_gets_the_full_correction(self):
        """Issue #263: with the default no-sync device path, a large solved
        miss is corrected in full rather than clamped to 5 degrees a step."""
        moves = []

        def slew(ra_h, dec):
            moves.append((ra_h * 15.0, dec))

        with patch.object(platesolve.time, "sleep"):
            center_on_target(slew, lambda: object(),
                             lambda *_a: (100.0, 40.0), 120.0, 40.0,
                             settle_s=0, max_iterations=2)
        self.assertAlmostEqual(moves[1][0] - moves[0][0], 20.0)


    def test_high_declination_small_sky_miss_is_not_clamped_in_ra(self):
        """At Dec 85 deg a 6 deg RA difference is ~0.5 deg on the sky: the
        clamp must not cut that correction to 5 deg of RA."""
        moves = []

        def slew(ra_h, dec):
            moves.append((ra_h * 15.0, dec))

        with patch.object(platesolve.time, "sleep"):
            center_on_target(slew, lambda: object(),
                             lambda *_a: (114.0, 85.0), 120.0, 85.0,
                             settle_s=0, max_iterations=2)
        self.assertAlmostEqual(moves[1][0] - moves[0][0], 6.0)


if __name__ == "__main__":
    unittest.main()
