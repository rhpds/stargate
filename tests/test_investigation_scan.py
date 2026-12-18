"""Tests for the investigation scan's candidate selection.

The scan used to aggregate in SQL with `string_agg(DISTINCT failure_class, ',')`
and take `failure_classes[0]`. That aggregate has no ORDER BY, so Postgres
returns the values sorted alphabetically: the "top" failure class was the
alphabetically first one, and it keyed the entire gate — attention, dedup,
budget, learned suppression and the investigation's own label. A namespace
failing mostly `service_has_no_endpoints` was judged as `datavolume_failed`.

These tests pin what actually reaches the gate: the class with the most
failures, the stage that class failed on, and the newest evaluation of it.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest


LAB = "sandbox-ab12c-ocp4-cluster"
OTHER = "sandbox-zz99z-ocp4-cluster"


def _fail(db, lab, failure_class, stage, minutes_ago=5, cluster="east"):
    from db.models import EvaluationRecord
    row = EvaluationRecord(
        run_id=f"run-{lab}-{failure_class}-{stage}-{minutes_ago}-{id(object())}",
        stage_id=stage,
        outcome="fail",
        failure_class=failure_class,
        lab_code=lab,
        cluster_name=cluster,
        evaluated_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _scan(db, **env):
    from api.app import _scan_for_investigations
    import logging

    decisions = []

    def fake_gate(db_, lab_code, failure_class, cluster, stage_id="", record_decision=True):
        decisions.append({
            "lab_code": lab_code,
            "failure_class": failure_class,
            "cluster": cluster,
            "stage_id": stage_id,
        })
        return True, "attention=stuck: failing longer than p95", "stuck"

    defaults = {
        "STARGATE_INVESTIGATE_MAX_PER_SCAN": "10",
        "STARGATE_INVESTIGATE_DEDUP_HOURS": "4",
    }
    defaults.update(env)
    with patch("engine.attention_classifier.should_auto_investigate", side_effect=fake_gate), \
         patch.dict("os.environ", defaults):
        _scan_for_investigations(db, logging.getLogger("test.scan"))
    return decisions


def _queued(db):
    from db.models import InvestigationRecord
    return db.query(InvestigationRecord).order_by(InvestigationRecord.id).all()


class TestDominantFailureClass:
    def test_most_frequent_class_wins_not_the_alphabetically_first(self, db):
        """`datavolume_failed` sorts before `service_has_no_endpoints`."""
        for i in range(5):
            _fail(db, LAB, "service_has_no_endpoints", "service-ready", minutes_ago=5 + i)
        _fail(db, LAB, "datavolume_failed", "storage-ready", minutes_ago=30)

        decisions = _scan(db)

        assert len(decisions) == 1
        assert decisions[0]["failure_class"] == "service_has_no_endpoints"

    def test_failing_stage_reaches_the_gate(self, db):
        for i in range(4):
            _fail(db, LAB, "pods_crashlooping", "pod-ready", minutes_ago=5 + i)
        _fail(db, LAB, "pods_crashlooping", "vm-ready", minutes_ago=1)

        decisions = _scan(db)

        # Newest row of the dominant class decides the stage, not the oldest.
        assert decisions[0]["stage_id"] == "vm-ready"

    def test_triggering_eval_is_the_newest_row_of_the_dominant_class(self, db):
        old = _fail(db, LAB, "pods_crashlooping", "pod-ready", minutes_ago=60)
        newest = _fail(db, LAB, "pods_crashlooping", "pod-ready", minutes_ago=4)
        # A newer row of another class must not become the trigger.
        _fail(db, LAB, "datavolume_failed", "storage-ready", minutes_ago=1)

        _scan(db)

        queued = _queued(db)
        assert len(queued) == 1
        assert queued[0].triggering_eval_id == newest.id
        assert queued[0].triggering_eval_id != old.id

    def test_secondary_classes_are_kept_in_the_label(self, db):
        for i in range(3):
            _fail(db, LAB, "service_has_no_endpoints", "service-ready", minutes_ago=5 + i)
        _fail(db, LAB, "datavolume_failed", "storage-ready", minutes_ago=10)

        _scan(db)

        label = _queued(db)[0].failure_class
        assert label.split(", ")[0] == "service_has_no_endpoints"
        assert "datavolume_failed" in label

    def test_trigger_type_records_the_attention_kind(self, db):
        _fail(db, LAB, "pods_crashlooping", "pod-ready")

        _scan(db)

        assert _queued(db)[0].trigger_type == "auto_stuck"


class TestCandidateOrdering:
    def test_most_failing_namespace_is_considered_first(self, db):
        """With a one-per-scan cap, whichever namespace is first is the only
        one looked at; it used to be whatever the group-by emitted."""
        for i in range(2):
            _fail(db, LAB, "pods_crashlooping", "pod-ready", minutes_ago=5 + i)
        for i in range(6):
            _fail(db, OTHER, "pods_crashlooping", "pod-ready", minutes_ago=5 + i)

        decisions = _scan(db, STARGATE_INVESTIGATE_MAX_PER_SCAN="1")

        assert len(decisions) == 1
        assert decisions[0]["lab_code"] == OTHER
        assert len(_queued(db)) == 1

    def test_old_failures_outside_the_window_are_not_candidates(self, db):
        _fail(db, LAB, "pods_crashlooping", "pod-ready", minutes_ago=60 * 5)

        decisions = _scan(db)

        assert decisions == []
        assert _queued(db) == []


class TestPlatformServices:
    def test_a_platform_service_is_not_a_lab(self, db):
        """`sandbox-assignment-api` carries the prefix but is a service."""
        _fail(db, "sandbox-assignment-api", "pods_crashlooping", "pod-ready")

        decisions = _scan(db)

        assert decisions == []
