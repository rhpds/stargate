"""Reclamation resolution records — the lifecycle ground truth.

TDD: written before record_reclamation_resolution exists. The approved
diagnosis (investigation 2612, Nov 13 2026) named the gap: legitimate
teardowns complete without a resolution record, so the evaluator fires
on the absent namespace, the survival curve lacks the closure event,
and the feedback loops miss the ground truth. The remedy: every
reclamation-outcome/v1 RECLAIMED observation writes one.
"""

from datetime import datetime, timezone

import pytest

from db.models import ResolutionRecord


class TestRecordReclamationResolution:
    def test_reclaimed_writes_resolution_record(self, db):
        from db import repository
        rec = repository.record_reclamation_resolution(
            db, lab_code="sandbox-x-lab1", cluster="ocpv09",
            source="aap_destroy_job", source_ref="job-12345",
            occurred_at=datetime.now(timezone.utc))
        assert rec.id is not None
        assert rec.resolution_type == "reclaimed"
        assert rec.resolution_action == "aap_destroy_job:job-12345"
        assert rec.failure_class == "lifecycle_complete"
        db.refresh(rec)
        rows = db.query(ResolutionRecord).filter_by(lab_code="sandbox-x-lab1").all()
        assert len(rows) == 1

    def test_idempotent_per_source_ref(self, db):
        """The same destroy job processed twice writes one record —
        the idempotency every durable event in this platform carries."""
        from db import repository
        now = datetime.now(timezone.utc)
        repository.record_reclamation_resolution(
            db, lab_code="sandbox-y-lab1", cluster="c", source="aap_destroy_job",
            source_ref="job-777", occurred_at=now)
        second = repository.record_reclamation_resolution(
            db, lab_code="sandbox-y-lab1", cluster="c", source="aap_destroy_job",
            source_ref="job-777", occurred_at=now)
        assert second is None  # dedup: no second record
        rows = db.query(ResolutionRecord).filter_by(lab_code="sandbox-y-lab1").all()
        assert len(rows) == 1

    def test_audit_evidence_carries_the_contract(self, db):
        from db import repository
        import json
        rec = repository.record_reclamation_resolution(
            db, lab_code="sandbox-z-lab1", cluster="c", source="namespace_recycled",
            source_ref="sandbox-z-lab1", occurred_at=datetime.now(timezone.utc))
        evidence = rec.audit_evidence if isinstance(rec.audit_evidence, dict) \
            else json.loads(rec.audit_evidence or "{}")
        assert evidence.get("contract") == "reclamation-outcome/v1"
        assert evidence.get("outcome") == "reclaimed"

    def test_destroyed_healthy_has_no_ttr(self, db):
        """A lab torn down with no failing evaluation resolved nothing:
        detected_at == resolved_at (the reclaim moment) and ttr_seconds is
        NULL — zero would claim an instant resolution of a failure that
        never existed."""
        from db import repository
        now = datetime.now(timezone.utc)
        rec = repository.record_reclamation_resolution(
            db, lab_code="sandbox-w-lab1", cluster="c", source="aap_destroy_job",
            source_ref="job-999", occurred_at=now)
        assert rec.detected_at is not None
        assert rec.resolved_at is not None
        assert rec.ttr_seconds is None

    @staticmethod
    def _eval(db, lab, outcome, at, n):
        from db.models import EvaluationRecord
        db.add(EvaluationRecord(
            run_id=f"run-{lab}-{n}", stage_id="namespace-ready", outcome=outcome,
            failure_class="namespace_missing" if outcome == "fail" else None,
            evaluated_at=at, lab_code=lab, cluster_name="c"))
        db.commit()

    def test_ttr_is_the_terminal_failure_episode(self, db):
        """A failure the lab recovered from was resolved by the recovery,
        not the teardown: detection is the first fail AFTER the last pass."""
        from db import repository
        from datetime import timedelta
        base = datetime.now(timezone.utc) - timedelta(hours=4)
        lab = "sandbox-ep-lab1"
        self._eval(db, lab, "fail", base, 1)                    # old episode
        self._eval(db, lab, "pass", base + timedelta(hours=1), 2)  # recovered
        self._eval(db, lab, "fail", base + timedelta(hours=3), 3)  # terminal
        rec = repository.record_reclamation_resolution(
            db, lab_code=lab, cluster="c", source="aap_destroy_job",
            source_ref="job-ep1", occurred_at=base + timedelta(hours=4))
        assert rec.ttr_seconds is not None
        assert abs(rec.ttr_seconds - 3600.0) < 5.0, rec.ttr_seconds  # 1h, not 4h

    def test_never_passed_lab_ttr_from_first_fail(self, db):
        from db import repository
        from datetime import timedelta
        base = datetime.now(timezone.utc) - timedelta(hours=5)
        lab = "sandbox-np-lab1"
        self._eval(db, lab, "fail", base, 1)
        self._eval(db, lab, "fail", base + timedelta(hours=1), 2)
        rec = repository.record_reclamation_resolution(
            db, lab_code=lab, cluster="c", source="aap_destroy_job",
            source_ref="job-np1", occurred_at=base + timedelta(hours=5))
        assert rec.ttr_seconds is not None
        assert abs(rec.ttr_seconds - 18000.0) < 5.0, rec.ttr_seconds  # 5h
