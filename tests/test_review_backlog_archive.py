"""Archiving is a queue decision, not a verdict on the diagnosis.

On 2026-12-10, 3,218 of 3,227 investigations were `unreviewed`, 2,351 of them
older than 30 days. The queue could never be cleared, so `unreviewed` stopped
meaning "needs a decision" and the page's "unreviewed" count became a measure
of history. Archiving moves those rows to their own state and changes nothing
else: the diagnosis, root cause and status stay exactly as they were, and
`reviewed_by` stays NULL because no human reviewed them.
"""

from datetime import datetime, timedelta, timezone

import pytest

from db.models import InvestigationRecord
from db.repository import (
    archive_stale_investigations,
    list_investigations,
    revert_archived_investigations,
)


def count_in_state(db, state):
    return db.query(InvestigationRecord).filter(
        InvestigationRecord.review_state == state,
    ).count()


def investigation(db, *, days_old=0, **overrides):
    values = dict(
        job_id=f"archive-{days_old}-{overrides.get('lab_code', 'lab')}",
        lab_code="sandbox-ab12c-ocp4-cluster", cluster="ocpv06",
        namespace="sandbox-ab12c-ocp4-cluster",
        failure_class="readiness_probe_failed", trigger_type="auto_anomalous",
        status="complete", analysis="Diagnosis text", root_cause="Probe timeout",
        remediation_suggestion="Raise initialDelaySeconds",
        trust_dimensions={"verdict": "ACTIONABLE"},
        review_state="unreviewed", diagnosis_version=1, fallback=False,
        created_at=datetime.now(timezone.utc) - timedelta(days=days_old),
    )
    values.update(overrides)
    row = InvestigationRecord(**values)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@pytest.fixture
def backlog(db):
    return {
        "recent": investigation(db, days_old=5, job_id="recent"),
        "stale": investigation(db, days_old=40, job_id="stale"),
        "stale_error": investigation(
            db, days_old=40, job_id="stale-error", status="error",
            root_cause=None, remediation_suggestion=None,
        ),
        "reviewed": investigation(
            db, days_old=40, job_id="reviewed", review_state="reviewed",
        ),
    }


def test_only_old_unreviewed_rows_are_selected(db, backlog):
    plan = archive_stale_investigations(db, older_than_days=30, apply=False)

    assert {row["id"] for row in plan["rows"]} == {
        backlog["stale"].id, backlog["stale_error"].id,
    }
    assert plan["examined"] == 2
    assert plan["archived"] == 0


def test_a_dry_run_writes_nothing(db, backlog):
    archive_stale_investigations(db, older_than_days=30, apply=False)

    for row in backlog.values():
        db.refresh(row)
    assert backlog["stale"].review_state == "unreviewed"
    assert count_in_state(db, "archived") == 0


def test_apply_moves_the_selected_rows_and_nothing_else(db, backlog):
    summary = archive_stale_investigations(db, older_than_days=30, apply=True)

    assert summary["archived"] == 2
    for key in ("stale", "stale_error"):
        db.refresh(backlog[key])
        assert backlog[key].review_state == "archived"
    for key in ("recent", "reviewed"):
        db.refresh(backlog[key])
        assert backlog[key].review_state in ("unreviewed", "reviewed")


def test_archiving_preserves_the_diagnosis_and_the_status(db, backlog):
    stale = backlog["stale_error"]
    before = (stale.status, stale.root_cause, stale.analysis, stale.reviewed_at)

    archive_stale_investigations(db, older_than_days=30, apply=True)

    db.refresh(stale)
    assert (stale.status, stale.root_cause, stale.analysis, stale.reviewed_at) == before
    assert stale.reviewed_by is None, "archiving is not a review"


def test_archiving_is_idempotent(db, backlog):
    archive_stale_investigations(db, older_than_days=30, apply=True)

    second = archive_stale_investigations(db, older_than_days=30, apply=True)

    assert second["examined"] == 0
    assert count_in_state(db, "archived") == 2


def test_archived_rows_leave_the_review_queue(db, backlog):
    archive_stale_investigations(db, older_than_days=30, apply=True)

    queue = list_investigations(db, review_state="unreviewed", limit=50)

    assert {row.id for row in queue} == {backlog["recent"].id}


def test_revert_moves_the_ids_back(db, backlog):
    summary = archive_stale_investigations(db, older_than_days=30, apply=True)
    ids = [row["id"] for row in summary["rows"]]

    restored = revert_archived_investigations(db, ids)

    assert restored == 2
    assert count_in_state(db, "archived") == 0
    assert count_in_state(db, "unreviewed") == 3


def test_revert_ignores_rows_that_moved_on(db, backlog):
    summary = archive_stale_investigations(db, older_than_days=30, apply=True)
    db.refresh(backlog["stale"])
    backlog["stale"].review_state = "reviewed"
    db.commit()

    restored = revert_archived_investigations(
        db, [row["id"] for row in summary["rows"]])

    assert restored == 1
    db.refresh(backlog["stale"])
    assert backlog["stale"].review_state == "reviewed"
