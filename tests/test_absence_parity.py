"""Differential safety: present-only evidence must behave exactly as it did
before P0.3.

P0.3 changes what an *absent* key means. It must change nothing else. This
fuzzes evidence where every criterion key is present (``True`` / ``False``),
runs the pre-change implementations and the working tree side by side, and
asserts zero differences in outcome, failure class, message, criteria results
and the normalized evidence dict.

The pre-change implementations are pinned copies in ``tests/fixtures/legacy/``,
taken from ``1cfa733^`` — the commit before P0.3 stopped synthesizing criteria
no collector measures. They are pinned rather than read from ``git show
main:...`` for two reasons. A moving ``main`` turned the comparison into a
tautology the moment the change merged, and the pinned assertion below then
contradicted it. Worse, a checkout without a local ``main`` ref skipped every
test in this file, which is how it went green on pull requests while ``main``
was red.

One deliberate present-only difference is pinned below rather than fuzzed:
the old normalizer emitted ``clone_duration_acceptable`` and
``inference_latency_acceptable`` as ``True`` constants for criteria no
collector observes. Those keys are deleted (docs/intelligence/evidence-observation-semantics.md,
"Synthesized criteria"). The exclusion is asserted explicitly, so it cannot
mask any other divergence.

Present-but-``None`` is intentionally excluded from the normalizer half of the
fuzz: the old normalizer collapsed it with ``bool(...)`` for the deployment
warm-up decision, which is the very ambiguity this change removes. The
evaluator half includes ``None`` because main already mapped a present ``None``
to ``passed = None``.
"""

import hashlib
import random
import sys
import types
from pathlib import Path

import pytest

from collectors.openshift.collect_resource_state import CollectedEvidence
from collectors.openshift.evidence_normalizer import normalize_evidence
from engine.rubric_evaluator import evaluate_rubric
from engine.rubric_loader import load_rubric

REPO = Path(__file__).resolve().parents[1]
RUBRICS = REPO / "rubrics" / "platform"
LEGACY = Path(__file__).resolve().parent / "fixtures" / "legacy"


def _load_legacy(name: str, filename: str):
    """Execute a pinned pre-P0.3 module. Executed rather than imported because
    it shadows a live module of the same name."""
    path = LEGACY / filename
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)
    return module


@pytest.fixture(scope="module")
def legacy_evaluator():
    return _load_legacy("_legacy_rubric_evaluator", "rubric_evaluator.py")


@pytest.fixture(scope="module")
def legacy_normalizer():
    return _load_legacy("_legacy_evidence_normalizer", "evidence_normalizer.py")


#: sha256 of each pinned fixture, as committed. The baseline is only a
#: baseline if it stays put: a stray reformat or an "align with main" edit
#: silently narrows the comparison, and the suite would still pass. The
#: digest turns that into a failure with an explanation.
PINNED_DIGESTS = {
    "evidence_normalizer.py":
        "6763fd4ae23bca87b6bd227a0befa1ffcbfc366a01ba0c4e537b762b922bec96",
    "rubric_evaluator.py":
        "088e7396212e2dbc994860bda66b1b4445f56e819a6ef1669b5c459d1c1274bc",
}


def test_pinned_fixtures_are_unmodified():
    for filename, expected in PINNED_DIGESTS.items():
        actual = hashlib.sha256((LEGACY / filename).read_bytes()).hexdigest()
        assert actual == expected, (
            f"tests/fixtures/legacy/{filename} differs from the pinned "
            "`1cfa733^` source. Restore it (see the README in that directory) "
            "or re-pin deliberately in the same commit that changes the "
            "comparison."
        )


def _rubrics():
    return [load_rubric(path) for path in sorted(RUBRICS.glob("*.yaml"))]


def _values(rng):
    return rng.choice([True, False, None, 1, 0, "true", "no"])


def _legacy_result(result):
    return (
        result.outcome,
        result.failure_class,
        result.sub_class,
        result.message,
        [(c.name, c.required, c.passed) for c in result.criteria_results],
    )


def test_present_only_evaluator_is_byte_identical(legacy_evaluator):
    rng = random.Random(20261209)
    compared = 0
    for rubric in _rubrics():
        names = [c.name for c in rubric.entry_criteria + rubric.exit_criteria]
        for _ in range(200):
            evidence = {name: _values(rng) for name in names}
            old = legacy_evaluator.evaluate_rubric(rubric, dict(evidence))
            new = evaluate_rubric(rubric, dict(evidence))
            assert _legacy_result(old) == _legacy_result(new), (
                rubric.stage, evidence, _legacy_result(old), _legacy_result(new)
            )
            compared += 1
    assert compared >= 2000


#: key -> resource kind, matching each normalizer's owning row.
STAGE_ROWS = {
    "namespace-ready": {"namespace_exists": "Namespace"},
    "deployment-ready": {
        "namespace_exists": "Namespace",
        "deployment_exists": "Deployment",
        "desired_replicas_ready": "Deployment",
        "age_minutes": "Deployment",
        "no_crashloop_pods": "PodList",
        "all_pods_ready": "PodList",
        "unready_pods_are_young": "PodList",
    },
    "route-ready": {
        "service_exists": "Service",
        "route_exists": "Route",
        "service_has_ready_endpoints": "Endpoints",
        "ready_endpoint_count": "Endpoints",
    },
    "smoke-test-ready": {
        "service_has_ready_endpoints": "Endpoints",
        "admitted": "Route",
    },
    "storage-clone-ready": {
        "namespace_exists": "Namespace",
        "datavolume_exists": "DataVolume",
        "datavolume_succeeded": "DataVolume",
        "pvc_bound": "DataVolume",
    },
    "vm-runtime-ready": {
        "datavolume_succeeded": "DataVolume",
        "vm_exists": "VirtualMachine",
        "vmi_running": "VirtualMachineInstance",
        "guest_agent_connected": "VirtualMachineInstance",
        "guest_os_ready": "VirtualMachineInstance",
    },
    "model-endpoint-ready": {
        "namespace_exists": "Namespace",
        "inferenceservice_exists": "InferenceService",
        "inferenceservice_ready": "InferenceService",
        "model_loaded": "InferenceService",
    },
    "provision-complete": {
        "anarchysubject_exists": "AnarchySubject",
        "provision_job_succeeded": "AnarchySubject",
        "state_is_started": "AnarchySubject",
        "no_error_conditions": "AnarchySubject",
    },
    "showroom-healthy": {
        "showroom_pod_running": "ShowroomHealth",
        "showroom_route_reachable": "ShowroomHealth",
        "readyz_returns_200": "ShowroomHealth",
        "content_loaded": "ShowroomHealth",
        "response_time_acceptable": "ShowroomHealth",
    },
    "cluster-health": {
        "cluster_reachable": "ClusterHealth",
        "cpu_usage_acceptable": "ClusterHealth",
        "memory_usage_acceptable": "ClusterHealth",
        "no_critical_alerts": "ClusterHealth",
        "nodes_healthy": "ClusterHealth",
    },
}


def _present_rows(stage_id, rng):
    """Rows where every key above is mentioned — never an absence."""
    by_kind = {}
    for key, kind in STAGE_ROWS[stage_id].items():
        if key == "age_minutes":
            by_kind.setdefault(kind, {})[key] = rng.choice([3, 20, 90])
        elif key == "ready_endpoint_count":
            by_kind.setdefault(kind, {})[key] = rng.choice([0, 1, 3])
        else:
            by_kind.setdefault(kind, {})[key] = rng.choice([True, False])
    rows = [CollectedEvidence(kind, "x", "sandbox-x", observed)
            for kind, observed in by_kind.items()]
    # Extra rows exercise cross-row aggregation without introducing absence.
    for kind in ("Deployment", "PodList"):
        if kind in by_kind and rng.random() < 0.5:
            extra = {
                key: (rng.choice([3, 20, 90]) if key == "age_minutes"
                      else rng.choice([True, False]))
                for key in STAGE_ROWS[stage_id] if STAGE_ROWS[stage_id][key] == kind
            }
            rows.append(CollectedEvidence(kind, "x2", "sandbox-x", extra))
    return rows


#: Criteria deleted from the rubric and the normalizer because no collector
#: anywhere observes them. Main synthesized them as `True`; the working tree
#: omits them, so they are excluded from the byte-identity comparison — and
#: the delta itself is asserted, so the exclusion stays narrow.
REMOVED_SYNTHESIZED_KEYS = {
    "storage-clone-ready": "clone_duration_acceptable",
    "model-endpoint-ready": "inference_latency_acceptable",
}

# Deliberate present-only additions (the mirror of the removals above): the
# idle-stop gate (investigation 3461, 2026-12-21) carries the controller's
# annotation signature into these stages. The fuzz does not synthesize the
# key, so the working tree emits `idle_stopped: None` where the pinned legacy
# copy emits nothing — asserted explicitly here rather than fuzzed.
ADDED_IDLE_STOP_KEYS = {
    "deployment-ready": "idle_stopped",
    "route-ready": "idle_stopped",
    "showroom-healthy": "idle_stopped",
}


def _without_removed_syntheses(stage_id, evidence):
    key = REMOVED_SYNTHESIZED_KEYS.get(stage_id)
    if key is not None:
        evidence = {n: v for n, v in evidence.items() if n != key}
    added = ADDED_IDLE_STOP_KEYS.get(stage_id)
    if added is not None:
        evidence = {n: v for n, v in evidence.items() if n != added}
    return evidence


def test_present_only_normalizer_is_byte_identical(legacy_normalizer):
    rng = random.Random(424242)
    compared = 0
    for stage_id in STAGE_ROWS:
        for _ in range(200):
            rows = _present_rows(stage_id, rng)
            old = legacy_normalizer.normalize_evidence(stage_id, rows)
            new = normalize_evidence(stage_id, rows)
            assert _without_removed_syntheses(stage_id, old) == _without_removed_syntheses(stage_id, new), (
                stage_id, rows, old, new
            )
            removed = REMOVED_SYNTHESIZED_KEYS.get(stage_id)
            if removed is not None:
                assert old[removed] is True
                assert removed not in new
            added = ADDED_IDLE_STOP_KEYS.get(stage_id)
            if added is not None:
                assert new[added] is None, (stage_id, added)
                assert added not in old
            compared += 1
    assert compared >= 2000
