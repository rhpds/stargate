#!/usr/bin/env python3
"""Re-key knowledge entries from the sandbox that failed to the failure itself.

Every entry published before 2026-12-10 is keyed on an ephemeral sandbox
namespace:

    sandbox-66lf5-ocp4-cluster:readiness_probe_failed

A sandbox name never recurs, so `find_knowledge` could only ever reach those
rows through its 0.7 substring path, and the version-bump path in
`publish_reviewed_knowledge` could never fire. New publications now use
`{catalog_item}:{failure_class}`; this rewrites the existing rows to match.

It reads `metadata_json.lab_code` / `metadata_json.failure_class`, falling back
to splitting the stored signature, then assigns each entry its new signature.
Entries that collapse onto one signature are versioned in review order, and
only the newest stays active — the older ones are retired with `retired_at`
set, exactly as a republication would do. `provenance.rekeyed_from` records the
old key so a specific diagnosis can still be traced.

Usage:
  python3 -m scripts.rekey_knowledge_entries                  # dry run
  python3 -m scripts.rekey_knowledge_entries --apply \
      --backup /tmp/knowledge-rekey.csv                       # write
  python3 -m scripts.rekey_knowledge_entries --revert /tmp/knowledge-rekey.csv

`--apply` writes a CSV of the old and new keys before writing; `--revert`
reads it and restores the previous signature, version and active flag. A dry
run writes nothing and commits nothing.
"""

import argparse
import csv
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

CSV_FIELDS = [
    "id", "old_signature", "old_version", "old_active",
    "new_signature", "new_version", "new_active",
]


def _source_parts(entry) -> Tuple[str, str]:
    """The lab_code and failure_class an entry was published from."""
    meta = entry.metadata_json or {}
    lab_code = meta.get("lab_code")
    failure_class = meta.get("failure_class")
    if lab_code or failure_class:
        return lab_code or "", failure_class or ""
    catalog, _, classes = (entry.signature or "").partition(":")
    return catalog, classes


def _plan(db) -> List[Dict]:
    """Compute the new key and version for every entry, without writing."""
    from db.models import KnowledgeEntry
    from engine.knowledge_signature import knowledge_signature

    entries = db.query(KnowledgeEntry).order_by(KnowledgeEntry.id).all()
    groups: Dict[str, list] = {}
    for entry in entries:
        lab_code, failure_class = _source_parts(entry)
        groups.setdefault(knowledge_signature(lab_code, failure_class), []).append(entry)

    plan = []
    for signature, group in groups.items():
        # Oldest first, so the newest entry ends up as the active survivor.
        group.sort(key=lambda e: (e.reviewed_at, e.id))
        for index, entry in enumerate(group):
            plan.append({
                "id": entry.id,
                "old_signature": entry.signature,
                "old_version": entry.version,
                "old_active": entry.active,
                "new_signature": signature,
                "new_version": index + 1,
                "new_active": entry is group[-1] and entry.active,
            })
    plan.sort(key=lambda row: row["id"])
    return plan


def _apply(db, plan: List[Dict]) -> int:
    from db.models import KnowledgeEntry

    entries = {
        entry.id: entry
        for entry in db.query(KnowledgeEntry).filter(
            KnowledgeEntry.id.in_([row["id"] for row in plan])
        ).all()
    }
    now = datetime.now(timezone.utc)
    changed = sum(
        1 for row in plan
        if (row["old_signature"], row["old_version"], row["old_active"])
        != (row["new_signature"], row["new_version"], row["new_active"])
    )

    # Two phases. Updating signatures directly can transiently collide on
    # uq_knowledge_signature_version when two old keys map to one new key;
    # parking every row on its own temporary key first makes the final write
    # collision-free in any flush order.
    for row in plan:
        entry = entries[row["id"]]
        entry.signature = f"__rekey__{entry.id}"
        entry.version = 0
    db.flush()

    for row in plan:
        entry = entries[row["id"]]
        entry.signature = row["new_signature"]
        entry.version = row["new_version"]
        entry.active = row["new_active"]
        if not row["new_active"] and entry.retired_at is None:
            entry.retired_at = now
        if row["old_signature"] != row["new_signature"]:
            provenance = entry.provenance if isinstance(entry.provenance, dict) else {}
            entry.provenance = {**provenance, "rekeyed_from": row["old_signature"]}
    db.commit()
    return changed


def _revert(db, rows: List[Dict]) -> int:
    from db.models import KnowledgeEntry

    entries = {
        entry.id: entry
        for entry in db.query(KnowledgeEntry).filter(
            KnowledgeEntry.id.in_([int(row["id"]) for row in rows])
        ).all()
    }
    for row in rows:
        entry = entries.get(int(row["id"]))
        if entry is None:
            continue
        entry.signature = f"__revert__{entry.id}"
        entry.version = 0
    db.flush()
    restored = 0
    for row in rows:
        entry = entries.get(int(row["id"]))
        if entry is None:
            continue
        entry.signature = row["old_signature"]
        entry.version = int(row["old_version"])
        entry.active = str(row["old_active"]).lower() in ("true", "1", "yes")
        if entry.active:
            entry.retired_at = None
        restored += 1
    db.commit()
    return restored


def _write_backup(path: str, plan: List[Dict]) -> None:
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(plan)


def _read_backup(path: str) -> List[Dict]:
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Re-key knowledge entries to {catalog_item}:{failure_class}.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="write the change (default is a dry run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="explicit dry run; the default, and refused together with --apply")
    parser.add_argument("--backup", default="",
                        help="CSV of old/new keys, read back by --revert (apply only)")
    parser.add_argument("--revert", metavar="PATH",
                        help="restore the old keys recorded in this CSV")
    args = parser.parse_args(argv)

    if args.dry_run and args.apply:
        parser.error("--dry-run and --apply are mutually exclusive")

    from db.database import get_session_factory

    db = get_session_factory()()
    try:
        if args.revert:
            rows = _read_backup(args.revert)
            restored = _revert(db, rows)
            print(f"reverted {restored} of {len(rows)} knowledge entries")
            return 0

        plan = _plan(db)
        collapsing = len(plan) - len({row["new_signature"] for row in plan})
        retiring = sum(1 for row in plan if not row["new_active"])
        if not args.apply:
            print(
                f"dry run: {len(plan)} entries, {len({r['new_signature'] for r in plan})} "
                f"distinct new signatures, {collapsing} collision(s), "
                f"{retiring} entry/entries would be retired; nothing written"
            )
            for row in plan:
                print(
                    f"  {row['id']}: {row['old_signature']} v{row['old_version']} "
                    f"-> {row['new_signature']} v{row['new_version']} "
                    f"active={row['new_active']}"
                )
            return 0

        if args.backup:
            _write_backup(args.backup, plan)
        changed = _apply(db, plan)
    finally:
        db.close()

    print(
        f"applied: re-keyed {len(plan)} entries, {changed} changed, "
        f"{retiring} retired"
        + (f"; rollback CSV {args.backup}" if args.backup else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
