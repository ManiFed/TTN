"""A failed schedule frame is retried; it must not spend an exposure slot.

With expCount=1 the first failed frame used to end the observation before the
three-failure budget was reached, so a short observation lost the target for
the whole night.
"""

import inspect
import unittest

from src import dashboard


def _sequence(outcomes):
    """Fake frame_or_retry: returns *outcomes* in order, then "stop"."""
    calls = []

    def frame_or_retry(frame, total):
        calls.append((frame, total))
        return outcomes[len(calls) - 1] if len(calls) <= len(outcomes) else "stop"

    return frame_or_retry, calls


class FrameSlotRetryTest(unittest.TestCase):
    def test_single_frame_observation_retries_after_a_failure(self):
        frame_or_retry, calls = _sequence(["retry", "ok"])
        dashboard._run_frame_slots(1, frame_or_retry)
        self.assertEqual(calls, [(1, 1), (1, 1)],
                         "the failed attempt must not advance the frame number")

    def test_two_frame_observation_retries_until_all_frames_are_taken(self):
        frame_or_retry, calls = _sequence(["retry", "ok", "ok"])
        dashboard._run_frame_slots(2, frame_or_retry)
        self.assertEqual([c[0] for c in calls], [1, 1, 2])

    def test_stop_ends_the_item(self):
        frame_or_retry, calls = _sequence(["retry", "stop"])
        dashboard._run_frame_slots(5, frame_or_retry)
        self.assertEqual(len(calls), 2)

    def test_schedule_retries_the_same_frame_inside_the_budget(self):
        src = inspect.getsource(dashboard._run_schedule_observation)
        self.assertIn("_run_frame_slots(exp_count, _frame_or_retry)", src)
        # The frame number only advances on an acquired frame.
        helper = inspect.getsource(dashboard._run_frame_slots)
        self.assertIn('if outcome == "ok":\n            frame += 1', helper)


if __name__ == "__main__":
    unittest.main()
