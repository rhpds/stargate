"""The re-key script: collapse sandbox-keyed entries onto failure classes.

The 9 entries published before the change are keyed on the sandbox that
produced them. Re-keying them is a data migration, so it is tested as one:
the plan is deterministic, collisions keep the newest entry active and retire
the rest, `provenance.rekeyed_from` records the old key, and the recorded plan
can be replayed to restore the old rows.
"""

from datetime import datetime, timedelta, timezone

from db.models import InvestigationRecord, KnowledgeEntry
from scripts.rekey_knowledge_entries import _apply, _plan, _revert


def investigation(db, job_id):
    row = InvestigationRecord(
        job_id=job_id, lab_code="sandbox-ab12c-ocp4-cluster", cluster="ocpv06",
        failure_class="readiness_probe_failed", trigger_type="manual",
        status="complete", review_state="reviewed", diagnosis_version=1,
        fallback=False, created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def entry(db, *, inv, signature, lab_code, failure_class, minutes_ago=0):
    row = KnowledgeEntry(
        signature=signature, version=1, active=True,
        root_cause=f"root cause for {signature}", remediation="do the thing",
        metadata_json={"lab_code": lab_code, "failure_class": failure_class},
        provenance={"investigation_id": inv.id, "job_id": inv.job_id},
        investigation_id=inv.id, reviewed_by="operator",
        reviewed_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_colliding_keys_keep_the_newest_entry_active(db):
    first = entry(
        db, inv=investigation(db, "inv-1"),
        signature="sandbox-aaaaa-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-aaaaa-ocp4-cluster",
        failure_class="readiness_probe_failed", minutes_ago=10,
    )
    second = entry(
        db, inv=investigation(db, "inv-2"),
        signature="sandbox-bbbbb-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-bbbbb-ocp4-cluster",
        failure_class="readiness_probe_failed", minutes_ago=5,
    )

    plan = _plan(db)

    rows = {row["id"]: row for row in plan}
    assert rows[first.id]["new_signature"] == rows[second.id]["new_signature"] == \
        "ocp4-cluster:readiness_probe_failed"
    assert rows[first.id]["new_version"] == 1 and not rows[first.id]["new_active"]
    assert rows[second.id]["new_version"] == 2 and rows[second.id]["new_active"]


def test_apply_retires_the_loser_and_records_the_old_key(db):
    first = entry(
        db, inv=investigation(db, "inv-1"),
        signature="sandbox-aaaaa-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-aaaaa-ocp4-cluster",
        failure_class="readiness_probe_failed", minutes_ago=10,
    )
    second = entry(
        db, inv=investigation(db, "inv-2"),
        signature="sandbox-bbbbb-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-bbbbb-ocp4-cluster",
        failure_class="readiness_probe_failed", minutes_ago=5,
    )

    _apply(db, _plan(db))

    db.refresh(first)
    db.refresh(second)
    assert first.signature == second.signature == "ocp4-cluster:readiness_probe_failed"
    assert (first.version, second.version) == (1, 2)
    assert not first.active and first.retired_at is not None
    assert second.active
    assert first.provenance["rekeyed_from"] == \
        "sandbox-aaaaa-ocp4-cluster:readiness_probe_failed"


def test_distinct_classes_stay_distinct(db):
    ocp = entry(
        db, inv=investigation(db, "inv-1"),
        signature="sandbox-aaaaa-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-aaaaa-ocp4-cluster",
        failure_class="readiness_probe_failed",
    )
    rhel = entry(
        db, inv=investigation(db, "inv-2"),
        signature="sandbox-bbbbb-zt-rhelbu:showroom_pod_down",
        lab_code="sandbox-bbbbb-zt-rhelbu",
        failure_class="showroom_pod_down",
    )

    _apply(db, _plan(db))

    db.refresh(ocp)
    db.refresh(rhel)
    assert ocp.signature == "ocp4-cluster:readiness_probe_failed" and ocp.active
    assert rhel.signature == "zt-rhelbu:showroom_pod_down" and rhel.active


def test_the_plan_replays_to_restore_the_old_rows(db):
    first = entry(
        db, inv=investigation(db, "inv-1"),
        signature="sandbox-aaaaa-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-aaaaa-ocp4-cluster",
        failure_class="readiness_probe_failed", minutes_ago=10,
    )
    second = entry(
        db, inv=investigation(db, "inv-2"),
        signature="sandbox-bbbbb-ocp4-cluster:readiness_probe_failed",
        lab_code="sandbox-bbbbb-ocp4-cluster",
        failure_class="readiness_probe_failed", minutes_ago=5,
    )
    plan = _plan(db)
    _apply(db, plan)

    _revert(db, plan)

    db.refresh(first)
    db.refresh(second)
    assert first.signature == "sandbox-aaaaa-ocp4-cluster:readiness_probe_failed"
    assert second.signature == "sandbox-bbbbb-ocp4-cluster:readiness_probe_failed"
    assert first.active and second.active
    assert first.retired_at is None and second.retired_at is None
