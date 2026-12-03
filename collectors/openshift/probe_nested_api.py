"""Nested-cluster API probe for ``nested-cluster-api-ready``.

A nested OpenShift lab (``ocp4-cluster``, ``openshift-cnv``) runs its own
cluster inside KubeVirt. The outer namespace can look perfect — VMs Running,
``AgentConnected=True``, DataVolumes bound — while the nested API server is
down. No topology check can see that: the failure lives one layer below the
namespace, in a cluster StarGate has no kubeconfig for.

The one observation that does not need nested credentials is the nested API's
own ``/readyz`` endpoint. It is unauthenticated, and the control-plane Service
publishes it through a ``LoadBalancer`` on port 6443. This module selects that
Service from already-collected evidence and probes the address once.

Result contract, one CollectedEvidence per probe, ``resource_kind="NestedClusterApi"``:

    control_plane_service_exists  bool        a LoadBalancer Service on 6443 exists
    nested_api_ready              bool | None tri-state readiness
    nested_api_url                str         the URL actually requested, or ""
    nested_api_status             int | None  the status the server returned
    nested_api_error              str | None  short, non-secret reason

Tri-state discipline, same as ``probe_route_health``:

* 2xx is **ready** (True).
* A 4xx/5xx response or a refused connection is **observed not ready**
  (False). Something answered, or nothing was listening.
* A timeout, DNS failure or TLS verification failure is **unobserved** (None).
  The probe learned nothing, and the stage must stay indeterminate rather than
  claim the lab is broken.
* TLS verification is off by default. The nested control plane serves the
  *nested* cluster's own self-signed CA; there is no CA to pin out here, and the
  destination is not attacker-chosen — it comes from the namespace's own
  Service object. Verifying it would only ever produce
  `CERTIFICATE_VERIFY_FAILED`, which reads as "not ready" on a lab that is
  healthy. That is exactly the failure this default removes: on 2026-12-03 the
  first deployment of this probe marked 80 labs failing while `/readyz` returned
  200 to the same probe with verification disabled.
* No control-plane Service, or one with no LoadBalancer ingress yet, is also
  unobserved. The lab may simply not have a nested cluster; that is not a
  readiness failure.

Read-only: one GET per namespace, bounded timeout, no credentials, no mutation.
The URL comes from a Service object; this module does not accept arbitrary
destinations.
"""

from __future__ import annotations

import os
from typing import Iterable, List, Optional

from collectors.openshift.collect_resource_state import CollectedEvidence

NESTED_API_PORT = 6443
_DEFAULT_TIMEOUT_SECONDS = 10
_USER_AGENT = "stargate-nested-api-probe/1.0"


def _has_port(service: CollectedEvidence, port: int) -> bool:
    for entry in service.observed.get("ports") or []:
        try:
            if int(entry.get("port")) == port:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _is_control_plane_candidate(service: CollectedEvidence) -> bool:
    if service.observed.get("type") != "LoadBalancer":
        return False
    if not _has_port(service, NESTED_API_PORT):
        return False
    return True


def select_control_plane_service(
    evidence_list: Iterable[CollectedEvidence],
) -> Optional[CollectedEvidence]:
    """The nested control-plane Service, or None when the namespace has none.

    Selection is by shape, not by name: a ``LoadBalancer`` exposing port 6443
    is the control-plane API. Labs name these Services
    ``control-plane-<cluster>-svc-<cluster>``; where several match, prefer the
    one that says so, then fall back to the first.
    """
    candidates: List[CollectedEvidence] = [
        ev
        for ev in evidence_list
        if ev.resource_kind == "Service" and _is_control_plane_candidate(ev)
    ]
    if not candidates:
        return None
    for service in candidates:
        if "control-plane" in (service.resource_name or "").lower():
            return service
    return candidates[0]


def _ingress_host(service: CollectedEvidence) -> Optional[str]:
    for entry in service.observed.get("load_balancer_ingress") or []:
        if not isinstance(entry, dict):
            continue
        host = entry.get("ip") or entry.get("hostname")
        if host:
            return str(host)
    return None


def nested_api_url(service: CollectedEvidence) -> Optional[str]:
    """``https://<load-balancer-address>:6443``, or None without an address.

    The API is always TLS, so the scheme is fixed. No path is appended here:
    the probe adds ``/readyz``.
    """
    host = _ingress_host(service)
    if not host:
        return None
    return f"https://{host}:{NESTED_API_PORT}"


def _evidence(
    *,
    service: Optional[CollectedEvidence],
    url: str,
    ready: Optional[bool],
    status: Optional[int],
    error: Optional[str],
    namespace: str = "",
) -> CollectedEvidence:
    return CollectedEvidence(
        resource_kind="NestedClusterApi",
        resource_name=(service.resource_name if service else url) or url or "nested-api",
        namespace=namespace or (service.namespace if service else ""),
        observed={
            "control_plane_service_exists": service is not None,
            "nested_api_ready": ready,
            "nested_api_url": url,
            "nested_api_status": status,
            "nested_api_error": error,
        },
        source="http-probe",
    )


def _ready_from_probe(probe: CollectedEvidence) -> tuple[Optional[bool], Optional[int], Optional[str]]:
    """Translate a route-probe result into the nested API's tri-state.

    ``probe_route`` reports ``health_endpoint_returns_200`` as True for
    2xx/3xx. Readiness is stricter than "answered": only a 2xx means the
    control plane is serving. A 3xx with no status body would leave readiness
    unknown, so it is treated as unobserved rather than ready.
    """
    status = probe.observed.get("http_status")
    healthy = probe.observed.get("health_endpoint_returns_200")
    error = probe.observed.get("probe_error")

    if status is not None:
        if 200 <= status < 300:
            return True, status, error
        if 300 <= status < 400:
            return None, status, error or f"redirect (HTTP {status})"
        return False, status, error
    if healthy is False and _is_tls_failure(error):
        # The server answered, and its certificate is the nested cluster's own.
        # That is not evidence about readiness, so it must not become a fail.
        return None, None, error
    if healthy is False:
        # Refused connection: something was supposed to be listening and was not.
        return False, None, error
    return None, None, error


_TLS_FAILURE_MARKERS = (
    "certificate_verify_failed",
    "certificate verify failed",
    "ssl",
)


def _is_tls_failure(error: Optional[str]) -> bool:
    text = (error or "").lower()
    return any(marker in text for marker in _TLS_FAILURE_MARKERS)


def probe_nested_api(
    service: CollectedEvidence,
    *,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    verify: bool = False,
) -> CollectedEvidence:
    """GET ``<load-balancer>/readyz`` once and report what was observed.

    ``verify`` defaults to False for the reason in the module docstring: the
    certificate belongs to the nested cluster, not to anything this probe can
    validate.
    """
    url = nested_api_url(service)
    if url is None:
        return _evidence(
            service=service,
            url="",
            ready=None,
            status=None,
            error="no load balancer ingress",
        )

    # Imported lazily so the probe's own tri-state translator is not shadowed
    # by the route module's slightly looser 2xx/3xx notion of "healthy".
    from collectors.openshift.probe_route_health import probe_route

    probe = probe_route(
        url,
        path="/readyz",
        timeout=timeout,
        verify=verify,
        namespace=service.namespace,
    )
    ready, status, error = _ready_from_probe(probe)
    return _evidence(
        service=service,
        url=probe.observed.get("probed_url") or url,
        ready=ready,
        status=status,
        error=error,
    )


def nested_api_probe_enabled() -> bool:
    return os.environ.get("STARGATE_NESTED_API_PROBE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def nested_api_probe_timeout() -> float:
    raw = os.environ.get(
        "STARGATE_NESTED_API_PROBE_TIMEOUT",
        os.environ.get("STARGATE_ROUTE_PROBE_TIMEOUT", str(_DEFAULT_TIMEOUT_SECONDS)),
    )
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(_DEFAULT_TIMEOUT_SECONDS)
