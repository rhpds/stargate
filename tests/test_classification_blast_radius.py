"""Approving a proposal has to show its reach before it lands.

The proposal queue is a list of *messages*, not of individual polls. Measured
against production on 2026-12-11, `Unknown error` alone covered 702 failed
polls in seven days, and 3,814 distinct texts existed lifetime. A review
surface that says only "approve" invites a click whose size nobody saw, so the
API now reports the row count per proposal and refuses an approval wider than
:data:`WIDE_APPROVAL_ROWS` until the count is confirmed.
"""

from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from api.routers.dashboard import classification as cls
from db.models import EvaluationRecord, ProposedClassification


@pytest.fixture(autouse=True)
def _fresh_impact_cache():
    cls._impact_cache["data"] = None
    cls._impact_cache["ts"] = 0.0
    yield
    cls._impact_cache["data"] = None
    cls._impact_cache["ts"] = 0.0


def _fails(db, message, n, stage="aap-provisioning", failure_class="unclassified"):
    now = datetime.now(timezone.utc)
    db.add_all([
        EvaluationRecord(
            run_id=f"r{i}", stage_id=stage, outcome="fail",
            failure_class=failure_class, message=message, evaluated_at=now,
        )
        for i in range(n)
    ])
    db.commit()


def _proposal(db, message, proposed_class="aap_job_failure", stage="aap-provisioning"):
    p = ProposedClassification(
        run_id="r0", stage_id=stage, original_message=message,
        proposed_class=proposed_class, confidence=0.8,
        proposed_at=datetime.now(timezone.utc),
    )
    db.add(p)
    db.commit()
    return p


class TestTheQueueShowsTheReach:
    def test_each_proposal_reports_how_many_polls_it_covers(self, db):
        _fails(db, "Unknown error", 3)
        _fails(db, "One or more items failed", 1)
        _fails(db, "Unknown error", 2, stage="deployment-ready")
        _proposal(db, "Unknown error")

        rows = cls.list_proposed_classifications(db)

        assert rows[0]["matching_rows"] == 3
        assert rows[0]["stage_id"] == "aap-provisioning"

    def test_already_classified_polls_are_not_counted(self, db):
        _fails(db, "Unknown error", 2)
        _fails(db, "Unknown error", 4, failure_class="pod_pending")
        _proposal(db, "Unknown error")

        assert cls.list_proposed_classifications(db)[0]["matching_rows"] == 2

    def test_the_count_drops_after_an_approval(self, db):
        _fails(db, "Unknown error", 3)
        p = _proposal(db, "Unknown error")

        cls.review_classification(p.id, {"action": "approve", "expected_rows": 3}, db)

        assert cls.list_proposed_classifications(db)[0]["matching_rows"] == 0


class TestAWideApprovalCannotHappenSilently:
    def test_a_bare_approve_is_refused_above_the_threshold(self, db):
        _fails(db, "Unknown error", cls.WIDE_APPROVAL_ROWS + 1)
        p = _proposal(db, "Unknown error")

        with pytest.raises(HTTPException) as err:
            cls.review_classification(p.id, {"action": "approve"}, db)

        assert err.value.status_code == 409
        assert str(cls.WIDE_APPROVAL_ROWS + 1) in err.value.detail

    def test_refusal_changes_nothing(self, db):
        _fails(db, "Unknown error", cls.WIDE_APPROVAL_ROWS + 1)
        p = _proposal(db, "Unknown error")

        with pytest.raises(HTTPException):
            cls.review_classification(p.id, {"action": "approve"}, db)

        db.expire_all()
        proposal = db.query(ProposedClassification).filter_by(id=p.id).one()
        assert proposal.reviewed is False
        assert proposal.approved is None
        assert db.query(EvaluationRecord).filter_by(failure_class="aap_job_failure").count() == 0

    def test_the_same_approve_lands_once_the_count_is_confirmed(self, db):
        n = cls.WIDE_APPROVAL_ROWS + 1
        _fails(db, "Unknown error", n)
        p = _proposal(db, "Unknown error")

        result = cls.review_classification(
            p.id, {"action": "approve", "expected_rows": n}, db,
        )

        assert result["applied_to"] == n
        assert result["matching_rows"] == n

    def test_a_small_approval_needs_no_confirmation(self, db):
        _fails(db, "Unknown error", 3)
        p = _proposal(db, "Unknown error")

        assert cls.review_classification(p.id, {"action": "approve"}, db)["applied_to"] == 3


class TestTheReviewedCountIsChecked:
    def test_a_count_that_no_longer_matches_is_refused(self, db):
        _fails(db, "Unknown error", 3)
        p = _proposal(db, "Unknown error")

        with pytest.raises(HTTPException) as err:
            cls.review_classification(p.id, {"action": "approve", "expected_rows": 9}, db)

        assert err.value.status_code == 409
        assert "3" in err.value.detail
        assert db.query(EvaluationRecord).filter_by(failure_class="aap_job_failure").count() == 0

    def test_a_non_integer_count_is_rejected(self, db):
        _fails(db, "Unknown error", 1)
        p = _proposal(db, "Unknown error")

        with pytest.raises(HTTPException) as err:
            cls.review_classification(p.id, {"action": "approve", "expected_rows": "many"}, db)

        assert err.value.status_code == 422


class TestTheOldClientSpellingStillWorks:
    def test_approved_boolean_is_an_alias_for_action(self, db):
        from api.routers.dashboard.classification import review_classification

        _fails(db, "Unknown error", 2)
        p = _proposal(db, "Unknown error")

        result = review_classification(p.id, {"approved": True}, db)

        assert result["status"] == "approved"
        assert result["applied_to"] == 2

    def test_approved_false_rejects(self, db):
        _fails(db, "Unknown error", 2)
        p = _proposal(db, "Unknown error")

        result = cls.review_classification(p.id, {"approved": False}, db)

        assert result["status"] == "rejected"
        assert result["applied_to"] == 0
        assert db.query(EvaluationRecord).filter_by(failure_class="unclassified").count() == 2


class TestTheCountCanUseItsPartialIndex:
    """The count is unusable without `idx_eval_classless_stage_msg` (8.4 s).

    A partial index is only used when the query's expression is *identical* to
    the indexed one, and a bind parameter is not identical to a literal. These
    pin the rendering, because the failure mode is silent: the count still
    returns the right number, just slowly.
    """

    def test_the_prefix_renders_literally(self):
        from sqlalchemy.dialects import postgresql

        sql = str(cls._message_prefix().compile(dialect=postgresql.dialect()))

        assert sql == "substr(coalesce(evaluations.message, ''), 1, 100)"

    def test_the_approve_lookup_uses_the_same_expression(self, db):
        from sqlalchemy.dialects import postgresql

        sql = str(cls._classless_query(db, "aap-provisioning", "Unknown error")
                  .statement.compile(dialect=postgresql.dialect()))

        assert "substr(coalesce(evaluations.message, ''), 1, 100)" in sql
        assert "coalesce(evaluations.message, %(" not in sql


class TestProposalsThatCannotBeApplied:
    def test_a_proposal_that_matches_nothing_is_refused(self, db):
        # The message was rewritten after the proposal was stored (the evidence
        # backfill did this to 666 events on 2026-12-11).
        _fails(db, "Unknown error (rc=1 | stderr=boom)", 2)
        p = _proposal(db, "Unknown error")

        with pytest.raises(HTTPException) as err:
            cls.review_classification(p.id, {"action": "approve"}, db)

        assert err.value.status_code == 409
        assert "0 classless polls" in err.value.detail
        db.expire_all()
        assert db.query(ProposedClassification).filter_by(id=p.id).one().reviewed is False

    def test_a_proposal_the_scanner_already_covered_still_approves(self, db):
        # The message exists; every poll carrying it is already classified.
        # Approving must not error and must not overwrite the scanner's class.
        _fails(db, "Unknown error", 2, failure_class="pod_pending")
        p = _proposal(db, "Unknown error")

        result = cls.review_classification(p.id, {"action": "approve"}, db)

        assert result["applied_to"] == 0
        assert result["status"] == "approved"
        assert db.query(EvaluationRecord).filter_by(failure_class="pod_pending").count() == 2

    def test_a_proposal_without_a_message_is_refused(self, db):
        _fails(db, "Unknown error", 2)
        p = _proposal(db, None)

        with pytest.raises(HTTPException) as err:
            cls.review_classification(p.id, {"action": "approve"}, db)

        assert err.value.status_code == 422
        assert db.query(EvaluationRecord).filter_by(failure_class="aap_job_failure").count() == 0

    def test_a_proposal_without_a_class_is_refused(self, db):
        _fails(db, "Unknown error", 2)
        p = _proposal(db, "Unknown error", proposed_class="")

        with pytest.raises(HTTPException) as err:
            cls.review_classification(p.id, {"action": "approve"}, db)

        assert err.value.status_code == 422


class TestGateRejectionsAreNotProposals:
    """The negative cache must stay out of the reviewer's queue.

    `engine.auto_llm` writes a row with `proposed_class = GATE_REJECTED_MARKER`
    and `quality_passed = false` when the quality gate rejects a proposal; the
    row exists only so the same text is not re-proposed every cycle. It is not
    a proposal and must neither appear in the list nor be approvable — an
    approval would relabel polls with a sentinel string.

    The legacy 487 rows with `quality_passed IS NULL` must stay visible: NULL is
    not FALSE in SQL, and a naive `~quality_passed.is_(False)` would hide them.
    """

    def test_rejection_rows_are_hidden_from_the_list(self, db):
        from engine.auto_llm import GATE_REJECTED_MARKER

        _proposal(db, "a real proposal")
        db.add(ProposedClassification(
            run_id="r9", stage_id="aap-provisioning", original_message="rejected text",
            proposed_class=GATE_REJECTED_MARKER, confidence=0.0,
            proposed_at=datetime.now(timezone.utc), quality_passed=False,
            quality_outcome="red",
        ))
        db.commit()

        classes = [p["proposed_class"] for p in cls.list_proposed_classifications(db)]
        assert GATE_REJECTED_MARKER not in classes
        assert "aap_job_failure" in classes

    def test_legacy_null_quality_rows_stay_visible(self, db):
        now = datetime.now(timezone.utc)
        db.add(ProposedClassification(
            run_id="legacy", stage_id="aap-provisioning", original_message="old text",
            proposed_class="pod_pending", confidence=0.6, proposed_at=now,
            quality_passed=None,
        ))
        db.commit()

        classes = [p["proposed_class"] for p in cls.list_proposed_classifications(db)]
        assert "pod_pending" in classes

    def test_approving_a_rejection_row_is_refused(self, db):
        from engine.auto_llm import GATE_REJECTED_MARKER

        p = ProposedClassification(
            run_id="r9", stage_id="aap-provisioning", original_message="rejected text",
            proposed_class=GATE_REJECTED_MARKER, confidence=0.0,
            proposed_at=datetime.now(timezone.utc), quality_passed=False,
            quality_outcome="red",
        )
        db.add(p)
        db.commit()

        with pytest.raises(HTTPException) as exc:
            cls.review_classification(p.id, {"action": "approve"}, db)
        assert exc.value.status_code == 409
