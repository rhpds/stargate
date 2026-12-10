#!/usr/bin/env python3
"""Archive unreviewed investigations older than a cutoff.

The review queue is a decision list; it had become an archive. On 2026-12-10,
3,218 of 3,227 investigations were `unreviewed` and 2,351 of those were older
than 30 days, so the queue could never be cleared and `unreviewed` stopped
meaning "needs a decision". At 90 investigations a day it grew faster than
anyone could read it.

This moves those rows to `review_state='archived'`. It changes nothing else:
diagnosis, root cause, remediation, evidence hash and `status` stay exactly as
they were, so the row is still fully readable and still counted wherever
`status` is counted. It is explicitly *not* a rejection — no one judged the
diagnosis wrong, and `reviewed_at`/`reviewed_by` stay NULL. Archived rows do
not reappear in the queue, in the `/dashboard/investigations/stats`
`unreviewed` count, or in the review-backlog metric.

Usage:
  python3 -m scripts.archive_stale_reviews                    # dry run
  python3 -m scripts.archive_stale_reviews --days 30
  python3 -m scripts.archive_stale_reviews --apply --backup /tmp/archived-reviews.csv
  python3 -m scripts.archive_stale_reviews --revert /tmp/archived-reviews.csv

`--apply` writes a CSV of the moved rows (id, job_id, status, created_at)
before writing the change; `--revert` reads that file and moves the ids back
to `unreviewed`. A dry run writes nothing and commits nothing.
"""

import argparse
import csv
from typing import Optional


def _write_backup(path: str, rows: list) -> None:
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["id", "job_id", "status", "created_at"])
        writer.writeheader()
        writer.writerows(rows)


def _read_ids(path: str) -> list:
    with open(path, newline="") as fh:
        return [int(row["id"]) for row in csv.DictReader(fh)]


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Move unreviewed investigations older than N days to 'archived'.",
    )
    parser.add_argument("--days", type=int, default=30,
                        help="age cutoff in days (default 30)")
    parser.add_argument("--apply", action="store_true",
                        help="write the change (default is a dry run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="explicit dry run; the default, and refused together with --apply")
    parser.add_argument("--backup", default="",
                        help="CSV of moved rows, read back by --revert (apply only)")
    parser.add_argument("--revert", metavar="PATH",
                        help="move the ids in this CSV back from archived to unreviewed")
    args = parser.parse_args(argv)

    if args.dry_run and args.apply:
        parser.error("--dry-run and --apply are mutually exclusive")

    from db.database import get_session_factory
    from db.repository import (
        archive_stale_investigations,
        revert_archived_investigations,
    )

    db = get_session_factory()()
    try:
        if args.revert:
            ids = _read_ids(args.revert)
            restored = revert_archived_investigations(db, ids)
            print(f"reverted {restored} of {len(ids)} archived investigations to unreviewed")
            return 0

        plan = archive_stale_investigations(db, older_than_days=args.days, apply=False)
        if not args.apply:
            print(
                f"dry run: {plan['examined']} unreviewed investigations older than "
                f"{args.days} days (cutoff {plan['cutoff']}); nothing written"
            )
            for row in plan["rows"][:5]:
                print(f"  would archive {row['id']} ({row['status']}, created {row['created_at']})")
            if plan["examined"] > 5:
                print(f"  ... and {plan['examined'] - 5} more")
            return 0

        if args.backup:
            _write_backup(args.backup, plan["rows"])
        summary = archive_stale_investigations(db, older_than_days=args.days, apply=True)
    finally:
        db.close()

    print(
        f"applied: archived {summary['archived']} unreviewed investigations older than "
        f"{args.days} days (cutoff {summary['cutoff']})"
        + (f"; rollback CSV {args.backup}" if args.backup else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
