"""Absence is unmeasured, not failed (P0.3) — normalizer layer.

Measured against production on 2026-12-09: of 8,001 failed evaluations in 24 h,
96 of a 400-failure sample (24.1%, 95% CI 19.9-28.3%, ~1,925/day) failed ONLY
on criteria whose key appeared in no raw observation. In 96/96 the evidence set
had zero rows for the resource supplying the missing key.

`ev.observed.get(key, False)` manufactured those failures before the evaluator
ever saw them. These tests pin the replacement: a key no row mentions
normalizes to None; a key a row observed as False stays False.

The mirror defect — absence scored as a *pass* — is pinned at the bottom:
`clone_duration_acceptable` and `inference_latency_acceptable` were `True`
constants in the normalizers for criteria no collector observes. They are
removed rather than made tri-state (which would have flipped every real pass of
those two stages to INDETERMINATE).
"""

from pathlib import Path

import pytest

from collectors.openshift.collect_resource_state import CollectedEvidence
from collectors.openshift.evidence_normalizer import normalize_evidence
from engine.models import StageOutcome
from engine.rubric_evaluator import evaluate_rubric
from engine.rubric_loader import load_rubric

RUBRICS = Path(__file__).resolve().parents[1] / "rubrics" / "platform"

#: Every changed normalizer and the criterion keys it used to fabricate.
STAGE_KEYS = {
    "namespace-ready": ["namespace_exists"],
    "deployment-ready": [
        "namespace_exists",
        "deployment_exists",
        "desired_replicas_ready",
        "no_crashloop_pods",
    ],
    "route-ready": [
        "service_exists",
        "route_exists",
        "service_has_ready_endpoints",
        "ready_endpoint_count",
    ],
    "smoke-test-ready": ["route_reachable"],
    "storage-clone-ready": [
        "namespace_exists",
        "datavolume_exists",
        "datavolume_succeeded",
        "pvc_bound",
    ],
    "vm-runtime-ready": [
        "datavolume_succeeded",
        "vm_exists",
        "vmi_running",
        "guest_agent_connected",
        "guest_os_ready",
    ],
    "model-endpoint-ready": [
        "namespace_exists",
        "inferenceservice_exists",
        "inferenceservice_ready",
        "test_inference_succeeded",
    ],
    "provision-complete": [
        "anarchysubject_exists",
        "provision_job_succeeded",
        "state_is_started",
        "no_error_conditions",
    ],
    "showroom-healthy": [
        "showroom_pod_running",
        "showroom_route_reachable",
        "readyz_returns_200",
        "content_loaded",
        "response_time_acceptable",
    ],
    "cluster-health": [
        "cluster_reachable",
        "cpu_usage_acceptable",
        "memory_usage_acceptable",
        "no_critical_alerts",
        "nodes_healthy",
    ],
}


@pytest.mark.parametrize("stage_id,keys", STAGE_KEYS.items())
def test_empty_evidence_normalizes_to_none_not_false(stage_id, keys):
    normalized = normalize_evidence(stage_id, [])
    for key in keys:
        assert key in normalized, key
        assert normalized[key] is None, f"{stage_id}.{key} fabricated a value"


@pytest.mark.parametrize("stage_id,keys", STAGE_KEYS.items())
def test_empty_evidence_evaluates_indeterminate(stage_id, keys):
    rubric = load_rubric(RUBRICS / f"{stage_id}.yaml")
    result = evaluate_rubric(rubric, normalize_evidence(stage_id, []))
    assert result.outcome == StageOutcome.INDETERMINATE, stage_id
    assert result.failure_class is None, stage_id


#: One representative key per stage, with the resource row that owns it.
OBSERVED_FALSE = {
    "namespace-ready": ("Namespace", "namespace_exists"),
    "deployment-ready": ("Deployment", "deployment_exists"),
    "route-ready": ("Route", "route_exists"),
    "smoke-test-ready": ("Route", "admitted"),
    "storage-clone-ready": ("DataVolume", "datavolume_succeeded"),
    "vm-runtime-ready": ("VirtualMachineInstance", "vmi_running"),
    "model-endpoint-ready": ("InferenceService", "inferenceservice_ready"),
    "provision-complete": ("AnarchySubject", "provision_job_succeeded"),
    "showroom-healthy": ("ShowroomHealth", "showroom_route_reachable"),
    "cluster-health": ("ClusterHealth", "cluster_reachable"),
}


@pytest.mark.parametrize("stage_id,observed", OBSERVED_FALSE.items())
def test_observed_false_stays_false(stage_id, observed):
    resource_kind, key = observed
    row = CollectedEvidence(resource_kind, "x", "x", {key: False})
    normalized = normalize_evidence(stage_id, [row])
    if stage_id == "smoke-test-ready":
        assert normalized["route_reachable"] is False
    else:
        assert normalized[key] is False


def test_observed_false_still_fails_its_stage():
    rubric = load_rubric(RUBRICS / "namespace-ready.yaml")
    row = CollectedEvidence("Namespace", "sandbox-x", "sandbox-x",
                            {"namespace_exists": False})
    result = evaluate_rubric(rubric, normalize_evidence("namespace-ready", [row]))
    assert result.outcome == StageOutcome.FAIL
    assert result.failure_class == "namespace_missing"


# ---------------------------------------------------------------------------
# The mirror defect: absence scored as a pass
# ---------------------------------------------------------------------------
#
# P0.3 removed the normalizers' absent-key -> False default. The same defect
# exists in the other direction: a `True` constant for a key no collector
# writes certified a check nobody performed. Both criteria were optional, so
# the fabricated `True` never failed anything — it just claimed a measurement.

#: (stage, dropped criterion) — no producer for any of these.
DROPPED_SYNTHESES = [
    ("storage-clone-ready", "clone_duration_acceptable"),
    ("model-endpoint-ready", "inference_latency_acceptable"),
]


@pytest.mark.parametrize("stage_id,criterion", DROPPED_SYNTHESES)
def test_unmeasured_criteria_are_not_synthesized(stage_id, criterion):
    normalized = normalize_evidence(stage_id, [])
    assert criterion not in normalized, f"{stage_id}.{criterion} is still fabricated"


@pytest.mark.parametrize("stage_id,criterion", DROPPED_SYNTHESES)
def test_unmeasured_criteria_are_not_declared(stage_id, criterion):
    rubric = load_rubric(RUBRICS / f"{stage_id}.yaml")
    names = {c.name for c in rubric.entry_criteria + rubric.exit_criteria}
    assert criterion not in names, f"{stage_id} still claims to check {criterion}"


def _fully_observed_rows(stage_id):
    """Every key a real collector does write for a healthy namespace."""
    if stage_id == "storage-clone-ready":
        return [
            CollectedEvidence("Namespace", "sandbox-x", "sandbox-x",
                              {"namespace_exists": True}),
            CollectedEvidence("DataVolume", "dv", "sandbox-x", {
                "datavolume_exists": True,
                "datavolume_succeeded": True,
                "pvc_bound": True,
            }),
        ]
    if stage_id == "model-endpoint-ready":
        return [
            CollectedEvidence("Namespace", "sandbox-x", "sandbox-x",
                              {"namespace_exists": True}),
            CollectedEvidence("InferenceService", "isvc", "sandbox-x", {
                "inferenceservice_exists": True,
                "inferenceservice_ready": True,
                "model_loaded": True,
            }),
        ]
    raise AssertionError(stage_id)


@pytest.mark.parametrize("stage_id", [stage for stage, _ in DROPPED_SYNTHESES])
def test_fully_observed_healthy_evidence_still_passes(stage_id):
    """Deleting the criterion must not change any real passing outcome.

    This is the pair of stages whose pass volume this change could have
    regressed had the criteria been made tri-state instead of removed.
    """
    rubric = load_rubric(RUBRICS / f"{stage_id}.yaml")
    result = evaluate_rubric(rubric, normalize_evidence(
        stage_id, _fully_observed_rows(stage_id)))
    assert result.outcome == StageOutcome.PASS, result.message
    assert result.failure_class is None


# ---------------------------------------------------------------------------
# Deliberate syntheses this change leaves alone
# ---------------------------------------------------------------------------

def test_run_created_syntheses_are_definitional_not_measurements():
    """run-created asserts facts of the run row, not observations.

    ``normalize_for_run_created`` (collectors/openshift/evidence_normalizer.py)
    returns four `True` constants because the evaluation only happens for a run
    row that already has an id, a demo id, a namespace and a rubric version.
    A run without them has nothing to evaluate, so these are definitionally
    true rather than a measurement claimed without evidence.
    """
    run = normalize_evidence("run-created", [])
    assert run == {
        "run_id_present": True,
        "demo_id_present": True,
        "namespace_present": True,
        "rubric_version_present": True,
    }


# ---------------------------------------------------------------------------
# Aggregation across rows: False dominates, True needs every voice
# ---------------------------------------------------------------------------

def _deployment(ready: bool, age=60, exists=True):
    return CollectedEvidence("Deployment", "d", "sandbox-x", {
        "deployment_exists": exists,
        "desired_replicas_ready": ready,
        "age_minutes": age,
    })


def _pods(*, crashloop: bool, all_ready: bool = True, young: bool = False):
    return CollectedEvidence("PodList", "pods", "sandbox-x", {
        "no_crashloop_pods": not crashloop,
        "all_pods_ready": all_ready,
        "unready_pods_are_young": young,
    })


def test_no_crashloop_false_dominates_a_true_row():
    normalized = normalize_evidence(
        "deployment-ready", [_pods(crashloop=False), _pods(crashloop=True)]
    )
    assert normalized["no_crashloop_pods"] is False


def test_no_crashloop_true_requires_every_speaking_row():
    normalized = normalize_evidence(
        "deployment-ready", [_pods(crashloop=False), _pods(crashloop=False)]
    )
    assert normalized["no_crashloop_pods"] is True


def test_no_crashloop_none_when_nothing_spoke():
    normalized = normalize_evidence("deployment-ready", [_deployment(ready=True)])
    assert normalized["no_crashloop_pods"] is None


def test_desired_replicas_false_dominates():
    normalized = normalize_evidence(
        "deployment-ready", [_deployment(ready=True), _deployment(ready=False, age=90)]
    )
    assert normalized["desired_replicas_ready"] is False


def test_desired_replicas_true_only_when_every_row_ready():
    normalized = normalize_evidence(
        "deployment-ready", [_deployment(ready=True), _deployment(ready=True)]
    )
    assert normalized["desired_replicas_ready"] is True


def test_desired_replicas_none_when_rows_are_silent():
    row = CollectedEvidence("Deployment", "d", "sandbox-x", {"age_minutes": 90})
    normalized = normalize_evidence("deployment-ready", [row])
    assert normalized["desired_replicas_ready"] is None
    assert normalized["deployment_exists"] is None


def test_warm_up_still_reads_as_unobserved():
    normalized = normalize_evidence("deployment-ready", [
        _deployment(ready=False, age=3),
        _pods(crashloop=False, all_ready=False, young=True),
    ])
    assert normalized["desired_replicas_ready"] is None
