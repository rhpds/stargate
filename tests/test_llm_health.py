"""Tests for LLM gateway health monitoring (collectors/llm_health.py).

Network mocked throughout. The native LiteLLM /health shape was captured
live from the racmaas gateway (Oct 30 2026): healthy_endpoints,
unhealthy_endpoints, healthy_count, unhealthy_count — with model ids like
'openai/granite-2b-cpu' and per-endpoint api_base + error.
"""

import json
import time
from unittest.mock import patch

import pytest
from sqlalchemy import text

from collectors.llm_health import (
    _gateway_via_native_health,
    _strip_prefix,
    probe_gateways,
    record_probe_evaluations,
)
from tests.conftest import TestSession, test_engine


NATIVE_HEALTH = {
    "healthy_endpoints": [
        {"model": "openai/granite-2b-cpu", "api_base": "http://granite-predictor.llm-hosting.svc/v1"},
        {"model": "openai/qwen3-14b", "api_base": "http://qwen3-predictor.llm-hosting.svc/v1"},
    ],
    "unhealthy_endpoints": [
        {"model": "openai/gpt-oss-120b", "api_base": "http://gaudi-predictor.llm-hosting.svc/v1",
         "error": "litellm.InternalServerError: Connection error"},
        {"model": "openai/qwen3-14b-ny-08", "api_base": "http://old-node.llm-hosting.svc/v1",
         "error": "litellm.NotFoundError: The model was not found"},
    ],
    "healthy_count": 2,
    "unhealthy_count": 2,
}

ADVERTISED_MODELS = {
    "object": "list",
    "data": [
        {"id": "granite-2b-cpu"},
        {"id": "qwen3-14b"},
        {"id": "gpt-oss-120b"},
        {"id": "ghost-model"},  # advertised but absent from /health
    ],
}


def test_strip_prefix():
    assert _strip_prefix("openai/granite-2b-cpu") == "granite-2b-cpu"
    assert _strip_prefix("qwen3-14b") == "qwen3-14b"


def test_native_health_parsing():
    """healthy/unhealthy endpoints parsed; model prefixes stripped."""
    target = {"name": "racmaas", "url": "https://gw.example.com", "api_key": "k"}

    def fake_api(t, path, payload=None, timeout=45):
        if path == "/health":
            return 200, NATIVE_HEALTH
        if path == "/v1/models":
            return 200, ADVERTISED_MODELS
        return 404, None

    with patch("collectors.llm_health._api", side_effect=fake_api):
        results = _gateway_via_native_health(target)

    models = {r["model"]: r for r in results}
    assert models["granite-2b-cpu"]["outcome"] == "pass"
    assert models["qwen3-14b"]["outcome"] == "pass"
    assert models["gpt-oss-120b"]["outcome"] == "fail"
    assert models["gpt-oss-120b"]["failure_class"] == "model_endpoint_error"
    assert "Connection error" in models["gpt-oss-120b"]["error"]
    # stale deployment with NotFound
    assert models["qwen3-14b-ny-08"]["outcome"] == "fail"
    # advertised but absent from /health → model_removed
    assert models["ghost-model"]["outcome"] == "fail"
    assert models["ghost-model"]["failure_class"] == "model_removed"
    # gateway itself reported healthy
    assert models["(gateway)"]["outcome"] == "pass"


def test_native_unavailable_falls_back_to_synthetic(monkeypatch):
    """Older LiteLLM without /health → synthetic per-model probes."""
    monkeypatch.setenv("STARGATE_LLM_HEALTH_TARGETS", json.dumps([
        {"name": "old-gw", "url": "https://old.example.com", "api_key": "k"},
    ]))
    monkeypatch.setenv("STARGATE_LITELLM_URL", "")
    monkeypatch.setenv("STARGATE_LITELLM_API_KEY", "")

    def fake_api(t, path, payload=None, timeout=45):
        if path == "/health":
            return 404, {"detail": "Not Found"}
        if path == "/v1/models":
            return 200, {"data": [{"id": "m1"}, {"id": "m2"}]}
        if path == "/v1/chat/completions":
            if payload and payload.get("model") == "m1":
                return 200, {"choices": [{"message": {"content": "OK"}}]}
            return 500, {"error": {"message": "boom"}}
        return 404, None

    with patch("collectors.llm_health._api", side_effect=fake_api):
        report = probe_gateways(force=True)

    assert report["gateways"] == {"old-gw": "synthetic"}
    by_model = {r["model"]: r for r in report["results"]}
    assert by_model["m1"]["outcome"] == "pass"
    assert by_model["m2"]["outcome"] == "fail"
    assert report["failing"] == 1
    assert "old-gw/m2" in report["failing_models"]


def test_record_probe_evaluations(client):
    """Probe results persist as model-endpoint-ready evaluations."""
    from db.database import Base
    from db.models import EvaluationRecord

    report = {
        "results": [
            {"gateway": "racmaas", "model": "qwen3-14b", "outcome": "pass",
             "failure_class": None, "message": "healthy", "probed_at": "2026-10-30T15:00:00+00:00"},
            {"gateway": "racmaas", "model": "gpt-oss-120b", "outcome": "fail",
             "failure_class": "model_endpoint_error", "message": "unhealthy: conn",
             "probed_at": "2026-10-30T15:00:00+00:00"},
        ]
    }
    db = TestSession()
    try:
        recorded = record_probe_evaluations(report, db)
        assert recorded == 2
        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "model-endpoint-ready"
        ).all()
        assert len(rows) == 2
        by_lab = {r.lab_code: r for r in rows}
        assert by_lab["qwen3-14b"].outcome == "pass"
        assert by_lab["qwen3-14b"].cluster_name == "racmaas"
        assert by_lab["gpt-oss-120b"].failure_class == "model_endpoint_error"
        # idempotent per run_id+model hour bucket
        assert record_probe_evaluations(report, db) == 0
    finally:
        db.rollback()
        db.close()


def test_dashboard_llm_health_endpoint(client, monkeypatch):
    """GET /dashboard/llm-health returns the report and records evaluations."""
    fake_report = {
        "gateways": {"racmaas": "native"},
        "models_probed": 3, "passing": 2, "warned": 0, "failing": 1,
        "failing_models": ["racmaas/gpt-oss-120b"], "slow_models": [],
        "results": [
            {"gateway": "racmaas", "model": "qwen3-14b", "outcome": "pass",
             "failure_class": None, "message": "healthy", "probed_at": "2026-10-30T15:00:00+00:00"},
            {"gateway": "racmaas", "model": "gpt-oss-120b", "outcome": "fail",
             "failure_class": "model_endpoint_error", "message": "unhealthy",
             "probed_at": "2026-10-30T15:00:00+00:00"},
        ],
        "probed_at": "2026-10-30T15:00:00+00:00",
    }
    monkeypatch.setattr("collectors.llm_health.probe_gateways",
                        lambda force=False: fake_report)
    resp = client.get("/dashboard/llm-health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["failing"] == 1
    assert "racmaas/gpt-oss-120b" in body["failing_models"]
    assert body["evaluations_recorded"] == 2


def test_config_invalid_vs_outage_classification():
    """Malformed gateway model entries (converse/* prefixes the LiteLLM
    router rejects) are config bugs, not availability outages. Verified
    live: claude-sonnet-4-6 works at 1.1s while its converse/* health
    entry fails with 'LLM Provider NOT provided'."""
    target = {"name": "primary", "url": "https://gw.example.com", "api_key": "k"}
    health = {
        "healthy_endpoints": [
            {"model": "openai/granite-2b-cpu", "api_base": "http://x/v1"},
        ],
        "unhealthy_endpoints": [
            {"model": "converse/us.anthropic.claude-sonnet-4-6", "api_base": "",
             "error": "litellm.BadRequestError: LLM Provider NOT provided. Pass in the LLM provider you are trying to call."},
            {"model": "openai/gpt-oss-120b", "api_base": "http://y/v1",
             "error": "litellm.InternalServerError: Connection error."},
        ],
        "healthy_count": 1, "unhealthy_count": 2,
    }

    def fake_api(t, path, payload=None, timeout=45):
        if path == "/health":
            return 200, health
        if path == "/v1/models":
            return 200, {"data": [{"id": "granite-2b-cpu"}]}
        return 404, None

    with patch("collectors.llm_health._api", side_effect=fake_api):
        report = probe_gateways(force=True) if False else None
        # probe_gateways reads env targets; call the gateway fn directly
        results = _gateway_via_native_health(target)

    by_model = {r["model"]: r for r in results}
    assert by_model["us.anthropic.claude-sonnet-4-6"]["failure_class"] == "model_config_invalid"
    assert by_model["gpt-oss-120b"]["failure_class"] == "model_endpoint_error"


def test_run_health_check_emits_events(client, monkeypatch):
    """The shared pipeline (endpoint + scheduled loop) emits
    llm_gateway_degraded events for availability failures, with
    config-invalid models in metadata."""
    from api.routers._shared import _event_bus
    _event_bus.history.clear()
    monkeypatch.setattr("collectors.llm_health._announced", {})

    fake_report = {
        "gateways": {"racmaas": "native"},
        "models_probed": 3, "passing": 1, "warned": 0,
        "failing": 2,
        "failing_models": ["racmaas/gpt-oss-120b", "racmaas/qwen3-235b"],
        "config_invalid": 1,
        "config_invalid_models": ["racmaas/converse-x"],
        "slow_models": [],
        "results": [
            {"gateway": "racmaas", "model": "gpt-oss-120b", "outcome": "fail",
             "failure_class": "model_endpoint_error", "message": "conn",
             "probed_at": "2026-11-01T15:00:00+00:00"},
            {"gateway": "racmaas", "model": "qwen3-235b", "outcome": "fail",
             "failure_class": "model_endpoint_error", "message": "conn",
             "probed_at": "2026-11-01T15:00:00+00:00"},
        ],
        "probed_at": "2026-11-01T15:00:00+00:00",
    }
    monkeypatch.setattr("collectors.llm_health.probe_gateways",
                        lambda force=False: fake_report)

    from collectors.llm_health import run_health_check
    from db.database import Base
    from tests.conftest import TestSession, test_engine

    Base.metadata.create_all(bind=test_engine)
    db = TestSession()
    try:
        report = run_health_check(db, force=True)
    finally:
        db.rollback()
        db.close()

    assert report["evaluations_recorded"] == 2
    events = [e for e in _event_bus.history if e.event_type == "llm_gateway_degraded"]
    assert len(events) == 1
    e = events[0]
    assert e.cluster_name == "racmaas"
    assert e.metadata["failing_models"] == ["gpt-oss-120b", "qwen3-235b"]
    assert e.metadata["config_invalid_models"] == ["converse-x"]
    assert "remediation" in e.metadata
    _event_bus.history.clear()


def _degraded_report(models, config_invalid=()):
    """Minimal probe_gateways-shaped report for the announcement tests."""
    return {
        "gateways": {"racmaas": "native"},
        "models_probed": len(models), "passing": 0, "warned": 0,
        "failing": len(models),
        "failing_models": [f"racmaas/{m}" for m in models],
        "config_invalid": len(config_invalid),
        "config_invalid_models": [f"racmaas/{m}" for m in config_invalid],
        "slow_models": [],
        "results": [
            {"gateway": "racmaas", "model": m, "outcome": "fail",
             "failure_class": "model_endpoint_error", "message": "conn",
             "probed_at": "2026-12-01T21:00:00+00:00"}
            for m in models
        ],
        "probed_at": "2026-12-01T21:00:00+00:00",
    }


def test_degraded_announcement_survives_bus_churn(client, monkeypatch):
    """One announcement per gateway per TTL even when the event-bus ring
    buffer rolls over between probes.

    Regression: dedup used to scan _event_bus.history, a 1000-event ring
    buffer that on a busy bus expires inside the 15m probe interval — the
    same chronic failure re-announced every other probe (4 paired
    primary/racmaas events per 90m in production on 1 Dec 2026).
    """
    from api.routers._shared import _event_bus
    from db.database import Base
    from tests.conftest import TestSession, test_engine

    _event_bus.history.clear()
    monkeypatch.setattr("collectors.llm_health._announced", {})
    monkeypatch.setattr("collectors.llm_health.probe_gateways",
                        lambda force=False: _degraded_report(["gpt-oss-120b"]))
    monkeypatch.setattr("collectors.llm_health.record_probe_evaluations",
                        lambda report, db: 0)

    from collectors.llm_health import run_health_check

    Base.metadata.create_all(bind=test_engine)
    db = TestSession()
    try:
        run_health_check(db, force=True)
        assert len([e for e in _event_bus.history
                    if e.event_type == "llm_gateway_degraded"]) == 1

        # Bus churn: the announcement itself scrolls out of history. The
        # throttle must hold anyway — this is the regression.
        _event_bus.history.clear()
        run_health_check(db, force=True)
    finally:
        db.rollback()
        db.close()

    assert not [e for e in _event_bus.history
                if e.event_type == "llm_gateway_degraded"]
    _event_bus.history.clear()


def test_degraded_announcement_repeats_after_ttl_or_recovery(client, monkeypatch):
    """The throttle releases on TTL expiry and, sooner, on recovery."""
    from api.routers._shared import _event_bus
    from db.database import Base
    from tests.conftest import TestSession, test_engine

    _event_bus.history.clear()
    announced = {"racmaas": time.time() - 10}
    monkeypatch.setattr("collectors.llm_health._announced", announced)
    monkeypatch.setattr("collectors.llm_health.record_probe_evaluations",
                        lambda report, db: 0)
    monkeypatch.setattr("collectors.llm_health.probe_gateways",
                        lambda force=False: _degraded_report(["gpt-oss-120b"]))

    from collectors.llm_health import run_health_check

    Base.metadata.create_all(bind=test_engine)
    db = TestSession()
    try:
        # Inside the TTL: silent, and the timestamp is not refreshed.
        run_health_check(db, force=True)
        assert not [e for e in _event_bus.history
                    if e.event_type == "llm_gateway_degraded"]

        # Past the TTL: announces again.
        announced["racmaas"] = time.time() - (3600 + 1)
        run_health_check(db, force=True)
        assert len([e for e in _event_bus.history
                    if e.event_type == "llm_gateway_degraded"]) == 1
        _event_bus.history.clear()

        # Healthy on one probe, failing on the next: announces immediately.
        monkeypatch.setattr("collectors.llm_health.probe_gateways",
                            lambda force=False: _degraded_report([]))
        run_health_check(db, force=True)
        assert announced == {}
        monkeypatch.setattr("collectors.llm_health.probe_gateways",
                            lambda force=False: _degraded_report(["gpt-oss-120b"]))
        run_health_check(db, force=True)
        assert len([e for e in _event_bus.history
                    if e.event_type == "llm_gateway_degraded"]) == 1
    finally:
        db.rollback()
        db.close()
    _event_bus.history.clear()


def test_loop_skips_when_no_targets(monkeypatch):
    """The scheduled loop's guard: no targets configured → no probe."""
    monkeypatch.setenv("STARGATE_LLM_HEALTH_TARGETS", "")
    monkeypatch.setenv("STARGATE_LITELLM_URL", "")
    monkeypatch.setenv("STARGATE_LITELLM_API_KEY", "")
    from collectors.llm_health import _targets
    assert _targets() == []
