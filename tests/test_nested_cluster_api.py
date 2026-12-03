"""Nested-cluster API probe, normalizer, and rubric.

The gap these tests pin down: a nested OpenShift lab can be green on every
outer-namespace criterion while its own API server is refused. The only
credential-free observation is `/readyz` on the control-plane LoadBalancer.
"""

from pathlib import Path

import pytest

from cli.worker import VM_CLUSTER_STAGES, VM_STAGES, _detect_demo_type
from collectors.openshift.collect_resource_state import (
    CollectedEvidence,
    collect_service,
)
from collectors.openshift.evidence_normalizer import normalize_evidence
from collectors.openshift import probe_nested_api as probe_mod
from engine.models import StageOutcome
from engine.rubric_evaluator import evaluate_rubric
from engine.rubric_loader import load_rubric

RUBRIC_DIR = Path(__file__).parent.parent / "rubrics" / "platform"
STAGE = "nested-cluster-api-ready"


def _service(
    name: str = "control-plane-cluster-svdtn-svc-cluster-svdtn",
    type_: str = "LoadBalancer",
    ports=None,
    ingress=None,
) -> dict:
    payload = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": "sandbox-svdtn-ocp4-cluster"},
        "spec": {
            "type": type_,
            "ports": ports if ports is not None else [{"port": 6443, "protocol": "TCP"}],
        },
        "status": {"loadBalancer": {"ingress": ingress if ingress is not None else [{"ip": "146.177.86.34"}]}},
    }
    return payload


def _nested_ev(**observed) -> CollectedEvidence:
    base = {
        "control_plane_service_exists": True,
        "nested_api_ready": True,
        "nested_api_url": "https://146.177.86.34:6443/readyz",
        "nested_api_status": 200,
        "nested_api_error": None,
    }
    base.update(observed)
    return CollectedEvidence(
        resource_kind="NestedClusterApi",
        resource_name="control-plane",
        namespace="sandbox-svdtn-ocp4-cluster",
        observed=base,
        source="http-probe",
    )


class TestCollectServiceLoadBalancerIngress:
    def test_load_balancer_address_is_collected(self):
        ev = collect_service(_service())
        assert ev.observed["type"] == "LoadBalancer"
        assert ev.observed["load_balancer_ingress"] == [{"ip": "146.177.86.34"}]

    def test_cluster_ip_has_empty_ingress(self):
        ev = collect_service(_service(type_="ClusterIP", ingress=[]))
        assert ev.observed["load_balancer_ingress"] == []


class TestSelectControlPlaneService:
    def test_picks_the_6443_load_balancer(self):
        worker = collect_service(_service(name="worker-svc", ports=[{"port": 443}]))
        control = collect_service(_service(ports=[{"port": 6443}]))
        chosen = probe_mod.select_control_plane_service([worker, control])
        assert chosen is not None
        assert chosen.resource_name == "control-plane-cluster-svdtn-svc-cluster-svdtn"

    def test_ignores_cluster_ip_and_wrong_port(self):
        cluster_ip = collect_service(_service(type_="ClusterIP"))
        https_only = collect_service(_service(name="worker-svc", ports=[{"port": 443}]))
        assert probe_mod.select_control_plane_service([cluster_ip, https_only]) is None

    def test_prefers_control_plane_name(self):
        other = collect_service(_service(name="api-svc", ports=[{"port": 6443}]))
        control = collect_service(_service(name="control-plane-x-svc-x", ports=[{"port": 6443}]))
        chosen = probe_mod.select_control_plane_service([other, control])
        assert chosen.resource_name == "control-plane-x-svc-x"


class TestNestedApiUrl:
    def test_builds_https_on_6443(self):
        assert probe_mod.nested_api_url(collect_service(_service())) == "https://146.177.86.34:6443"

    def test_hostname_fallback(self):
        svc = collect_service(_service(ingress=[{"hostname": "lb.example.test"}]))
        assert probe_mod.nested_api_url(svc) == "https://lb.example.test:6443"

    def test_no_ingress(self):
        svc = collect_service(_service(ingress=[]))
        assert probe_mod.nested_api_url(svc) is None


class TestProbeNestedApi:
    def _fake_probe(self, monkeypatch, *, status, healthy, error=None):
        def fake(url, *, path="/", timeout=10, verify=None, namespace=""):
            return CollectedEvidence(
                resource_kind="HttpProbe",
                resource_name=url + path,
                namespace=namespace,
                observed={
                    "http_status": status,
                    "health_endpoint_returns_200": healthy,
                    "probe_error": error,
                    "probe_duration_ms": 1,
                    "probed_url": url + path,
                },
                source="http-probe",
            )

        monkeypatch.setattr(probe_mod, "probe_route", fake, raising=False)
        # probe_nested_api imports probe_route from the route module at call
        # time, so patch it there too.
        from collectors.openshift import probe_route_health

        monkeypatch.setattr(probe_route_health, "probe_route", fake, raising=False)

    def test_ready_200(self, monkeypatch):
        self._fake_probe(monkeypatch, status=200, healthy=True)
        ev = probe_mod.probe_nested_api(collect_service(_service()))
        assert ev.resource_kind == "NestedClusterApi"
        assert ev.observed["control_plane_service_exists"] is True
        assert ev.observed["nested_api_ready"] is True
        assert ev.observed["nested_api_status"] == 200
        assert ev.observed["nested_api_url"].endswith("/readyz")

    def test_server_error_is_observed_not_ready(self, monkeypatch):
        self._fake_probe(monkeypatch, status=500, healthy=False)
        ev = probe_mod.probe_nested_api(collect_service(_service()))
        assert ev.observed["nested_api_ready"] is False
        assert ev.observed["nested_api_status"] == 500

    def test_refused_is_observed_not_ready(self, monkeypatch):
        self._fake_probe(monkeypatch, status=None, healthy=False, error="connection refused")
        ev = probe_mod.probe_nested_api(collect_service(_service()))
        assert ev.observed["nested_api_ready"] is False

    def test_timeout_is_unobserved(self, monkeypatch):
        self._fake_probe(monkeypatch, status=None, healthy=None, error="timeout after 10s")
        ev = probe_mod.probe_nested_api(collect_service(_service()))
        assert ev.observed["nested_api_ready"] is None

    def test_certificate_failure_is_unobserved(self, monkeypatch):
        """A self-signed nested API must not read as a broken lab.

        Deployed on 2026-12-03 without this, the probe marked 80 labs failing
        while `/readyz` answered 200 to the same request with verification off.
        """
        self._fake_probe(
            monkeypatch,
            status=None,
            healthy=False,
            error="[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "self-signed certificate in certificate chain",
        )
        ev = probe_mod.probe_nested_api(collect_service(_service()))
        assert ev.observed["nested_api_ready"] is None

    def test_verification_is_off_by_default(self, monkeypatch):
        seen = {}

        def fake(url, *, path="/", timeout=10, verify=None, namespace=""):
            seen["verify"] = verify
            return CollectedEvidence(
                resource_kind="HttpProbe",
                resource_name=url + path,
                namespace=namespace,
                observed={
                    "http_status": 200,
                    "health_endpoint_returns_200": True,
                    "probe_error": None,
                    "probed_url": url + path,
                },
                source="http-probe",
            )

        from collectors.openshift import probe_route_health

        monkeypatch.setattr(probe_route_health, "probe_route", fake, raising=False)
        probe_mod.probe_nested_api(collect_service(_service()))
        assert seen["verify"] is False

    def test_redirect_is_unobserved(self, monkeypatch):
        self._fake_probe(monkeypatch, status=302, healthy=True)
        ev = probe_mod.probe_nested_api(collect_service(_service()))
        assert ev.observed["nested_api_ready"] is None

    def test_no_ingress_makes_no_request(self, monkeypatch):
        def explode(*args, **kwargs):  # pragma: no cover - must not be called
            raise AssertionError("probe_route must not run without an address")

        monkeypatch.setattr(probe_mod, "probe_route", explode, raising=False)
        ev = probe_mod.probe_nested_api(collect_service(_service(ingress=[])))
        assert ev.observed["nested_api_ready"] is None
        assert ev.observed["nested_api_error"] == "no load balancer ingress"


class TestNormalizer:
    def test_no_service_is_unobserved(self):
        evidence = normalize_evidence(STAGE, [])
        assert evidence["control_plane_service_exists"] is False
        assert evidence["nested_api_ready"] is None

    def test_service_without_probe_is_unobserved_but_present(self):
        evidence = normalize_evidence(STAGE, [collect_service(_service())])
        assert evidence["control_plane_service_exists"] is True
        assert evidence["nested_api_ready"] is None

    def test_probe_result_wins(self):
        evidence = normalize_evidence(STAGE, [collect_service(_service()), _nested_ev()])
        assert evidence["nested_api_ready"] is True
        assert evidence["nested_api_status"] == 200


class TestRubric:
    def _evaluate(self, evidence):
        rubric = load_rubric(RUBRIC_DIR / "nested-cluster-api-ready.yaml")
        return evaluate_rubric(rubric, evidence)

    def test_no_control_plane_service_is_indeterminate(self):
        result = self._evaluate(normalize_evidence(STAGE, []))
        assert result.outcome == StageOutcome.INDETERMINATE

    def test_service_without_probe_is_indeterminate(self):
        result = self._evaluate(normalize_evidence(STAGE, [collect_service(_service())]))
        assert result.outcome == StageOutcome.INDETERMINATE

    def test_ready_api_passes(self):
        result = self._evaluate(normalize_evidence(STAGE, [_nested_ev()]))
        assert result.outcome == StageOutcome.PASS

    def test_not_ready_api_fails_with_class(self):
        result = self._evaluate(
            normalize_evidence(STAGE, [_nested_ev(nested_api_ready=False, nested_api_status=500)])
        )
        assert result.outcome == StageOutcome.FAIL
        assert result.failure_class == "nested_api_not_ready"

    def test_timeout_stays_indeterminate(self):
        result = self._evaluate(
            normalize_evidence(
                STAGE,
                [_nested_ev(nested_api_ready=None, nested_api_status=None, nested_api_error="timeout")],
            )
        )
        assert result.outcome == StageOutcome.INDETERMINATE


class TestDemoTypeStages:
    def test_ocp4_cluster_gets_nested_stage(self):
        demo_id, stages = _detect_demo_type("sandbox-svdtn-ocp4-cluster")
        assert demo_id == "ocp4-cluster"
        assert stages == VM_CLUSTER_STAGES
        assert "nested-cluster-api-ready" in stages
        assert stages.startswith(VM_STAGES)

    def test_openshift_cnv_gets_nested_stage(self):
        _, stages = _detect_demo_type("sandbox-abcd-openshift-cnv")
        assert "nested-cluster-api-ready" in stages

    def test_container_lab_does_not_get_nested_stage(self):
        _, stages = _detect_demo_type("sandbox-abcd-agd-v2")
        assert "nested-cluster-api-ready" not in stages


class TestProbeGating:
    def test_skipped_when_stage_not_requested(self, monkeypatch):
        from cli.stargate import _with_nested_api_probe

        monkeypatch.setenv("STARGATE_NESTED_API_PROBE", "true")
        svc = collect_service(_service())
        assert _with_nested_api_probe([svc], ["namespace-ready"], quiet=True) == [svc]

    def test_skipped_when_flag_off(self, monkeypatch):
        from cli.stargate import _with_nested_api_probe

        monkeypatch.delenv("STARGATE_NESTED_API_PROBE", raising=False)
        svc = collect_service(_service())
        assert _with_nested_api_probe([svc], [STAGE], quiet=True) == [svc]

    def test_runs_when_enabled_and_requested(self, monkeypatch):
        from cli.stargate import _with_nested_api_probe

        monkeypatch.setenv("STARGATE_NESTED_API_PROBE", "true")
        sentinel = _nested_ev()

        def fake(service, *, timeout=10, verify=None):
            return sentinel

        monkeypatch.setattr(probe_mod, "probe_nested_api", fake)
        svc = collect_service(_service())
        out = _with_nested_api_probe([svc], [STAGE], quiet=True)
        assert out[-1] is sentinel
        assert len(out) == 2
