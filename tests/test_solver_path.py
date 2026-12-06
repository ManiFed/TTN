import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src import photometry
from src.commissioning import _solver_available
from src.solver_path import resolve_solver


class SolverPathTest(unittest.TestCase):
    def test_discovered_solver_is_what_actually_runs(self):
        """Commissioning and the solver call must agree (Codex P2 on #165)."""
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "astap"
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
            with mock.patch("src.solver_path.SOLVER_DIRS", (d,)), \
                 mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
                self.assertTrue(_solver_available("astap"))
                self.assertEqual(resolve_solver("astap"), str(exe))
                with mock.patch.object(photometry.subprocess, "run") as run:
                    run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                    photometry._run_astap_unlocked("x.fits", 10.0, 20.0, "astap", 10)
                self.assertEqual(run.call_args[0][0][0], str(exe))

    def test_missing_solver_is_reported_missing(self):
        with mock.patch("src.solver_path.SOLVER_DIRS", ()), \
             mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            self.assertFalse(_solver_available("astap"))
            self.assertIsNone(resolve_solver("astap"))


if __name__ == "__main__":
    unittest.main()
