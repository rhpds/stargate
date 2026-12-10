"""Differential safety: present-only evidence must behave exactly as on main.

P0.3 changes what an *absent* key means. It must change nothing else. This
fuzzes evidence where every criterion key is present (``True`` / ``False``),
runs the old implementations loaded from ``git show main:...`` and the working
tree side by side, and asserts zero differences in outcome, failure class,
message, criteria results and the normalized evidence dict.

One deliberate present-only difference is pinned below rather than fuzzed:
main's normalizer emitted ``clone_duration_acceptable`` and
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

import random
import subprocess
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

# Read the pre-change sources at import time: tests/conftest.py denies
# subprocess calls made *during* a test, deliberately. A shallow clone with no
# `main` ref yields an empty mapping and the tests skip.
_OLD_PATHS = (
    "engine/rubric_evaluator.py",
    "collectors/openshift/evidence_normalizer.py",
)


def _read_old_sources():
    sources = {}
    for path in _OLD_PATHS:
        try:
            result = subprocess.run(
                ["git", "show", f"main:{path}"],
                cwd=REPO, capture_output=True, text=True,
            )
        except Exception:
            return {}
        if result.returncode != 0:
            return {}
        sources[path] = result.stdout
    return sources


_OLD_SOURCES = _read_old_sources()


def _load_legacy(name: str, path: str):
    if path not in _OLD_SOURCES:
        pytest.skip(f"cannot read main:{path} (no git ref at collection time)")
    module = types.ModuleType(name)
    module.__file__ = str(REPO / path)
    sys.modules[name] = module
    exec(compile(_OLD_SOURCES[path], path, "exec"), module.__dict__)
    return module


@pytest.fixture(scope="module")
def legacy_evaluator():
    return _load_legacy("_legacy_rubric_evaluator", "engine/rubric_evaluator.py")


@pytest.fixture(scope="module")
def legacy_normalizer():
    return _load_legacy("_legacy_evidence_normalizer",
                        "collectors/openshift/evidence_normalizer.py")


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


def _without_removed_syntheses(stage_id, evidence):
    key = REMOVED_SYNTHESIZED_KEYS.get(stage_id)
    if key is None:
        return evidence
    return {name: value for name, value in evidence.items() if name != key}


def test_present_only_normalizer_is_byte_identical(legacy_normalizer):
    rng = random.Random(424242)
    compared = 0
    for stage_id in STAGE_ROWS:
        for _ in range(200):
            rows = _present_rows(stage_id, rng)
            old = legacy_normalizer.normalize_evidence(stage_id, rows)
            new = normalize_evidence(stage_id, rows)
            assert _without_removed_syntheses(stage_id, old) == new, (
                stage_id, rows, old, new
            )
            removed = REMOVED_SYNTHESIZED_KEYS.get(stage_id)
            if removed is not None:
                assert old[removed] is True
                assert removed not in new
            compared += 1
    assert compared >= 2000
