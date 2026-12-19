"""_uncovered_groups must not truncate the candidate set before filtering.

Measured defect (production verification Dec 18 2026, rev 25): the query
applied `LIMIT MAX_CALLS_PER_CYCLE * 10` (= 200) to the *grouped* result and
the already-proposed filter ran Python-side in `run_auto_analysis`. With
3,323 candidate groups, 3,320 were outside the top-200 by count and therefore
unreachable — the same covered groups were re-offered every cycle and the
loop never converged on the long tail.
"""

from datetime import datetime, timezone

from db.models import EvaluationRecord, ProposedClassification

NOW = datetime.now(timezone.utc)


def _fail(run_id, stage_id, message, n=1):
    return [
        EvaluationRecord(
            run_id=f"{run_id}-{i}", stage_id=stage_id, outcome="fail",
            failure_class="unclassified", message=message, evaluated_at=NOW,
        )
        for i in range(n)
    ]


class TestUncoveredGroups:
    def test_no_top200_truncation(self, db):
        """250 distinct uncovered groups must all be reachable in one query.

        The old code returned at most 200 rows (LIMIT before filter), so
        groups 201+ were invisible to the caller no matter how many cycles
        ran.
        """
        from engine.auto_llm import _uncovered_groups

        for i in range(250):
            db.add_all(_fail(f"run-{i}", "aap-provisioning", f"failure text {i}"))
        db.commit()

        rows = _uncovered_groups(db)
        assert len(rows) == 250

    def test_covered_groups_excluded_in_sql(self, db):
        """A group with an existing proposal must be filtered out in SQL.

        Previously the filter ran in Python after the LIMIT, which is what
        made the truncation dishonest: covered groups occupied limit slots.
        """
        from engine.auto_llm import _uncovered_groups

        db.add_all(_fail("run-covered", "aap-provisioning", "covered text", n=5))
        db.add(ProposedClassification(
            run_id="run-covered-0", stage_id="aap-provisioning",
            original_message="covered text", proposed_class="pod_pending",
            confidence=0.7, proposed_at=NOW,
        ))
        db.add_all(_fail("run-fresh", "aap-provisioning", "fresh text"))
        db.commit()

        rows = _uncovered_groups(db)
        msgs = {(stage, msg) for stage, msg, _n, _sid in rows}
        assert ("aap-provisioning", "fresh text") in msgs
        assert ("aap-provisioning", "covered text") not in msgs

    def test_matching_uses_trimmed_first_100_chars_and_stage(self, db):
        """The SQL key must mirror the Python key: (stage_id, msg.strip()[:100])."""
        from engine.auto_llm import _uncovered_groups

        long_msg = "x" * 150
        db.add(ProposedClassification(
            run_id="p1", stage_id="aap-provisioning",
            original_message="  " + long_msg + "  ", proposed_class="pod_pending",
            confidence=0.7, proposed_at=NOW,
        ))
        # Same text, same stage -> covered (whitespace and >100 chars both OK).
        db.add_all(_fail("run-same", "aap-provisioning", long_msg))
        # Same text, different stage -> uncovered.
        db.add_all(_fail("run-other-stage", "deployment-ready", long_msg))
        db.commit()

        rows = _uncovered_groups(db)
        stages = {stage for stage, _msg, _n, _sid in rows}
        assert "deployment-ready" in stages
        assert "aap-provisioning" not in stages

    def test_gate_rejected_negative_cache_still_excludes_the_group(self, db):
        """The GATE_REJECTED_MARKER row is a proposal row; SQL must honor it.

        This is the convergence mechanism from tests/test_auto_llm.py::
        TestGateRejectionIsNotRetried — now enforced in SQL instead of only
        Python-side.
        """
        from engine.auto_llm import _uncovered_groups, GATE_REJECTED_MARKER

        db.add(ProposedClassification(
            run_id="p1", stage_id="aap-provisioning",
            original_message="always rejected text", proposed_class=GATE_REJECTED_MARKER,
            confidence=0.0, proposed_at=NOW,
        ))
        db.add_all(_fail("run-r", "aap-provisioning", "always rejected text"))
        db.commit()

        assert _uncovered_groups(db) == []

    def test_every_group_eventually_classified_across_cycles(self, db, monkeypatch):
        """End-to-end: 250 uncovered groups, 20 per cycle — all must converge.

        With the old limit-before-filter, only the top-200 groups were ever
        offered; the tail was re-scanned and re-skipped forever. Here the
        mocked classifier persists a proposal like the real one, so each
        cycle must make progress on a *new* group until none remain.
        """
        from engine import auto_llm

        total = 250
        for i in range(total):
            db.add_all(_fail(f"run-{i}", "aap-provisioning", f"failure text {i}"))
        db.commit()

        def fake_classify(db, ev):
            db.add(ProposedClassification(
                run_id=ev.run_id, stage_id=ev.stage_id,
                original_message=ev.message, proposed_class="pod_pending",
                confidence=0.7, proposed_at=NOW,
            ))
            db.commit()
            return {"proposed_class": "pod_pending"}

        monkeypatch.setattr(auto_llm, "_classify_failure", fake_classify)

        seen = set()
        for _ in range(20):  # plenty of cycles; convergence needs ~13
            result = auto_llm.run_auto_analysis(db)
            if result.get("classified", 0) == 0:
                break
        # Re-run one final time to confirm nothing is left.
        final = auto_llm.run_auto_analysis(db)

        # Every one of the 250 groups was classified exactly once.
        proposals = db.query(ProposedClassification).count()
        assert proposals == total
        assert final["classified"] == 0
        assert final.get("skipped") == "all failures already classified"
