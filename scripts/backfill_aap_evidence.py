#!/usr/bin/env python3
"""Recover the failing-task detail for stored AAP failures that never had it.

The AAP collector now reads the failing ``runner_*`` event and appends the real
``rc`` / ``stderr`` / ``stdout`` / per-item ``msg`` to the summary it stores
(``#229``, ``_failure_detail``). That fix only reaches jobs collected *after*
the deploy. Everything already in ``source_events`` keeps whatever the old
collector wrote, and for a long tail of jobs that was a sentence with no
evidence in it:

    Unknown error
    One or more items failed
    The command exited with a non-zero return code.

Measured in production on 2026-12-11, seven days back: 2,067 failed polls across
2,029 distinct jobs at ``aap-provisioning`` still carry one of those texts, and
344 distinct ``(stage, message[:100])`` keys hold them. Those messages cannot be
classified honestly — the classifier is being asked to name a fault from a
boilerplate sentence — so the unclassified count cannot move for them no matter
how many patterns are added.

The evidence is not in the database. ``raw_evidence`` for these events holds
``job_id``, ``event_id``, ``controller_url`` and the job name; it never held the
task result. So the only way to recover it is to ask the controller again for
that job's failed events, which this script does per distinct job, reusing the
collector's own fetch so the recovered text is identical to what a fresh ingest
would have written.

What it touches, and what it deliberately does not:

- ``source_events.normalized_error`` — only when the stored text is generic and
  the re-fetched text carries a real evidence marker
- ``evaluations.message`` — only for classless ``aap-provisioning`` failures
  linked to that event, and only where the stored message still starts with the
  same text (so a message some other writer replaced is left alone)
- ``raw_evidence`` gains ``_backfilled_at`` and ``_previous_normalized_error``
  so a write is auditable and reversible

It never reads or writes ``failure_class``. This script widens the evidence;
classification stays a separate decision, made by the scanner or by a reviewer.

Usage (from a pod that mounts the AAP controller inventory and DB creds):

    python -m scripts.backfill_aap_evidence --dry-run --days 7
    python -m scripts.backfill_aap_evidence --apply --backup /tmp/aap-evidence.jsonl

``--dry-run`` is the default. ``--apply`` requires ``--backup``: a JSONL undo
log is written before the first UPDATE.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

BATCH = 500

#: Substrings that mean the message says *what* went wrong, not just *that*
#: something did. A recovered text without one of these is no better than the
#: generic text it would replace, so it is dropped.
EVIDENCE_MARKERS = ("rc=", "stderr=", "stdout=", "item=", "msg=")

#: Mirror of the ingest path: the source keeps the full text (already capped at
#: 64 KiB by the collector), the evaluation keeps the first 2000 characters.
MAX_SOURCE_MESSAGE = 65536
MAX_EVAL_MESSAGE = 2000


def _has_evidence(text: str) -> bool:
    """True when ``text`` carries a detail field, not just a summary."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in EVIDENCE_MARKERS)


def _is_generic(text: str) -> bool:
    """True for a summary with no detail in it, or no text at all."""
    from collectors.aap.collect_aap import _is_generic_failure_message

    return not (text or "").strip() or _is_generic_failure_message(text)


def plan_enrichment(old: str, events: Sequence[Dict]) -> Tuple[str, Optional[str]]:
    """Decide what to write for one stored event.

    Returns ``(outcome, new_text)`` where ``outcome`` is one of:

    - ``enrich`` — ``new_text`` replaces ``old``
    - ``specific`` — the stored text already has signal; untouched
    - ``no_detail`` — the controller returned nothing, or nothing better
    - ``unchanged`` — the recovered text is identical to what is stored

    Pure: no database, no network. The caller supplies the already-fetched
    ``_fetch_job_events`` result.
    """
    if not _is_generic(old):
        return "specific", None
    if not events:
        return "no_detail", None

    first = events[0] or {}
    msg = ((first.get("event_data") or {}).get("res") or {}).get("msg")
    new = str(msg or "").strip()
    if not new:
        return "no_detail", None
    if new == (old or "").strip():
        return "unchanged", None
    if _is_generic(new) or not _has_evidence(new):
        # A re-fetch that returns the same boilerplate tells us nothing new.
        return "no_detail", None
    return "enrich", new[:MAX_SOURCE_MESSAGE]


def controller_for(controller_url: str, controllers: Iterable[Dict]) -> Optional[Dict]:
    """Find the inventory entry whose URL matches a stored controller URL.

    Stored URLs are scheme-qualified and sometimes carry a trailing slash; the
    inventory is normalised on load. Compare host + path so a proxy or port
    change does not silently pair a job with the wrong controller.
    """

    def norm(url: str) -> str:
        return (url or "").strip().rstrip("/").lower()

    target = norm(controller_url)
    if not target:
        return None
    for entry in controllers:
        if norm(entry.get("url", "")) == target:
            return entry
    return None


CANDIDATES_SQL = """
SELECT se.id,
       se.job_id,
       coalesce(se.controller_url, ''),
       coalesce(se.normalized_error, ''),
       count(e.id)::int AS classless_evals
FROM source_events se
JOIN evaluations e ON e.source_event_id = se.id
WHERE se.source_system = 'aap'
  AND e.stage_id = 'aap-provisioning'
  AND e.outcome = 'fail'
  AND (e.failure_class IS NULL OR e.failure_class = 'unclassified')
  AND e.evaluated_at > now() - (%s || ' days')::interval
  AND se.job_id ~ '^[0-9]+$'
GROUP BY se.id, se.job_id, se.controller_url, se.normalized_error
ORDER BY se.id
"""


def _connect(url: Optional[str]):
    import psycopg2

    dsn = url or os.environ.get("STARGATE_DATABASE_URL")
    if not dsn:
        sys.exit("No database URL. Set STARGATE_DATABASE_URL or pass --database-url.")
    conn = psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '600s'")
    conn.commit()
    return conn


def gather(cur, days: int, limit: Optional[int]) -> List[Tuple[int, str, str, str, int]]:
    """Candidate rows: source-event id, job id, controller URL, old text, linked polls."""
    cur.execute(CANDIDATES_SQL, (str(days),))
    rows = cur.fetchall()
    if limit:
        rows = rows[:limit]
    return rows


def fetch_and_plan(
    rows: Sequence[Tuple[int, str, str, str, int]],
    controllers: Sequence[Dict],
    workers: int,
) -> Tuple[List[Dict], Counter]:
    """Fetch each job's failed events and apply :func:`plan_enrichment`."""
    from collectors.aap.collect_aap import _fetch_job_events

    enriched: List[Dict] = []
    outcomes: Counter = Counter()

    def one(row):
        event_id, job_id, controller_url, old, polls = row
        controller = controller_for(controller_url, controllers)
        if controller is None:
            return event_id, job_id, old, polls, "no_controller", None
        events = _fetch_job_events(controller, int(job_id))
        outcome, new = plan_enrichment(old, events)
        return event_id, job_id, old, polls, outcome, new

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for event_id, job_id, old, polls, outcome, new in pool.map(one, rows):
            outcomes[outcome] += 1
            outcomes[f"{outcome}_polls"] += polls
            if outcome == "enrich":
                enriched.append({
                    "source_event_id": event_id,
                    "job_id": job_id,
                    "polls": polls,
                    "old": old,
                    "new": new,
                })
    return enriched, outcomes


def write_backup(entries: Sequence[Dict], path: str) -> None:
    with open(path, "w") as f:
        for entry in entries:
            f.write(json.dumps({
                "source_event_id": entry["source_event_id"],
                "job_id": entry["job_id"],
                "old": entry["old"],
                "new": entry["new"],
            }) + "\n")


#: `raw_evidence` is a `json` column, not `jsonb`: it has no `||` operator, and
#: `coalesce(json, '{}'::jsonb)` refuses to coerce. Cast through jsonb to merge
#: and back to json to store. (First production run of this script failed here,
#: before the first commit, so nothing was written.)
SOURCE_UPDATE_SQL = """
UPDATE source_events
   SET normalized_error = %s,
       raw_evidence = (coalesce(raw_evidence::jsonb, '{}'::jsonb) || %s::jsonb)::json
 WHERE id = %s
"""


def apply_enrichment(conn, entries: Sequence[Dict]) -> Tuple[int, int]:
    """Write the recovered text. Returns (source events, evaluations) updated."""
    stamp = datetime.now(timezone.utc).isoformat()
    events_updated = 0
    evals_updated = 0
    cur = conn.cursor()
    try:
        for i, entry in enumerate(entries, 1):
            old = entry["old"]
            new = entry["new"]
            cur.execute(
                SOURCE_UPDATE_SQL,
                (new, json.dumps({
                    "_backfilled_at": stamp,
                    "_previous_normalized_error": old,
                }), entry["source_event_id"]),
            )
            events_updated += cur.rowcount

            # The evaluation stores `normalized_error[:2000]` at ingest. Match
            # on the same 100-character prefix the queue dedups on, so a row
            # whose message was replaced by another writer is left alone.
            cur.execute(
                """UPDATE evaluations
                      SET message = %s
                    WHERE source_event_id = %s
                      AND stage_id = 'aap-provisioning'
                      AND outcome = 'fail'
                      AND (failure_class IS NULL OR failure_class = 'unclassified')
                      AND substr(coalesce(message, ''), 1, 100) = substr(%s, 1, 100)""",
                (new[:MAX_EVAL_MESSAGE], entry["source_event_id"], old),
            )
            evals_updated += cur.rowcount

            if i % BATCH == 0:
                conn.commit()
        conn.commit()
    finally:
        cur.close()
    return events_updated, evals_updated


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--dry-run", action="store_true", help="report only (default)")
    ap.add_argument("--apply", action="store_true", help="write the recovered text")
    ap.add_argument("--backup", metavar="PATH",
                    help="JSONL undo log written before --apply (required with --apply)")
    ap.add_argument("--days", type=int, default=7,
                    help="only events evaluated in the last N days (default: 7)")
    ap.add_argument("--limit", type=int, help="cap the number of events inspected")
    ap.add_argument("--workers", type=int, default=4,
                    help="concurrent controller fetches (default: 4)")
    ap.add_argument("--database-url", help="override STARGATE_DATABASE_URL")
    args = ap.parse_args(argv)

    if args.apply and not args.backup:
        sys.exit("--apply requires --backup PATH for the undo log")

    from collectors.aap.collect_aap import load_aap_controllers

    controllers = load_aap_controllers()
    if not controllers:
        sys.exit("No AAP controllers loaded. Set STARGATE_AAP_CONTROLLERS_FILE or the "
                 "STARGATE_AAP_* environment variables.")

    conn = _connect(args.database_url)
    try:
        cur = conn.cursor()
        rows = gather(cur, args.days, args.limit)
        print(f"candidate source events: {len(rows)} "
              f"({sum(r[4] for r in rows)} classless polls, last {args.days} days)")

        enriched, outcomes = fetch_and_plan(rows, controllers, args.workers)
        for name in ("enrich", "specific", "no_detail", "unchanged", "no_controller"):
            print(f"  {name:14s} {outcomes[name]:5d} events  "
                  f"{outcomes[f'{name}_polls']:5d} polls")

        if enriched:
            print(f"would recover evidence for {len(enriched)} events "
                  f"({sum(e['polls'] for e in enriched)} polls) "
                  f"across {len({e['old'] for e in enriched})} distinct stored texts")
            for entry in enriched[:5]:
                print(f"  se#{entry['source_event_id']} job {entry['job_id']}: "
                      f"{entry['old'][:48]!r} -> {entry['new'][:72]!r}")
            if len(enriched) > 5:
                print(f"  ... and {len(enriched) - 5} more")

        if args.apply and enriched:
            write_backup(enriched, args.backup)
            events_updated, evals_updated = apply_enrichment(conn, enriched)
            print(f"applied: {events_updated} source events, {evals_updated} evaluations")
            print(f"undo log: {args.backup}")
        elif not args.apply:
            print("dry run only — nothing written")
    finally:
        conn.rollback()
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
