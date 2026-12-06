"""scripts/prune_ghost_nodes.py must only ever delete rows with no history."""

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "prune_ghost_nodes.py"
_spec = importlib.util.spec_from_file_location("prune_ghost_nodes", _PATH)
prune = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prune)


class _FakeDb:
    """Ghosts g1..g3; g2 has a plan referencing it, g3 is listed in a JSON
    node_ids column. Only g1 is safe to delete."""

    def __init__(self):
        self.writes: list[str] = []

    def init(self):
        pass

    @staticmethod
    def loads(text, default=None):
        return json.loads(text) if text else default

    def query_one(self, sql, params=()):
        if "COUNT(*) AS n FROM nodes n" in sql:
            return {"n": 0}  # nothing to backfill
        if "COUNT(*) AS n FROM nodes" in sql:
            return {"n": 3}
        raise AssertionError(sql)

    def query(self, sql, params=()):
        if "information_schema.columns" in sql:
            return [{"table_name": "plans", "column_name": "node_id"},
                    {"table_name": "events", "column_name": "node_ids"}]
        if "LEFT JOIN node_members" in sql:
            return [{"node_id": n, "api_key": "secret", "registered_at": "2026-01-01"}
                    for n in ("g1", "g2", "g3")]
        if 'FROM "plans"' in sql:
            return [{"node_id": n} for n in params[0] if n == "g2"]
        if 'FROM "events"' in sql:
            return [{"node_ids": '["g3", "other"]'}]
        raise AssertionError(sql)

    def execute(self, sql, params=()):
        self.writes.append((sql, params))
        return 0


def _run(argv, fake):
    out = io.StringIO()
    with patch.object(prune, "db", fake), redirect_stdout(out):
        code = prune.main(argv)
    return code, out.getvalue()


class PruneGhostNodesTest(unittest.TestCase):
    def test_dry_run_changes_nothing(self):
        fake = _FakeDb()
        code, out = _run([], fake)
        self.assertEqual(code, 0)
        self.assertEqual(fake.writes, [])
        self.assertIn("would delete: 1", out)
        self.assertIn("plans: 1", out)
        self.assertIn("events: 1", out)

    def test_apply_requires_backup(self):
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()), \
             patch("sys.stderr", io.StringIO()):
            prune.main(["--apply"])

    def test_apply_deletes_only_unreferenced_and_backs_up_without_secrets(self):
        fake = _FakeDb()
        with tempfile.TemporaryDirectory() as tmp:
            backup = Path(tmp) / "ghosts.jsonl"
            _run(["--apply", "--backup", str(backup)], fake)
            rows = [json.loads(l) for l in backup.read_text().splitlines()]
        self.assertEqual([r["node_id"] for r in rows], ["g1"])
        self.assertNotIn("api_key", rows[0])
        deletes = [(s, p) for s, p in fake.writes if s.lstrip().startswith("DELETE")]
        self.assertEqual(len(deletes), 1)
        self.assertEqual(deletes[0][1], (["g1"],))
        # The DELETE re-checks the ghost conditions itself.
        self.assertIn("first_heartbeat_at", deletes[0][0])
        self.assertIn("node_members", deletes[0][0])


if __name__ == "__main__":
    unittest.main()
