#!/usr/bin/env python3
"""
Remove ghost node registrations: rows that registered and never did anything.

A ghost is deleted only when ALL of these hold:
  * it never sent a heartbeat (first_heartbeat_at empty, after backfill below)
  * it registered more than --min-age-days ago (default 7)
  * no member owns it (no node_members row)
  * no other table mentions its node_id -- every table with a node_id column
    is checked, and node_ids JSON lists too. Anything with history stays.

Before choosing, it backfills first_heartbeat_at for nodes that predate that
column (added 2026-07-30) but clearly ran: they have live state or
measurements. Without this, early real nodes would look like ghosts.

Dry run by default: prints what it would do and changes nothing.

Usage:
    DATABASE_URL=postgres://... python3 scripts/prune_ghost_nodes.py
    DATABASE_URL=postgres://... python3 scripts/prune_ghost_nodes.py --apply \\
        --backup ghosts.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cloud import db  # noqa: E402

#: Columns never written to the backup file.
_SECRET_COLUMNS = ("api_key", "recovery_token", "recovery_secret")

_CHUNK = 500


def _referencing_columns() -> list[tuple[str, str]]:
    """(table, column) for every node_id / node_ids column outside nodes."""
    rows = db.query(
        """SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND column_name IN ('node_id', 'node_ids')
              AND table_name <> 'nodes'
            ORDER BY table_name""")
    return [(r["table_name"], r["column_name"]) for r in rows]


def _backfill_sql() -> list[str]:
    """Statements that set first_heartbeat_at for nodes that evidently ran."""
    return [
        """UPDATE nodes n SET first_heartbeat_at = s.updated_at
             FROM node_live_state s
            WHERE s.node_id = n.node_id
              AND COALESCE(n.first_heartbeat_at, '') = ''""",
        """UPDATE nodes n SET first_heartbeat_at = m.first_at
             FROM (SELECT node_id, MIN(received_at) AS first_at
                     FROM measurements GROUP BY node_id) m
            WHERE m.node_id = n.node_id
              AND COALESCE(n.first_heartbeat_at, '') = ''""",
    ]


def _would_backfill() -> int:
    row = db.query_one(
        """SELECT COUNT(*) AS n FROM nodes n
            WHERE COALESCE(n.first_heartbeat_at, '') = ''
              AND (EXISTS (SELECT 1 FROM node_live_state s WHERE s.node_id = n.node_id)
                   OR EXISTS (SELECT 1 FROM measurements m WHERE m.node_id = n.node_id))""")
    return int(row["n"])


def _candidates(min_age_days: float) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=min_age_days)).isoformat()
    return db.query(
        """SELECT n.* FROM nodes n
             LEFT JOIN node_members nm ON nm.node_id = n.node_id
            WHERE nm.node_id IS NULL
              AND COALESCE(n.first_heartbeat_at, '') = ''
              AND n.registered_at < %s
            ORDER BY n.registered_at""",
        (cutoff,))


def _referenced(ids: set[str]) -> dict[str, str]:
    """node_id -> first table found mentioning it, among ids."""
    hits: dict[str, str] = {}
    for table, column in _referencing_columns():
        if column == "node_id":
            id_list = list(ids - hits.keys())
            for i in range(0, len(id_list), _CHUNK):
                for r in db.query(
                    f'SELECT DISTINCT node_id FROM "{table}" WHERE node_id = ANY(%s)',
                    (id_list[i:i + _CHUNK],),
                ):
                    hits.setdefault(r["node_id"], table)
        else:  # node_ids: JSON list stored as text
            for r in db.query(
                f"""SELECT node_ids FROM "{table}"
                     WHERE COALESCE(node_ids, '') NOT IN ('', '[]')"""
            ):
                for nid in db.loads(r["node_ids"], []) or []:
                    if nid in ids:
                        hits.setdefault(nid, table)
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="actually backfill and delete (default: dry run)")
    ap.add_argument("--min-age-days", type=float, default=7.0,
                    help="only ghosts registered longer ago than this")
    ap.add_argument("--backup", default="",
                    help="with --apply: write deleted rows (minus secrets) "
                         "to this JSONL file first. Required with --apply.")
    args = ap.parse_args(argv)

    if args.apply and not args.backup:
        ap.error("--apply needs --backup FILE, so deletions can be inspected later")

    db.init()

    total = db.query_one("SELECT COUNT(*) AS n FROM nodes")["n"]
    print(f"nodes table: {total} rows")

    n_backfill = _would_backfill()
    print(f"backfill: {n_backfill} early nodes ran but have no first_heartbeat_at")
    if args.apply and n_backfill:
        for stmt in _backfill_sql():
            db.execute(stmt)
        print("  backfilled")

    candidates = _candidates(args.min_age_days)
    ids = {r["node_id"] for r in candidates}
    if not args.apply and n_backfill:
        # Dry run: those rows would leave the candidate set after backfill.
        ran = db.query(
            """SELECT node_id FROM node_live_state WHERE node_id = ANY(%s)
               UNION SELECT node_id FROM measurements WHERE node_id = ANY(%s)""",
            (list(ids), list(ids)))
        ids -= {r["node_id"] for r in ran}

    kept = _referenced(ids)
    doomed = [r for r in candidates if r["node_id"] in ids and r["node_id"] not in kept]

    print(f"ghost candidates (unowned, never checked in, older than "
          f"{args.min_age_days:g} days): {len(ids)}")
    if kept:
        by_table: dict[str, int] = {}
        for table in kept.values():
            by_table[table] = by_table.get(table, 0) + 1
        print(f"  kept because other tables reference them: {len(kept)}")
        for table, n in sorted(by_table.items(), key=lambda kv: -kv[1]):
            print(f"    {table}: {n}")
    print(f"  would delete: {len(doomed)}")
    print(f"nodes table after: {total - len(doomed)} rows")

    if not args.apply:
        print("\nDry run -- nothing changed. Re-run with --apply --backup FILE.")
        return 0

    with open(args.backup, "w", encoding="utf-8") as fh:
        for row in doomed:
            clean = {k: v for k, v in row.items() if k not in _SECRET_COLUMNS}
            fh.write(json.dumps(clean, default=str) + "\n")
    print(f"backed up {len(doomed)} rows to {args.backup}")

    doomed_ids = [r["node_id"] for r in doomed]
    for i in range(0, len(doomed_ids), _CHUNK):
        # Re-check the ghost conditions in the DELETE itself, so a node that
        # checked in or got claimed while this ran is never removed.
        db.execute(
            """DELETE FROM nodes n
                WHERE n.node_id = ANY(%s)
                  AND COALESCE(n.first_heartbeat_at, '') = ''
                  AND NOT EXISTS (SELECT 1 FROM node_members nm
                                   WHERE nm.node_id = n.node_id)""",
            (doomed_ids[i:i + _CHUNK],))
    remaining = db.query_one("SELECT COUNT(*) AS n FROM nodes")["n"]
    print(f"deleted; nodes table now {remaining} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
