"""Teardown is a lifecycle outcome, not a failure (E1, decision D1).

The wrong label is the defect. Production 2026-12-09: 1,251 of 3,537 failing
labs fail **only** after their last pass, 97% of `namespace_missing` labs are
in that group, and the single most common recorded recovery is the lab being
reclaimed (24,480 of 35,804 resolutions in 90 days). A reclaimed lab is not a
broken lab, and every dashboard that counts failing labs inherits the error.

D1 fixed the shape: a reclaimed lab evaluates `pass` **with** a lifecycle tag
(`lifecycle_state = 'reclaimed'`), not a fourth `outcome` value and not
`indeterminate`. This file pins the two halves it can pin: the
reclassification, and the fact that absence alone is not a reason to
reclassify anything.

It cannot pin the third half, and the honest status of this change depends on
saying so: **this file gives both tables the same key, and production did not.**
A read-only dry run on 2026-12-09 over seven days of absences found 4,785
`namespace_missing` rows / 1,573 labs and 0 that `reclamation_state_for()` would
explain — `evaluations.lab_code` is a namespace, reclamation rows are keyed by
lab template. The bridge that resolves one to the other (`lab_placements`,
`collectors/babylon/collect_placement_identity.py`) has its own file,
`test_placement_identity.py`, because it is a different mechanism with a
different failure mode (wrong string extracted, stale placement, rebound
namespace). The 1,251-labs figure is an upper bound; the bridge makes 36% of
reclaims reachable, the RHPDS catalog-keyed ones still are not. See
`engine/lifecycle.py` for the measurement.
"""

from datetime import datetime, timedelta, timezone

import pytest

from db.models import EvaluationRecord, ResolutionRecord
from engine.lifecycle import (
    ABSENCE_CLASS,
    RECLAIMED,
    apply,
    explains_absence,
    lifecycle_classification_enabled,
    reclassify,
)
from engine.models import StageOutcome
from engine.rubric_evaluator import CriterionResult, EvaluationResult


def absent(stage_id="namespace-ready", message="Required criteria failed: namespace_exists"):
    return EvaluationResult(
        stage_id=stage_id,
        outcome=StageOutcome.FAIL,
        failure_class=ABSENCE_CLASS,
        message=message,
        criteria_results=[
            CriterionResult(name="namespace_exists", required=True, passed=False,
                            present=True),
        ],
    )


# ---------------------------------------------------------------------------
# The engine: what counts as an absence, and what the flag means
# ---------------------------------------------------------------------------

class TestExplainsAbsence:
    def test_namespace_missing_is_the_absence_observation(self):
        assert explains_absence(absent())

    def test_other_failures_are_not_absences(self):
        other = EvaluationResult(
            stage_id="route-ready", outcome=StageOutcome.FAIL,
            failure_class="route_missing", message="Required criteria failed",
        )
        assert not explains_absence(other)

    def test_warn_is_never_reclassified(self):
        """A warn is a separate signal (optional criteria unobserved). It must
        never be promoted to pass, tagged or not."""
        warned = EvaluationResult(
            stage_id="route-ready", outcome=StageOutcome.WARN,
            failure_class=ABSENCE_CLASS, message="Optional criteria failed",
        )
        assert not explains_absence(warned)

    def test_pass_is_not_an_absence(self):
        passed = EvaluationResult(stage_id="namespace-ready", outcome=StageOutcome.PASS)
        assert not explains_absence(passed)

    def test_unobserved_namespace_is_an_absence(self):
        """P0.3 made an unobserved key INDETERMINATE instead of a manufactured
        `namespace_missing`. The reclaim reclassification must still see it."""
        unobserved = EvaluationResult(
            stage_id="namespace-ready", outcome=StageOutcome.INDETERMINATE,
            message="Criteria unobserved: namespace_exists",
            criteria_results=[
                CriterionResult(name="namespace_exists", required=True, passed=None, present=False),
            ],
        )
        assert explains_absence(unobserved)

    def test_unrelated_indeterminate_is_not_an_absence(self):
        """An unknown HTTP probe on a namespace that was observed present is
        not a reason to call the lab reclaimed."""
        unrelated = EvaluationResult(
            stage_id="route-ready", outcome=StageOutcome.INDETERMINATE,
            message="Criteria unobserved: health_endpoint_returns_200",
            criteria_results=[
                CriterionResult(name="service_exists", required=True, passed=True, present=True),
                CriterionResult(name="namespace_exists", required=True, passed=True, present=True),
                CriterionResult(name="health_endpoint_returns_200", required=False, passed=None, present=True),
            ],
        )
        assert not explains_absence(unrelated)


class TestFlag:
    def test_default_is_on(self, monkeypatch):
        """The fixed behaviour is the default, or the fix never runs."""
        monkeypatch.delenv("STARGATE_LIFECYCLE_CLASSIFICATION", raising=False)
        assert lifecycle_classification_enabled()

    @pytest.mark.parametrize("value", ["false", "0", "off", "no"])
    def test_false_values_disable(self, monkeypatch, value):
        monkeypatch.setenv("STARGATE_LIFECYCLE_CLASSIFICATION", value)
        assert not lifecycle_classification_enabled()

    def test_apply_is_a_noop_when_disabled(self, monkeypatch):
        monkeypatch.setenv("STARGATE_LIFECYCLE_CLASSIFICATION", "false")
        result, tag = apply(absent(), RECLAIMED)
        assert result.outcome is StageOutcome.FAIL
        assert result.failure_class == ABSENCE_CLASS
        assert tag is None


class TestReclassify:
    def test_keeps_the_observation_and_drops_the_failure_class(self):
        result = reclassify(absent(), RECLAIMED)
        assert result.outcome is StageOutcome.PASS
        # A passing row carrying `namespace_missing` would be counted as a
        # failure by every query that groups on the class and reads `outcome`
        # second — and `create_evaluation` would write a resolution record for
        # it. The class moves into the message instead.
        assert result.failure_class is None
        assert result.sub_class is None
        assert ABSENCE_CLASS in result.message
        assert RECLAIMED in result.message
        assert result.criteria_results[0].name == "namespace_exists"
        assert result.criteria_results[0].passed is False

    def test_none_tag_changes_nothing(self):
        result = absent()
        same, tag = apply(result, None)
        assert same is result
        assert tag is None


# ---------------------------------------------------------------------------
# The production path: POST /runs/{run}/stages/{stage}/evaluate
# ---------------------------------------------------------------------------

def _reclaim(db, lab_code, *, at, source_ref="job-1", source="aap_destroy_job"):
    from db import repository
    return repository.record_reclamation_resolution(
        db, lab_code=lab_code, cluster="ocpv09", source=source,
        source_ref=source_ref, occurred_at=at,
    )


def _run_with_namespace_outcome(client, run_id, lab_code, *, namespace_exists):
    assert client.post("/runs", json={
        "run_id": run_id, "demo_id": "sandbox-x-lab", "namespace": lab_code,
        "requested_by": "test-user", "rubric_version": "v0.1.0",
        "lab_code": lab_code, "cluster_name": "ocpv09",
    }).status_code == 201
    assert client.post(f"/runs/{run_id}/stages/namespace-ready/start").status_code == 201
    response = client.post(
        f"/runs/{run_id}/stages/namespace-ready/evaluate",
        json={"evidence": {"namespace_exists": namespace_exists}},
    )
    assert response.status_code == 200, response.text
    return response.json()


class TestEvaluateStage:
    def test_unobserved_absence_with_a_reclaim_is_still_a_tagged_pass(self, client, db):
        """P0.3: an empty evidence set is INDETERMINATE, not
        `namespace_missing`. A reclaimed lab whose namespace nobody managed to
        read must still be tagged reclaimed, not left unknown — that was the
        pre-change behaviour and it is the correct classification."""
        lab = "sandbox-unobserved-reclaimed"
        _reclaim(db, lab, at=datetime.now(timezone.utc) - timedelta(minutes=5))

        assert client.post("/runs", json={
            "run_id": "run-unobserved-reclaimed", "demo_id": "sandbox-x-lab",
            "namespace": lab, "requested_by": "test-user",
            "rubric_version": "v0.1.0", "lab_code": lab, "cluster_name": "ocpv09",
        }).status_code == 201
        assert client.post(
            "/runs/run-unobserved-reclaimed/stages/namespace-ready/start"
        ).status_code == 201
        body = client.post(
            "/runs/run-unobserved-reclaimed/stages/namespace-ready/evaluate",
            json={"evidence": {}},
        ).json()

        assert body["outcome"] == "pass"
        assert body["failure_class"] is None
        assert RECLAIMED in body["message"]
        assert any(c["name"] == "namespace_exists" and c["passed"] is None
                   for c in body["criteria"])
        row = db.query(EvaluationRecord).filter_by(
            run_id="run-unobserved-reclaimed").one()
        assert row.lifecycle_state == RECLAIMED

    def test_unobserved_absence_without_a_reclaim_is_indeterminate(self, client, db):
        """No reclaim record, no observation: unknown. It must not be
        manufactured into a failure, nor excused as a teardown."""
        lab = "sandbox-unobserved-live"
        assert client.post("/runs", json={
            "run_id": "run-unobserved-live", "demo_id": "sandbox-x-lab",
            "namespace": lab, "requested_by": "test-user",
            "rubric_version": "v0.1.0", "lab_code": lab, "cluster_name": "ocpv09",
        }).status_code == 201
        assert client.post(
            "/runs/run-unobserved-live/stages/namespace-ready/start"
        ).status_code == 201
        body = client.post(
            "/runs/run-unobserved-live/stages/namespace-ready/evaluate",
            json={"evidence": {}},
        ).json()

        assert body["outcome"] == "indeterminate"
        assert body["failure_class"] is None
        row = db.query(EvaluationRecord).filter_by(run_id="run-unobserved-live").one()
        assert row.lifecycle_state is None

    def test_reclaimed_absence_is_a_tagged_pass(self, client, db):
        lab = "sandbox-reclaimed-lab"
        _reclaim(db, lab, at=datetime.now(timezone.utc) - timedelta(minutes=5))

        body = _run_with_namespace_outcome(client, "run-reclaimed", lab, namespace_exists=False)

        assert body["outcome"] == "pass"
        assert body["failure_class"] is None
        assert ABSENCE_CLASS in body["message"]
        assert RECLAIMED in body["message"]
        # The observation still travels with the row.
        assert any(c["name"] == "namespace_exists" and c["passed"] is False
                   for c in body["criteria"])

        row = db.query(EvaluationRecord).filter_by(run_id="run-reclaimed").one()
        assert row.outcome == "pass"
        assert row.failure_class is None
        assert row.lifecycle_state == RECLAIMED

    def test_stage_and_event_follow_the_reclassification(self, client, db, monkeypatch):
        """The row, the stage status and the bus event must not disagree."""
        from api.routers import runs
        emitted = []
        monkeypatch.setattr(runs._event_bus, "emit", emitted.append)

        lab = "sandbox-consistent-lab"
        _reclaim(db, lab, at=datetime.now(timezone.utc) - timedelta(minutes=5))

        body = _run_with_namespace_outcome(client, "run-consistent", lab, namespace_exists=False)
        assert body["outcome"] == "pass"

        report = client.get("/runs/run-consistent/report").json()
        assert report["stages"][0]["status"] == "passed"
        assert [e.event_type for e in emitted] == ["evaluation.passed"]

    def test_no_lifecycle_record_leaves_the_failure_alone(self, client, db):
        """Absence without evidence is not a reclaim. This is the majority of
        real failures, and it must keep failing."""
        body = _run_with_namespace_outcome(
            client, "run-no-evidence", "sandbox-unevidenced-lab", namespace_exists=False)

        assert body["outcome"] == "fail"
        assert body["failure_class"] == ABSENCE_CLASS
        row = db.query(EvaluationRecord).filter_by(run_id="run-no-evidence").one()
        assert row.lifecycle_state is None

    def test_flag_off_restores_previous_labelling(self, client, db, monkeypatch):
        monkeypatch.setenv("STARGATE_LIFECYCLE_CLASSIFICATION", "false")
        lab = "sandbox-flag-off-lab"
        _reclaim(db, lab, at=datetime.now(timezone.utc) - timedelta(minutes=5))

        body = _run_with_namespace_outcome(client, "run-flag-off", lab, namespace_exists=False)

        assert body["outcome"] == "fail"
        assert body["failure_class"] == ABSENCE_CLASS
        row = db.query(EvaluationRecord).filter_by(run_id="run-flag-off").one()
        assert row.lifecycle_state is None

    def test_stale_reclaim_does_not_excuse_a_new_failure(self, client, db):
        """A reclaim followed by a real pass means the lab came back. Absence
        now is a new episode, not the old teardown."""
        lab = "sandbox-came-back-lab"
        reclaimed_at = datetime.now(timezone.utc) - timedelta(hours=2)
        _reclaim(db, lab, at=reclaimed_at)
        db.add(EvaluationRecord(
            run_id="run-came-back-pass", stage_id="namespace-ready", outcome="pass",
            failure_class=None, message="All criteria passed",
            criteria_results=[], lab_code=lab, cluster_name="ocpv09",
            evaluated_at=reclaimed_at + timedelta(minutes=1),
        ))
        db.commit()

        body = _run_with_namespace_outcome(client, "run-came-back", lab, namespace_exists=False)

        assert body["outcome"] == "fail"
        assert body["failure_class"] == ABSENCE_CLASS
        row = db.query(EvaluationRecord).filter_by(run_id="run-came-back").one()
        assert row.lifecycle_state is None

    def test_tagged_pass_is_not_the_lab_coming_back(self, client, db):
        """The first absence is tagged pass. If that tag counted as a recovery,
        the lab would flip to `fail` on the very next scan while still torn
        down — the original bug, spread over two cycles."""
        lab = "sandbox-stays-reclaimed-lab"
        _reclaim(db, lab, at=datetime.now(timezone.utc) - timedelta(minutes=5))

        first = _run_with_namespace_outcome(
            client, "run-stays-1", lab, namespace_exists=False)
        second = _run_with_namespace_outcome(
            client, "run-stays-2", lab, namespace_exists=False)

        assert first["outcome"] == "pass"
        assert second["outcome"] == "pass"
        rows = db.query(EvaluationRecord).filter_by(lab_code=lab).order_by(
            EvaluationRecord.id).all()
        assert [r.lifecycle_state for r in rows] == [RECLAIMED, RECLAIMED]

    def test_other_failures_are_untouched_by_a_reclaim(self, client, db):
        """A reclaim is against the namespace, not the health. A route failure
        on a live lab stays a failure."""
        lab = "sandbox-healthy-lab"
        _reclaim(db, lab, at=datetime.now(timezone.utc) - timedelta(minutes=5))

        assert client.post("/runs", json={
            "run_id": "run-route-fail", "demo_id": "sandbox-x-lab", "namespace": lab,
            "requested_by": "test-user", "rubric_version": "v0.1.0",
            "lab_code": lab, "cluster_name": "ocpv09",
        }).status_code == 201
        assert client.post("/runs/run-route-fail/stages/route-ready/start").status_code == 201
        body = client.post("/runs/run-route-fail/stages/route-ready/evaluate", json={
            "evidence": {"route_exists": False, "service_exists": True},
        }).json()
        assert body["outcome"] == "fail"
        assert body["failure_class"] == "route_missing"
        row = db.query(EvaluationRecord).filter_by(run_id="run-route-fail").one()
        assert row.lifecycle_state is None


# ---------------------------------------------------------------------------
# The evidence lookup itself
# ---------------------------------------------------------------------------

class TestReclamationStateFor:
    def test_namespace_recycled_is_not_evidence(self, db):
        """`namespace_recycled` is attributed from "no evaluations in 30 min",
        which is indistinguishable from a missed scan. It cannot excuse an
        absence."""
        from db import repository
        db.add(ResolutionRecord(
            lab_code="sandbox-inferred-lab", cluster="ocpv09",
            failure_class=ABSENCE_CLASS, resolution_type="namespace_recycled",
            detected_at=datetime.now(timezone.utc) - timedelta(hours=1),
            resolved_at=datetime.now(timezone.utc) - timedelta(minutes=30),
        ))
        db.commit()
        assert repository.reclamation_state_for(db, lab_code="sandbox-inferred-lab") is None

    def test_reclamation_in_the_future_does_not_count_yet(self, db):
        from db import repository
        _reclaim(db, "sandbox-future-lab", at=datetime.now(timezone.utc) + timedelta(minutes=5))
        assert repository.reclamation_state_for(db, lab_code="sandbox-future-lab") is None

    def test_requires_a_lab_code(self, db):
        from db import repository
        assert repository.reclamation_state_for(db, lab_code=None) is None
        assert repository.reclamation_state_for(db, lab_code="") is None

    def test_most_recent_reclaim_wins(self, db):
        from db import repository
        lab = "sandbox-two-reclaims-lab"
        now = datetime.now(timezone.utc)
        _reclaim(db, lab, at=now - timedelta(hours=3), source_ref="job-old")
        _reclaim(db, lab, at=now - timedelta(minutes=10), source_ref="job-new")
        assert repository.reclamation_state_for(db, lab_code=lab) == RECLAIMED

    def test_the_reclaim_episode_itself_is_not_a_recovery(self, db):
        """`api.app._record_gap_detections` writes the AAP destroy-job success
        as a `pass` row (`run_id = gap-reclaim-*`) in the same cycle as the
        reclamation record. Counting it as "the lab came back" would make the
        lookup answer None for exactly the reclamations it exists to explain."""
        from db import repository
        lab = "sandbox-gap-episode-lab"
        now = datetime.now(timezone.utc)
        _reclaim(db, lab, at=now - timedelta(seconds=2), source_ref="job-gap")
        db.add(EvaluationRecord(
            run_id="gap-reclaim-9f2c1d", stage_id="destroy-complete", outcome="pass",
            failure_class=None, message="AAP destroy job succeeded",
            criteria_results=[], lab_code=lab, cluster_name="",
            evaluated_at=now - timedelta(seconds=1),
        ))
        db.commit()
        assert repository.reclamation_state_for(db, lab_code=lab) == RECLAIMED


# ---------------------------------------------------------------------------
# Coupling E7: absence must not authorize a lifecycle mutation
# ---------------------------------------------------------------------------

def _catalog():
    from pathlib import Path
    import yaml
    path = Path(__file__).resolve().parents[1] / "remediations" / "catalog.yaml"
    return {entry["id"]: entry for entry in yaml.safe_load(path.read_text())}


class TestAbsenceCannotAuthorizeALifecycleMutation:
    """`namespace_missing` used to be the routing key for `sandbox-api:delete`
    and `sandbox-api:replace` (roadmap coupling E7, "C1 must land with the
    re-keying, not before it"). After C1 the class means only "absent with no
    lifecycle evidence" — the ambiguous resident that may be mid-provision.
    Deleting or replacing a placement on that assertion can destroy a lab the
    platform is still building, so those entries are fail-closed until E7 keys
    them on a settled failed provision."""

    def test_delete_is_not_reachable_from_absence(self):
        entry = _catalog()["reclaim_sandbox_placement"]
        assert entry["commands"] == ["sandbox-api:delete:{placement_uuid}"]
        assert not any("namespace_missing" in c for c in entry["allowed_when"])

    def test_replace_is_not_reachable_from_absence(self):
        entry = _catalog()["recreate_missing_namespace"]
        assert entry["commands"] == ["sandbox-api:replace:{placement_uuid}"]
        assert not any("namespace_missing" in c for c in entry["allowed_when"])

    def test_no_catalog_entry_deletes_on_absence(self):
        """The invariant, not just today's two entries."""
        for entry in _catalog().values():
            mutates = any(cmd.startswith(("sandbox-api:delete", "sandbox-api:replace"))
                          for cmd in entry.get("commands", []))
            if mutates:
                assert not any("namespace_missing" in c for c in entry.get("allowed_when", [])), \
                    f"{entry['id']} still authorizes on absence"

    def test_creating_a_namespace_stays_a_recommendation(self):
        """`oc new-project` is a suggestion, not an execution path, so it may
        stay keyed on absence — it cannot destroy a mid-provision lab."""
        entry = _catalog()["create_namespace"]
        assert entry["mode"] == "recommend_only"



# ---------------------------------------------------------------------------
# Idle-stop (D1's shape, second lifecycle state): the controller's doing
# ---------------------------------------------------------------------------

from engine.lifecycle import IDLE_STOPPED, apply_idle_stop, explains_idle_stop


def _route_failure(stage_id="route-ready"):
    return EvaluationResult(
        stage_id=stage_id,
        outcome=StageOutcome.FAIL,
        failure_class="service_has_no_endpoints",
        message="Entry criterion not met: service_has_ready_endpoints",
        criteria_results=[
            CriterionResult(name="service_has_ready_endpoints", required=True,
                            passed=False, present=True),
        ],
    )


class TestIdleStopGate:
    def test_only_failures_qualify(self):
        result = EvaluationResult(
            stage_id="route-ready", outcome=StageOutcome.PASS, failure_class=None,
            message="ok", criteria_results=[],
        )
        assert explains_idle_stop(result, {"idle_stopped": True}) is False

    def test_only_annotated_evidence_qualifies(self):
        assert explains_idle_stop(_route_failure(), {"idle_stopped": True}) is True
        assert explains_idle_stop(_route_failure(), {"idle_stopped": False}) is False
        assert explains_idle_stop(_route_failure(), {}) is False

    def test_idle_stopped_failure_becomes_a_tagged_pass(self):
        result, tag = apply_idle_stop(_route_failure(), {"idle_stopped": True})
        assert tag == IDLE_STOPPED
        assert result.outcome is StageOutcome.PASS
        assert result.failure_class is None
        # The observation survives in the message and the criteria.
        assert "reclassified" in result.message
        assert result.criteria_results[0].passed is False

    def test_unannotated_failure_is_left_alone(self):
        result, tag = apply_idle_stop(_route_failure(), {"idle_stopped": False})
        assert tag is None
        assert result.outcome is StageOutcome.FAIL

    def test_evaluate_stage_tags_an_idle_stopped_route_ready(self, client, db):
        """End-to-end: the evaluator must stop failing what the idle-stop
        controller deliberately scaled to zero (535 phantom failures/day)."""
        lab = "sandbox-idle-lab"
        assert client.post("/runs", json={
            "run_id": "run-idle-lab", "demo_id": "sandbox-x-lab",
            "namespace": lab, "requested_by": "test-user",
            "rubric_version": "v0.1.0", "lab_code": lab, "cluster_name": "ocpv09",
        }).status_code == 201
        assert client.post(
            "/runs/run-idle-lab/stages/route-ready/start").status_code == 201
        body = client.post(
            "/runs/run-idle-lab/stages/route-ready/evaluate",
            json={"evidence": {
                "service_exists": True, "route_exists": True,
                "service_has_ready_endpoints": False, "ready_endpoint_count": 0,
                "idle_stopped": True,
            }},
        ).json()

        assert body["outcome"] == "pass"
        assert body["failure_class"] is None
        assert IDLE_STOPPED in body["message"]
        row = db.query(EvaluationRecord).filter_by(run_id="run-idle-lab").one()
        assert row.lifecycle_state == IDLE_STOPPED

    def test_evaluate_stage_does_not_touch_a_real_route_failure(self, client, db):
        lab = "sandbox-broken-lab"
        assert client.post("/runs", json={
            "run_id": "run-broken-lab", "demo_id": "sandbox-x-lab",
            "namespace": lab, "requested_by": "test-user",
            "rubric_version": "v0.1.0", "lab_code": lab, "cluster_name": "ocpv09",
        }).status_code == 201
        assert client.post(
            "/runs/run-broken-lab/stages/route-ready/start").status_code == 201
        body = client.post(
            "/runs/run-broken-lab/stages/route-ready/evaluate",
            json={"evidence": {
                "service_exists": True, "route_exists": True,
                "service_has_ready_endpoints": False, "ready_endpoint_count": 0,
                "idle_stopped": False,
            }},
        ).json()

        assert body["outcome"] == "fail"
        assert body["failure_class"] == "service_has_no_endpoints"
        row = db.query(EvaluationRecord).filter_by(run_id="run-broken-lab").one()
        assert row.lifecycle_state is None
