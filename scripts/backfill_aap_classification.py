#!/usr/bin/env python3
"""Re-classify stored AAP failures whose text now carries a class.

Two fixes landed on 9 Dec 2026 that classification depends on:

- ``#229`` — the AAP collector was reading the playbook recap event instead
  of the failing runner event, so a large share of jobs ingested with
  ``Unknown error`` / ``Unknown task`` and could never classify. The
  ingestion update path healed ``normalized_error`` and ``raw_evidence`` for
  events it re-touched, but never re-ran classification.
- ``#228`` — the registry gained patterns for shapes measured inside the
  unclassified bucket (ArgoCD bootstrap waits, node readiness, OLM
  InstallPlans, ...), which only affects events classified after the deploy.

This script re-runs the classifier over stored text for every ``aap``
source event still marked ``unclassified`` that has real signal (a failing
task in ``raw_evidence`` or a non-placeholder ``normalized_error``), and
updates the class where it changes. Events with no signal stay
unclassified — that is the tri-state doctrine, not a gap.

What it touches, and what it deliberately does not:

- ``source_events.failure_class`` for changed rows
- ``evaluations.failure_class`` for evaluations linked through
  ``source_event_id`` — the ingest path copies the class at creation, so
  both stores must move together. Rows a human has corrected
  (``human_corrected_class IS NOT NULL``) are skipped.
- Nothing else. ``state``, review status, and raw evidence are untouched.

Classification mirrors ingest exactly: the registry lookup on
``error + failing_task + role`` from the stored evidence, source
``aap2_grafana``.

Usage:
  python3 -m scripts.backfill_aap_classification --dry-run
  python3 -m scripts.backfill_aap_classification --apply --backup /tmp/aap_class_undo.jsonl

``--apply`` writes one JSON line per changed source event (id, old, new)
before updating, so the change is reversible:

  python3 - <<'PY'
  # revert: for each line, UPDATE source_events SET failure_class=old WHERE id=...
  PY

Connection comes from --database-url, else STARGATE_DATABASE_URL.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter

BATCH = 1000

CANDIDATES_SQL = """
SELECT id,
       coalesce(normalized_error, ''),
       coalesce(raw_evidence->>'failing_task', ''),
       coalesce(raw_evidence->>'role', ''),
       state
FROM source_events
WHERE source_system = 'aap'
  AND failure_class = 'unclassified'
  AND (coalesce(raw_evidence->>'failing_task', '') NOT IN ('', 'Unknown task', 'None')
       OR coalesce(normalized_error, '') NOT IN ('', 'Unknown error'))
ORDER BY id
"""


def _connect(url):
    import psycopg2

    dsn = url or os.environ.get("STARGATE_DATABASE_URL")
    if not dsn:
        sys.exit("No database URL. Set STARGATE_DATABASE_URL or pass --database-url.")
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '600s'")
    conn.commit()
    return conn


def _classify(text: str) -> str:
    from engine.failure_class_loader import classify_by_pattern

    cls, _ = classify_by_pattern(text, source="aap2_grafana")
    return cls


def gather(cur) -> list:
    """(id, old, new, state) for every candidate whose class changes."""
    cur.execute(CANDIDATES_SQL)
    rows = cur.fetchall()
    changes = []
    for event_id, error, task, role, state in rows:
        # Same text the ingest path classifies on: error + failing task + role.
        new = _classify(f"{error} {task} {role}".strip())
        if new != "unclassified":
            changes.append((event_id, "unclassified", new, state))
    return changes, len(rows)


def apply_changes(cur, changes, backup_path: str) -> None:
    with open(backup_path, "w") as f:
        for event_id, old, new, state in changes:
            f.write(json.dumps({"id": event_id, "old": old, "new": new,
                                "state": state}) + "\n")

    by_class = {}
    for event_id, _, new, _ in changes:
        by_class.setdefault(new, []).append(event_id)

    evals_updated = 0
    for new, ids in by_class.items():
        for i in range(0, len(ids), BATCH):
            chunk = ids[i:i + BATCH]
            cur.execute(
                "UPDATE source_events SET failure_class = %s WHERE id = ANY(%s)",
                (new, chunk),
            )
            cur.execute(
                """UPDATE evaluations SET failure_class = %s
                   WHERE source_event_id = ANY(%s)
                     AND stage_id = 'aap-provisioning'
                     AND human_corrected_class IS NULL""",
                (new, chunk),
            )
            evals_updated += cur.rowcount


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="report only (default)")
    ap.add_argument("--apply", action="store_true", help="update the database")
    ap.add_argument("--backup", metavar="PATH",
                    help="JSONL undo log written on --apply (required with --apply)")
    ap.add_argument("--database-url", help="override STARGATE_DATABASE_URL")
    args = ap.parse_args()

    if args.apply and not args.backup:
        sys.exit("--apply requires --backup PATH for the undo log")

    conn = _connect(args.database_url)
    try:
        cur = conn.cursor()
        changes, candidates = gather(cur)
        print(f"candidates with stored signal: {candidates}")
        print(f"would change class: {len(changes)}")
        by_new = Counter(new for _, _, new, _ in changes)
        for new, n in by_new.most_common():
            print(f"  -> {new:34s} {n}")
        by_state = Counter(state for _, _, _, state in changes)
        print("source-event states touched:", dict(by_state))

        if args.apply and changes:
            apply_changes(cur, changes, args.backup)
            conn.commit()
            print(f"applied. undo log: {args.backup}")
        elif not args.apply:
            print("dry run only — nothing written")
    finally:
        conn.rollback()
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
