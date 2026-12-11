#!/usr/bin/env python3
"""Camera.expose: pointing gate at ImageReady and the 'capture is active' retry.

Seen on the Starfront night of 2026-09-16 and replayed by the simulator's
starfront_2026_09_16 scenario: ImageReady turns true while the Seestar still
says EXPOSING, the mount jumps to a stale position right after readout, and
the next StartExposure is refused with 1279 'capture is active' while the
camera reports IDLE (#120, #128, #133).
"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from alpaca.camera import Camera, ExposureCancelled, _STATE_EXPOSING, _STATE_IDLE
from alpaca.client import AlpacaError


def _camera(states, ready):
    cam = Camera.__new__(Camera)
    cam._c = MagicMock()
    cam.camera_state = MagicMock(side_effect=states)
    cam.image_ready = MagicMock(side_effect=ready)
    cam.abort_exposure = MagicMock()
    return cam


class ImageReadyGateTest(unittest.TestCase):
    def test_on_image_ready_runs_once_and_cancel_check_stops(self):
        # preflight IDLE, then EXPOSING (not ready), EXPOSING (ready: readout),
        # then IDLE (ready).
        cam = _camera([_STATE_IDLE, _STATE_EXPOSING, _STATE_EXPOSING, _STATE_IDLE],
                      [False, True, True])
        calls = []
        # Would trip only after ImageReady, as when the mount jumps after
        # readout; by then it must no longer be polled.
        cancel = MagicMock(side_effect=[False, False, True])
        with patch("alpaca.camera.time.sleep"):
            cam.expose(1.0, light=True, readout_timeout=10.0,
                       cancel_check=cancel,
                       on_image_ready=lambda: calls.append("ready"))
        self.assertEqual(calls, ["ready"])
        self.assertEqual(cancel.call_count, 1)
        cam.abort_exposure.assert_not_called()

    def test_image_ready_wins_when_the_mount_moves_in_the_same_poll(self):
        """ImageReady turned true and the mount moved within one poll: the
        frame goes to the caller's at-ImageReady check, not an abort."""
        cam = _camera([_STATE_IDLE, _STATE_IDLE], [True])
        ready = MagicMock()
        with patch("alpaca.camera.time.sleep"):
            cam.expose(1.0, light=True, readout_timeout=10.0,
                       cancel_check=MagicMock(return_value=True),
                       on_image_ready=ready)
        ready.assert_called_once()
        cam.abort_exposure.assert_not_called()

    def test_user_stop_still_lands_during_readout(self):
        """A stop the user asked for is honoured after ImageReady, while the
        camera still says EXPOSING; only the pointing check stops there."""
        cam = _camera([_STATE_IDLE, _STATE_EXPOSING, _STATE_EXPOSING],
                      [True, True])
        stop = MagicMock(side_effect=[False, False, True])
        with patch("alpaca.camera.time.sleep"):
            with self.assertRaises(ExposureCancelled):
                cam.expose(1.0, light=True, readout_timeout=10.0,
                           cancel_check=MagicMock(return_value=True),
                           stop_check=stop)
        cam.abort_exposure.assert_called_once()

    def test_cancel_before_image_ready_still_aborts(self):
        cam = _camera([_STATE_IDLE, _STATE_EXPOSING], [False, False])
        with patch("alpaca.camera.time.sleep"):
            with self.assertRaises(ExposureCancelled):
                cam.expose(1.0, light=True, readout_timeout=10.0,
                           cancel_check=MagicMock(side_effect=[False, True]),
                           on_image_ready=MagicMock())
        cam.abort_exposure.assert_called_once()


class CaptureActiveRetryTest(unittest.TestCase):
    def _put_refusing_first(self, exc):
        seen = []

        def put(method, **kw):
            seen.append(method)
            if method == "startexposure" and seen.count("startexposure") == 1:
                raise exc
        return seen, put

    def test_capture_active_while_idle_is_aborted_and_retried(self):
        cam = _camera([_STATE_IDLE, _STATE_IDLE], [True])
        seen, put = self._put_refusing_first(AlpacaError(
            "startexposure → ErrorNumber 1279: capture is active", code=1279))
        cam._c._put.side_effect = put
        with patch.object(cam, "_wait_capture_idle", return_value=_STATE_IDLE), \
                patch("alpaca.camera.time.sleep"):
            cam.expose(1.0, light=True, readout_timeout=10.0)
        self.assertEqual(seen, ["startexposure", "abortexposure", "startexposure"])

    def test_other_1279_refusals_are_not_retried(self):
        cam = _camera([_STATE_IDLE], [])
        seen, put = self._put_refusing_first(AlpacaError(
            "startexposure → ErrorNumber 1279: below horizon", code=1279))
        cam._c._put.side_effect = put
        with self.assertRaises(AlpacaError):
            cam.expose(1.0, light=True, readout_timeout=10.0)
        self.assertEqual(seen, ["startexposure"])


if __name__ == "__main__":
    unittest.main()
