"""RED/GREEN TDD — Auto LLM analysis wired into MV refresh loop."""

from datetime import datetime, timezone

from db.models import EvaluationRecord, ProposedClassification


class TestAutoLLM:
    """Auto-LLM analysis must find and classify unclassified failures."""

    def test_auto_llm_module_exists(self):
        from engine.auto_llm import run_auto_analysis
        assert callable(run_auto_analysis)

    def test_no_failures_returns_zero(self, db):
        from engine.auto_llm import run_auto_analysis
        result = run_auto_analysis(db)
        assert result["classified"] == 0

    def test_already_classified_skipped(self, db):
        from engine.auto_llm import run_auto_analysis
        db.add(EvaluationRecord(
            run_id="run-1", stage_id="deployment-ready", outcome="fail",
            failure_class="pods_not_ready", message="test failure",
            evaluated_at=datetime.now(timezone.utc),
        ))
        db.add(ProposedClassification(
            run_id="run-1", stage_id="deployment-ready",
            proposed_class="pods_not_ready", confidence=0.9,
            proposed_at=datetime.now(timezone.utc),
        ))
        db.commit()

        result = run_auto_analysis(db)
        assert result["classified"] == 0

    def test_auto_llm_in_mv_refresh(self):
        """auto_llm must be called in the MV refresh loop."""
        from pathlib import Path
        src = Path(__file__).parent.parent / "api" / "app.py"
        text = src.read_text()
        assert "run_auto_analysis" in text

    def test_max_calls_per_cycle_enforced(self):
        from engine.auto_llm import MAX_CALLS_PER_CYCLE
        assert MAX_CALLS_PER_CYCLE <= 20


class TestAutoClassifyPromptContract:
    """The auto pipeline must send the classify prompt's task/format template.

    Regression for the 2026-10-29 production failure: _classify_failure sent
    evidence-only user content, so the model invented its own JSON schema
    ({"failure_classification": ...}), failed the quality gate on every call,
    and classified nothing ("classified 0, errors 20").
    """

    def test_classify_sends_prompt_template_and_taxonomy(self, db):
        from unittest.mock import patch
        from engine import auto_llm

        class _Ev:
            run_id = "r1"
            stage_id = "s1"
            message = "pod crashed with OOMKilled"
            lab_code = "lab-x"
            cluster_name = "c1"
            failure_class = None
            criteria_results = None

        captured = {}

        def fake_call_llm(**kwargs):
            captured.update(kwargs)
            return {
                "success": True,
                "content": '{"proposed_class": "oom_killed", "conditions": ["pod restart detected"], "confidence": 0.9, "reasoning": "exit 137"}',
                "metric_id": None, "usage": {}, "latency_ms": 1,
                "finish_reason": "stop", "error": None,
            }

        with patch("api.llm.call_llm", fake_call_llm):
            auto_llm._classify_failure(db, _Ev())

        user_content = captured["messages"][1]["content"]
        assert "## Task" in user_content, "must include the prompt's task template"
        assert '"proposed_class"' in user_content, "must include the JSON format contract"
        assert "## Known Failure Classes" in user_content
        # The taxonomy list (what the flywheel qualified), not a hardcoded
        # sandbox-only list.
        assert "teardown_stuck" in user_content or "ceph_health_warning" in user_content

    def test_persisted_proposal_quality_details_are_json_serializable(self, db):
        """Regression for the 2026-10-29 production crash: quality_details
        carried a datetime from model_dump(), so every quality-passing
        classify crashed the proposal INSERT (no proposal since June 2)."""
        import json as _json
        from datetime import datetime, timezone
        from unittest.mock import patch
        from db.models import ProposedClassification
        from engine import auto_llm

        class _Ev:
            run_id = "r-json"
            stage_id = "s1"
            message = "pod crashed with OOMKilled exit 137"
            lab_code = "lab-json"
            cluster_name = "c1"
            failure_class = None
            criteria_results = None

        def fake_call_llm(**kwargs):
            return {
                "success": True,
                "content": '{"proposed_class": "oom_killed", "conditions": ["exit code 137"], "confidence": 0.9, "reasoning": "OOMKilled exit 137"}',
                "metric_id": None, "usage": {}, "latency_ms": 1,
                "finish_reason": "stop", "error": None,
            }

        with patch("api.llm.call_llm", fake_call_llm):
            auto_llm._classify_failure(db, _Ev())

        proposal = db.query(ProposedClassification).filter(
            ProposedClassification.run_id == "r-json").one()
        if proposal.quality_details is not None:
            # Must round-trip through the JSON serializer used by the DB.
            _json.dumps(proposal.quality_details)
            assert "timestamp" not in proposal.quality_details or isinstance(
                proposal.quality_details.get("timestamp"), str)


class TestUnclassifiedBacklog:
    """The loop has to find unclassified work, not just the newest rows.

    Production sat at 2,068 unclassified failures across 344 distinct texts,
    every one already proposed, and run_auto_analysis returned "all failures
    already classified" every cycle forever. The candidate query now groups by
    the dedup key instead of ordering the newest 60 rows.
    """

    def test_a_new_text_is_found_even_when_the_newest_rows_are_covered(self, db, monkeypatch):
        from datetime import timedelta
        from engine import auto_llm

        now = datetime.now(timezone.utc)
        covered_text = "Unknown error"
        for i in range(3):
            db.add(EvaluationRecord(
                run_id=f"run-new-{i}", stage_id="aap-provisioning", outcome="fail",
                failure_class="unclassified", message=covered_text,
                evaluated_at=now - timedelta(minutes=i),
            ))
            db.add(ProposedClassification(
                run_id=f"run-new-{i}", stage_id="aap-provisioning",
                original_message=covered_text, proposed_class="pod_pending",
                confidence=0.7, proposed_at=now,
            ))
        db.add(EvaluationRecord(
            run_id="run-old", stage_id="aap-provisioning", outcome="fail",
            failure_class="unclassified", message="Could not find storagesystem.yaml.j2",
            evaluated_at=now - timedelta(days=3),
        ))
        db.commit()

        seen = []
        monkeypatch.setattr(auto_llm, "_classify_failure",
                            lambda db, ev: seen.append(ev.run_id) or {"proposed_class": "lab_content_missing"})

        result = auto_llm.run_auto_analysis(db)

        assert seen == ["run-old"]
        assert result["classified"] == 1

    def test_one_text_is_classified_once_even_with_many_rows(self, db, monkeypatch):
        from engine import auto_llm

        for i in range(5):
            db.add(EvaluationRecord(
                run_id=f"run-{i}", stage_id="aap-provisioning", outcome="fail",
                failure_class="unclassified", message="One or more items failed",
                evaluated_at=datetime.now(timezone.utc),
            ))
        db.commit()

        seen = []
        monkeypatch.setattr(auto_llm, "_classify_failure",
                            lambda db, ev: seen.append(ev.run_id) or {"proposed_class": "pod_pending"})

        auto_llm.run_auto_analysis(db)

        # Five polls, one message, one decision.
        assert len(seen) == 1


class TestApprovalAppliesTheClass:
    """Approving a proposal has to change the evaluations it was about.

    Before this, review flipped reviewed/approved on the proposal row and
    nothing else: 1,618 proposals, 0 approved, and every failure still
    unclassified. Approval is a decision about a message, so it applies to
    every poll carrying that text.
    """

    def test_approval_fills_every_classless_poll_with_that_text(self, db):
        from api.routers.dashboard.classification import review_classification
        from db.models import EvaluationRecord, ProposedClassification

        now = datetime.now(timezone.utc)
        message = "The command exited with a non-zero return code."
        for i in range(3):
            db.add(EvaluationRecord(
                run_id=f"r{i}", stage_id="aap-provisioning", outcome="fail",
                failure_class="unclassified", message=message, evaluated_at=now,
            ))
        # A different stage with the same text must not be touched.
        db.add(EvaluationRecord(
            run_id="other", stage_id="deployment-ready", outcome="fail",
            failure_class="unclassified", message=message, evaluated_at=now,
        ))
        proposal = ProposedClassification(
            run_id="r0", stage_id="aap-provisioning", original_message=message,
            proposed_class="aap_job_failure", confidence=0.8, proposed_at=now,
        )
        db.add(proposal)
        db.commit()

        result = review_classification(proposal.id, {"action": "approve"}, db)

        assert result["applied_to"] == 3
        db.expire_all()
        rows = db.query(EvaluationRecord).filter_by(stage_id="aap-provisioning").all()
        assert {r.failure_class for r in rows} == {"aap_job_failure"}
        assert db.query(EvaluationRecord).filter_by(run_id="other").one().failure_class == "unclassified"

    def test_approval_never_overwrites_a_scanner_class(self, db):
        from api.routers.dashboard.classification import review_classification
        from db.models import EvaluationRecord, ProposedClassification

        now = datetime.now(timezone.utc)
        message = "Unknown error"
        db.add(EvaluationRecord(
            run_id="keep", stage_id="aap-provisioning", outcome="fail",
            failure_class="pod_pending", message=message, evaluated_at=now,
        ))
        proposal = ProposedClassification(
            run_id="keep", stage_id="aap-provisioning", original_message=message,
            proposed_class="aap_job_timeout", confidence=0.7, proposed_at=now,
        )
        db.add(proposal)
        db.commit()

        assert review_classification(proposal.id, {"action": "approve"}, db)["applied_to"] == 0
        db.expire_all()
        assert db.query(EvaluationRecord).filter_by(run_id="keep").one().failure_class == "pod_pending"

    def test_rejection_changes_no_evaluation(self, db):
        from api.routers.dashboard.classification import review_classification
        from db.models import EvaluationRecord, ProposedClassification

        db.add(EvaluationRecord(
            run_id="r1", stage_id="aap-provisioning", outcome="fail",
            failure_class="unclassified", message="Unknown error",
            evaluated_at=datetime.now(timezone.utc),
        ))
        proposal = ProposedClassification(
            run_id="r1", stage_id="aap-provisioning", original_message="Unknown error",
            proposed_class="pod_pending", confidence=0.7,
            proposed_at=datetime.now(timezone.utc),
        )
        db.add(proposal)
        db.commit()

        result = review_classification(proposal.id, {"action": "reject"}, db)

        assert result["applied_to"] == 0
        db.expire_all()
        assert db.query(EvaluationRecord).filter_by(run_id="r1").one().failure_class == "unclassified"
