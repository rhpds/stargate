"""Normalize collected OpenShift resource state into rubric-evaluable evidence.

Takes CollectedEvidence from multiple resources and merges into a flat
evidence dict that the rubric evaluator can evaluate per stage.
"""

from __future__ import annotations

from typing import Dict, List, Any

from collectors.openshift.collect_resource_state import CollectedEvidence


def _observed(
    evidence_list: List[CollectedEvidence],
    key: str,
    resource_kind: str | None = None,
) -> Any:
    """The last value any evidence row actually observed for ``key``.

    ``None`` means no row mentioned the key at all — "not observed" is not
    "failed" (docs/intelligence/evidence-observation-semantics.md). A row that observed the
    key as ``False`` still returns ``False``, and a row that observed it as
    ``True`` still returns ``True``. This replaces the old
    ``ev.observed.get(key, False)`` default, which manufactured a failure from
    an absence: 96 of a 400-failure sample (24.1%) failed only on keys no raw
    observation contained.
    """
    value = None
    for ev in evidence_list:
        if resource_kind is not None and ev.resource_kind != resource_kind:
            continue
        if key in ev.observed:
            value = ev.observed[key]
    return value


def _all_of(values: List[Any]) -> bool | None:
    """AND over tri-state observations.

    A genuine ``False`` dominates: one observed failure is a failure no matter
    what the other rows said. ``True`` wins only when every speaking row said
    ``True``. ``None`` means nothing conclusive was observed — including the
    case where no row spoke at all.
    """
    if not values:
        return None
    if any(value is False for value in values):
        return False
    if all(value is True for value in values):
        return True
    return None


def _any_of(values: List[Any]) -> bool | None:
    """OR over tri-state observations (existence is existential).

    A genuine ``True`` dominates; ``False`` requires every speaking row to say
    ``False``; ``None`` means no row settled it.
    """
    if not values:
        return None
    if any(value is True for value in values):
        return True
    if all(value is False for value in values):
        return False
    return None


def _observed_values(
    evidence_list: List[CollectedEvidence],
    key: str,
    resource_kind: str,
) -> List[Any]:
    """Every row's value for ``key`` — rows that never mentioned it are silent."""
    return [
        ev.observed[key]
        for ev in evidence_list
        if ev.resource_kind == resource_kind and key in ev.observed
    ]


def normalize_for_namespace_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    return {"namespace_exists": _observed(evidence_list, "namespace_exists", "Namespace")}


def normalize_for_deployment_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    result = {
        "namespace_exists": _observed(evidence_list, "namespace_exists", "Namespace"),
        # Existence is existential: any Deployment row that saw one settles it.
        "deployment_exists": _any_of(
            _observed_values(evidence_list, "deployment_exists", "Deployment")
        ),
        "desired_replicas_ready": None,
        # The idle-stop controller's signature is lab-level: any Deployment
        # deliberately scaled to zero (original-replicas annotation) marks the
        # lab idle. Existential, like existence itself.
        "idle_stopped": _any_of(
            _observed_values(evidence_list, "idle_stopped", "Deployment")
        ),
        # An AND across pod lists: one row observing a crashloop is a failure;
        # no row speaking at all is unobserved, not "no crashes".
        "no_crashloop_pods": _all_of(
            _observed_values(evidence_list, "no_crashloop_pods", "PodList")
        ),
    }
    deployment_flags: List[Any] = []
    deployment_young: List[bool] = []
    pods_ready_flags: List[Any] = []
    pods_unready_young: bool | None = None
    saw_pods = False

    for ev in evidence_list:
        if ev.resource_kind == "Deployment":
            if "desired_replicas_ready" in ev.observed:
                deployment_flags.append(ev.observed["desired_replicas_ready"])
            age = ev.observed.get("age_minutes")
            deployment_young.append(age is not None and age < 15)
        elif ev.resource_kind == "PodList":
            saw_pods = True
            pods_ready_flags.extend(
                _observed_values([ev], "all_pods_ready", "PodList")
            )
            if "unready_pods_are_young" in ev.observed:
                pods_unready_young = ev.observed["unready_pods_are_young"]

    pods_all_ready = _all_of(pods_ready_flags)

    if deployment_flags:
        if all(flag is True for flag in deployment_flags):
            result["desired_replicas_ready"] = True
        elif all(deployment_young) or (
            saw_pods and pods_all_ready is False and pods_unready_young is True
        ):
            # Still starting: the criterion is unobserved, not failed.
            result["desired_replicas_ready"] = None
        elif any(flag is False for flag in deployment_flags):
            result["desired_replicas_ready"] = False
        # else: every speaking row observed None — unobserved, not failed.
    return result


def normalize_for_route_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    result = {
        "service_exists": _observed(evidence_list, "service_exists", "Service"),
        "route_exists": _observed(evidence_list, "route_exists", "Route"),
        "service_has_ready_endpoints": _observed(
            evidence_list, "service_has_ready_endpoints", "Endpoints"
        ),
        "health_endpoint_returns_200": None,
        "ready_endpoint_count": _observed(
            evidence_list, "ready_endpoint_count", "Endpoints"
        ),
        # Deliberately idled (idle-stop annotation on a Deployment): a failure
        # here is the controller's doing, not the lab's.
        "idle_stopped": _any_of(
            _observed_values(evidence_list, "idle_stopped", "Deployment")
        ),
    }
    probes: List[CollectedEvidence] = []
    for ev in evidence_list:
        if ev.resource_kind == "Route":
            host = ev.observed.get("host") or ""
            if host:
                scheme = "http" if ev.observed.get("tls_termination") in (None, "") else "https"
                result["route_url"] = f"{scheme}://{host}"
        elif ev.resource_kind == "HttpProbe":
            # The only source for this key. Absent a probe the value stays
            # None and the stage resolves indeterminate — which is the point.
            probes.append(ev)

    if probes:
        # One lab serves several routes (showroom, control, vscode, node02...).
        # Last-one-wins would make health depend on `oc get` ordering, so
        # aggregate — existentially, matching the rubric this key completes.
        #
        # `service_exists`, `route_exists` and `service_has_ready_endpoints`
        # are all satisfied by ANY service or route in the namespace. So the
        # optional probe must not demand MORE than the required ones: on 48
        # live lab namespaces, "every route must answer 2xx/3xx" failed 25 of
        # 48, mostly because labs ship routes whose backends the student is
        # meant to create (`app-`, `app-secure-`, `clab-report`, `bastion-443`).
        # Those are healthy labs by the rubric's own definition. "At least one
        # route answers" passed 39 of 48 and failed the 9 where nothing
        # answered at all — the observation the criterion exists to make.
        #
        # Nulls do not drag down an answered lab, and are only reported when
        # nothing conclusive came back (a timeout roster stays indeterminate).
        observed = [ev.observed.get("health_endpoint_returns_200") for ev in probes]
        answered = [ev for ev in probes if ev.observed.get("health_endpoint_returns_200") is True]
        result["routes_probed"] = len(probes)
        if answered:
            result["health_endpoint_returns_200"] = True
            result["probed_url"] = answered[0].observed.get("probed_url")
        elif any(value is False for value in observed):
            # Prefer a 5xx to report: a refused connection explains itself,
            # a 503 means the router had no healthy backend at all.
            failed = [
                ev for ev in probes if ev.observed.get("health_endpoint_returns_200") is False
            ]
            failed.sort(key=lambda ev: -int(ev.observed.get("http_status") or 0))
            worst = failed[0]
            result["health_endpoint_returns_200"] = False
            result["probed_url"] = worst.observed.get("probed_url")
            if worst.observed.get("http_status") is not None:
                result["http_status"] = worst.observed["http_status"]
            if worst.observed.get("probe_error"):
                result["probe_error"] = worst.observed["probe_error"]
        else:
            result["health_endpoint_returns_200"] = None

    # Topology is not an HTTP observation: this normalizer still executes no
    # probe. It only consumes one, when the caller ran
    # collectors.openshift.probe_route_health first.
    return result


def normalize_for_smoke_test_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    # Reachability is an AND of two observations. Neither is assumed: no
    # Endpoints row (or no Route row) leaves it unobserved, not unreachable.
    route_reachable = _all_of([
        _observed(evidence_list, "service_has_ready_endpoints", "Endpoints"),
        _observed(evidence_list, "admitted", "Route"),
    ])
    return {
        "route_reachable": route_reachable,
        "smoke_test_passed": None,
        "expected_response_received": None,
        "response_time_acceptable": None,
    }


def normalize_for_run_created(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    return {
        "run_id_present": True,
        "demo_id_present": True,
        "namespace_present": True,
        "rubric_version_present": True,
    }


def normalize_for_storage_clone_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    result = {
        "namespace_exists": _observed(evidence_list, "namespace_exists", "Namespace"),
        "datavolume_exists": _observed(evidence_list, "datavolume_exists", "DataVolume"),
        "datavolume_succeeded": _observed(evidence_list, "datavolume_succeeded", "DataVolume"),
        "pvc_bound": None,
        # No clone-duration key: no collector measures one. The rubric dropped
        # the criterion rather than keep a `True` no row ever observed
        # (docs/intelligence/evidence-observation-semantics.md, "Synthesized criteria").
    }
    for ev in evidence_list:
        if ev.resource_kind == "DataVolume":
            if "pvc_bound" in ev.observed and result["pvc_bound"] is not True:
                result["pvc_bound"] = ev.observed["pvc_bound"]
        elif ev.resource_kind == "PersistentVolumeClaim":
            if "pvc_bound" in ev.observed:
                result["pvc_bound"] = ev.observed["pvc_bound"]
    return result


def normalize_for_vm_runtime_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    return {
        "datavolume_succeeded": _observed(
            evidence_list, "datavolume_succeeded", "DataVolume"
        ),
        "vm_exists": _observed(evidence_list, "vm_exists", "VirtualMachine"),
        "vmi_running": _observed(
            evidence_list, "vmi_running", "VirtualMachineInstance"
        ),
        "guest_agent_connected": _observed(
            evidence_list, "guest_agent_connected", "VirtualMachineInstance"
        ),
        "guest_os_ready": _observed(
            evidence_list, "guest_os_ready", "VirtualMachineInstance"
        ),
    }


def normalize_for_model_endpoint_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    return {
        "namespace_exists": _observed(evidence_list, "namespace_exists", "Namespace"),
        "inferenceservice_exists": _observed(
            evidence_list, "inferenceservice_exists", "InferenceService"
        ),
        "inferenceservice_ready": _observed(
            evidence_list, "inferenceservice_ready", "InferenceService"
        ),
        "test_inference_succeeded": _observed(
            evidence_list, "model_loaded", "InferenceService"
        ),
        # No latency key: the probe records success and status, not a latency
        # budget. The rubric dropped the criterion rather than keep a `True` no
        # row ever observed (docs/intelligence/evidence-observation-semantics.md).
    }


def normalize_for_provision_complete(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    return {
        "anarchysubject_exists": _observed(
            evidence_list, "anarchysubject_exists", "AnarchySubject"
        ),
        "provision_job_succeeded": _observed(
            evidence_list, "provision_job_succeeded", "AnarchySubject"
        ),
        "state_is_started": _observed(
            evidence_list, "state_is_started", "AnarchySubject"
        ),
        "no_error_conditions": _observed(
            evidence_list, "no_error_conditions", "AnarchySubject"
        ),
    }


def normalize_for_showroom_healthy(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    result = {
        "showroom_pod_running": _observed(
            evidence_list, "showroom_pod_running", "ShowroomHealth"
        ),
        "showroom_route_reachable": _observed(
            evidence_list, "showroom_route_reachable", "ShowroomHealth"
        ),
        # Deliberately idled (idle-stop annotation on a Deployment): a
        # showroom that the controller scaled to zero is not a lab defect.
        "idle_stopped": _any_of(
            _observed_values(evidence_list, "idle_stopped", "Deployment")
        ),
        "readyz_returns_200": _observed(
            evidence_list, "readyz_returns_200", "ShowroomHealth"
        ),
        "content_loaded": _observed(
            evidence_list, "content_loaded", "ShowroomHealth"
        ),
        "response_time_acceptable": _observed(
            evidence_list, "response_time_acceptable", "ShowroomHealth"
        ),
        # Diagnostics carried through so the failure message can name the URL.
        "route_url": "",
        "http_status": 0,
        "ready_endpoint_count": None,
        "catalog_item": "",
    }
    for ev in evidence_list:
        if ev.resource_kind == "ShowroomHealth":
            result["route_url"] = ev.observed.get("route_url") or result["route_url"]
            result["http_status"] = ev.observed.get("http_status") or result["http_status"]
            result["catalog_item"] = ev.observed.get("catalog_item") or result["catalog_item"]
        elif ev.resource_kind == "Endpoints":
            count = ev.observed.get("ready_endpoint_count")
            if count is not None:
                result["ready_endpoint_count"] = (result["ready_endpoint_count"] or 0) + count
    return result


def normalize_for_nested_cluster_api_ready(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    """Merge nested-cluster API evidence into rubric-evaluable keys.

    Existence is topology and is readable without a probe: a LoadBalancer
    Service on 6443 either exists or it does not. Readiness is only ever known
    from a probe result. With the probe disabled — or with no Service to probe
    — ``nested_api_ready`` stays ``None`` and the stage resolves indeterminate,
    never a failure (see docs/intelligence/evidence-observation-semantics.md).
    """
    from collectors.openshift.probe_nested_api import select_control_plane_service

    result = {
        "control_plane_service_exists": select_control_plane_service(evidence_list) is not None,
        "nested_api_ready": None,
        "nested_api_url": "",
        "nested_api_status": None,
        "nested_api_error": None,
    }
    for ev in evidence_list:
        if ev.resource_kind != "NestedClusterApi":
            continue
        if ev.observed.get("control_plane_service_exists"):
            result["control_plane_service_exists"] = True
        result["nested_api_ready"] = ev.observed.get("nested_api_ready")
        result["nested_api_url"] = ev.observed.get("nested_api_url") or result["nested_api_url"]
        result["nested_api_status"] = ev.observed.get("nested_api_status")
        result["nested_api_error"] = ev.observed.get("nested_api_error")
    return result


def normalize_for_cluster_health(evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    return {
        "cluster_reachable": _observed(
            evidence_list, "cluster_reachable", "ClusterHealth"
        ),
        "cpu_usage_acceptable": _observed(
            evidence_list, "cpu_usage_acceptable", "ClusterHealth"
        ),
        "memory_usage_acceptable": _observed(
            evidence_list, "memory_usage_acceptable", "ClusterHealth"
        ),
        "no_critical_alerts": _observed(
            evidence_list, "no_critical_alerts", "ClusterHealth"
        ),
        "nodes_healthy": _observed(
            evidence_list, "nodes_healthy", "ClusterHealth"
        ),
    }


STAGE_NORMALIZERS = {
    "run-created": normalize_for_run_created,
    "namespace-ready": normalize_for_namespace_ready,
    "deployment-ready": normalize_for_deployment_ready,
    "route-ready": normalize_for_route_ready,
    "smoke-test-ready": normalize_for_smoke_test_ready,
    "storage-clone-ready": normalize_for_storage_clone_ready,
    "vm-runtime-ready": normalize_for_vm_runtime_ready,
    "nested-cluster-api-ready": normalize_for_nested_cluster_api_ready,
    "model-endpoint-ready": normalize_for_model_endpoint_ready,
    "provision-complete": normalize_for_provision_complete,
    "showroom-healthy": normalize_for_showroom_healthy,
    "cluster-health": normalize_for_cluster_health,
}


def normalize_evidence(stage_id: str, evidence_list: List[CollectedEvidence]) -> Dict[str, Any]:
    normalizer = STAGE_NORMALIZERS.get(stage_id)
    if not normalizer:
        merged = {}
        for ev in evidence_list:
            merged.update(ev.observed)
        return merged
    return normalizer(evidence_list)
