"""Embedded realtime streams must not be able to pin every API thread."""

import unittest
from unittest import mock

from realtime import app as rt


class StreamCapTest(unittest.TestCase):
    def setUp(self):
        self.client = rt.app.test_client()
        patcher = mock.patch.object(
            rt.registry, "authenticate", return_value={"node_id": "n1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(rt.set_stream_cap, None)

    def _open(self):
        return self.client.get("/api/v1/stream?node_id=n1&api_key=k", buffered=False)

    def test_uncapped_by_default(self):
        rt.set_stream_cap(None)
        resps = [self._open() for _ in range(5)]
        self.assertTrue(all(r.status_code == 200 for r in resps))
        for r in reversed(resps):       # test client keeps a LIFO context stack
            r.close()

    def test_over_cap_gets_503_and_slot_frees_on_close(self):
        rt.set_stream_cap(2)
        a, b = self._open(), self._open()
        self.assertEqual((a.status_code, b.status_code), (200, 200))
        c = self._open()
        self.assertEqual(c.status_code, 503)
        self.assertEqual(c.headers.get("Retry-After"), "60")
        b.close()                       # a node disconnects ...
        d = self._open()                # ... its slot is reusable
        self.assertEqual(d.status_code, 200)
        d.close()
        a.close()

    def test_close_twice_does_not_over_release(self):
        rt.set_stream_cap(1)
        a = self._open()
        a.close()
        a.close()
        b, c = self._open(), self._open()
        self.assertEqual((b.status_code, c.status_code), (200, 503))
        b.close()


if __name__ == "__main__":
    unittest.main()
