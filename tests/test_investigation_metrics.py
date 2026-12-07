"""Investigation classification metrics (api/investigation_metrics.py).

The point of these gauges is to make two invisible failure modes visible:
completed investigations that never state a verdict, and a lifecycle feed
that has stopped producing new reclamation ground truth while its refreshed
timestamps keep looking current.
"""

from datetime import datetime, timedelta, timezone

import pytest

from api import investigation_metrics
from db.models import InvestigationRecord, ResolutionRecord


NOW = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)


def _inv(db, job_id, *, verdict, status="complete", review_state="unreviewed",
         created_at=None):
    db.add(InvestigationRecord(
        job_id=job_id,
        lab_code="sandbox-abc-ocp4-cluster",
        cluster="ocpv07",
        trigger_type="auto_anomalous",
        status=status,
        trust_dimensions=None if verdict is None else {"verdict": verdict},
        created_at=created_at or NOW - timedelta(hours=1),
        review_state=review_state,
    ))
    db.commit()


def _reclaimed(db, lab_code, when):
    db.add(ResolutionRecord(
        lab_code=lab_code,
        failure_class="lifecycle_complete",
        resolution_type="reclaimed",
        resolved_by="aap_destroy_job",
        detected_at=when,
        resolved_at=when,
    ))
    db.commit()


def test_verdicts_are_grouped_and_counted_including_missing(db):
    from api.metrics import investigations_by_verdict

    _inv(db, "job-1", verdict="TRANSIENT")
    _inv(db, "job-2", verdict="TRANSIENT")
    _inv(db, "job-3", verdict="ACTIONABLE")
    _inv(db, "job-4", verdict="UNKNOWN")
    # A completed report with no Verdict section is its own bucket, not UNKNOWN.
    _inv(db, "job-5", verdict=None)

    investigation_metrics.refresh(db, now=NOW)

    assert investigations_by_verdict.labels(verdict="TRANSIENT")._value.get() == 2
    assert investigations_by_verdict.labels(verdict="ACTIONABLE")._value.get() == 1
    assert investigations_by_verdict.labels(verdict="UNKNOWN")._value.get() == 1
    assert investigations_by_verdict.labels(verdict="none")._value.get() == 1


def test_rows_outside_the_window_do_not_count(db, monkeypatch):
    from api.metrics import investigations_by_verdict

    monkeypatch.setenv("STARGATE_INVESTIGATION_METRIC_WINDOW_DAYS", "7")
    _inv(db, "job-new", verdict="ACTIONABLE")
    # The same unclassified outcome from a month ago is history, not a
    # current quality signal: a lifetime count could only ever grow.
    _inv(db, "job-old", verdict=None, created_at=NOW - timedelta(days=30))

    investigation_metrics.refresh(db, now=NOW)

    assert investigations_by_verdict.labels(verdict="ACTIONABLE")._value.get() == 1
    assert investigations_by_verdict.labels(verdict="none")._value.get() == 0


def test_the_window_is_configurable(db, monkeypatch):
    from api.metrics import investigations_by_verdict

    _inv(db, "job-old", verdict="UNKNOWN", created_at=NOW - timedelta(days=20))

    monkeypatch.setenv("STARGATE_INVESTIGATION_METRIC_WINDOW_DAYS", "7")
    investigation_metrics.refresh(db, now=NOW)
    assert investigations_by_verdict.labels(verdict="UNKNOWN")._value.get() == 0

    monkeypatch.setenv("STARGATE_INVESTIGATION_METRIC_WINDOW_DAYS", "30")
    investigation_metrics.refresh(db, now=NOW)
    assert investigations_by_verdict.labels(verdict="UNKNOWN")._value.get() == 1


def test_a_verdict_that_stops_occurring_reports_zero(db):
    from api.metrics import investigations_by_verdict

    _inv(db, "job-1", verdict="UNKNOWN")
    investigation_metrics.refresh(db, now=NOW)
    assert investigations_by_verdict.labels(verdict="UNKNOWN")._value.get() == 1

    _inv(db, "job-2", verdict="TRANSIENT", review_state="reviewed")
    db.query(InvestigationRecord).filter_by(job_id="job-1").update(
        {"trust_dimensions": {"verdict": "TRANSIENT"}}
    )
    db.commit()
    investigation_metrics.refresh(db, now=NOW)

    # Snapshot semantics: no UNKNOWN rows left, so the series must not keep
    # reporting the previous value.
    assert investigations_by_verdict.labels(verdict="UNKNOWN")._value.get() == 0
    assert investigations_by_verdict.labels(verdict="TRANSIENT")._value.get() == 2


def test_review_backlog_counts_only_completed_unreviewed(db):
    from api.metrics import investigation_review_backlog

    _inv(db, "job-1", verdict="TRANSIENT", review_state="unreviewed")
    _inv(db, "job-2", verdict="TRANSIENT", review_state="unreviewed")
    _inv(db, "job-3", verdict="TRANSIENT", review_state="reviewed")
    _inv(db, "job-4", verdict="TRANSIENT", review_state="rejected")
    # Still running: not work the reviewer can do yet.
    _inv(db, "job-5", verdict=None, status="running", review_state="unreviewed")

    investigation_metrics.refresh(db, now=NOW)

    assert investigation_review_backlog._value.get() == 2


def test_lifecycle_age_uses_newest_new_record(db):
    from api.metrics import lifecycle_outcome_age

    _reclaimed(db, "lab-a", NOW - timedelta(hours=30))
    _reclaimed(db, "lab-b", NOW - timedelta(hours=3))

    investigation_metrics.refresh(db, now=NOW)

    assert lifecycle_outcome_age._value.get() == 3 * 3600


def test_lifecycle_age_ignores_other_resolution_kinds(db):
    from api.metrics import lifecycle_outcome_age

    db.add(ResolutionRecord(
        lab_code="sandbox-x",
        failure_class="probe_failure",
        resolution_type="self_resolved",
        detected_at=NOW - timedelta(minutes=1),
        resolved_at=NOW - timedelta(minutes=1),
    ))
    _reclaimed(db, "lab-a", NOW - timedelta(hours=10))

    investigation_metrics.refresh(db, now=NOW)

    # A recent self-resolution says nothing about the reclamation feed: only
    # a newly written reclamation record may move this gauge.
    assert lifecycle_outcome_age._value.get() == 10 * 3600


def test_refresh_survives_a_broken_session(db, monkeypatch):
    # Called from a background thread; a query failure must not kill the loop.
    monkeypatch.setattr(db, "query", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    investigation_metrics.refresh(db, now=NOW)  # must not raise
