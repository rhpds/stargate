"""Phase 3b: a failed collector must be visible in /health.

`_cycle_complete` answers "did the cycle finish", not "did it measure
anything": the worker stamps it `True` on the final save whatever the collectors
returned, and a collector that failed stores `{"error": ...}` instead of a
result. The four dashboard endpoints publish `_cycle_errors` for exactly this
reason; `/health` did not, so on 2026-12-16 it answered `ok` while a genuine
`degraded` sat underneath it, unrendered.

These tests pin the distinction the whole release turns on: *not measured yet*
is `unknown`, *measured and failed* is `error`, and only *measured and clean* is
`ok`.
"""

import pytest

from datetime import datetime, timezone

from api.routers import health as health_mod


class _FakeDB:
    def execute(self, *_args, **_kwargs):
        return None


#: A complete artifact whose collectors all returned measurements.
CLEAN = {
    "_cycle_complete": True,
    "_collected_at": "2026-12-16T14:28:12+00:00",
    "pools": {"total_pools": 12, "pools": []},
    "provisioning": {"total": 40, "pending": 3},
}

#: The same artifact with one collector that stored only an error.
FAILED = {
    "_cycle_complete": True,
    "_collected_at": "2026-12-16T14:28:12+00:00",
    "pools": {"error": "oc get resourcepools failed"},
    "provisioning": {"total": 40, "pending": 3},
}


def test_failed_collector_is_an_error_not_a_quiet_fleet():
    status, detail = health_mod._collector_health(FAILED)

    assert status == "error"
    assert detail["failed"] == [
        {"block": "pools", "error": "oc get resourcepools failed"}
    ]


def test_clean_artifact_is_ok_and_names_nothing():
    status, detail = health_mod._collector_health(CLEAN)

    assert status == "ok"
    assert detail["failed"] == []


def test_complete_cycle_does_not_imply_every_collector_succeeded():
    """The release's cardinal rule, applied to health.

    `_cycle_complete` is stamped on the final save regardless of what the
    collectors returned, so it cannot be read as "all collectors succeeded".
    `FAILED` is exactly that case: complete cycle, failed block.
    """
    assert FAILED["_cycle_complete"] is True

    status, detail = health_mod._collector_health(FAILED)

    assert detail["cycle_complete"] is True
    assert status == "error"


@pytest.mark.parametrize("absent", [None, {}])
def test_no_artifact_is_unknown_never_ok(absent):
    """No scan means we did not look, which is not the same as looking and
    finding everything healthy."""
    status, detail = health_mod._collector_health(absent)

    assert status == "unknown"
    assert detail == {}


def test_an_error_key_alongside_findings_is_still_a_measurement():
    """`detect_stuck_teardowns` sets `result["error"]` next to real findings.

    `cycle_errors` uses the narrow test — "no keys besides `error`" — so this
    must not be reported as a failed collector.
    """
    artifact = {
        "_cycle_complete": True,
        "stuck_teardowns": {
            "error": "2 of 9 teardowns could not be classified",
            "stuck": [{"namespace": "sandbox-abc"}],
        },
    }

    status, detail = health_mod._collector_health(artifact)

    assert status == "ok"
    assert detail["failed"] == []


def _stub_health(monkeypatch, artifact, tier3=None):
    # A fresh scanner snapshot: the components under test are `collectors` and
    # `status`, and a stale scanner would degrade the body for a reason this
    # module does not test.
    fresh = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(health_mod, "_load_latest_scan", lambda: [{"timestamp": fresh}])
    # Mirror the real loader: an artifact means a deployable age, no artifact
    # means no age at all.
    monkeypatch.setattr(
        health_mod, "_babylon_scan_age", lambda: 300.0 if artifact else None
    )
    monkeypatch.setattr(health_mod, "_load_latest_babylon", lambda: artifact)
    monkeypatch.setattr(health_mod, "_check_llm_status", lambda: "ok")
    monkeypatch.setattr(health_mod, "_check_executor_kubeconfig", lambda: "ok")
    monkeypatch.setattr(health_mod, "_check_sandbox_api", lambda: "ok")

    from db import repository
    monkeypatch.setattr(repository, "latest_aap_metric_age", lambda db: 5.0)

    from api import tier3_freshness
    monkeypatch.setattr(tier3_freshness, "cached", lambda: tier3 or {})


def test_health_reports_a_failed_collector_and_degrades(monkeypatch):
    _stub_health(monkeypatch, FAILED)

    body = health_mod.health(db=_FakeDB())
    components = body["components"]

    assert components["collectors"] == "error"
    assert components["collectors_detail"]["failed"][0]["block"] == "pools"
    assert body["status"] == "degraded"


def test_health_with_clean_collectors_is_not_degraded_by_them(monkeypatch):
    _stub_health(monkeypatch, CLEAN)

    body = health_mod.health(db=_FakeDB())

    assert body["components"]["collectors"] == "ok"
    assert body["status"] == "ok"


def test_collectors_detail_is_a_dict_so_all_ok_does_not_read_it_as_a_status(
    monkeypatch,
):
    """`all_ok` treats every string component as a status; payload must be a
    dict or it silently becomes a verdict."""
    _stub_health(monkeypatch, FAILED)

    components = health_mod.health(db=_FakeDB())["components"]

    assert isinstance(components["collectors_detail"], dict)
    assert isinstance(components["collectors"], str)


def test_unknown_artifact_degrades_rather_than_reports_ok(monkeypatch):
    """The rule already applied to `aap: missing`, now applied here."""
    _stub_health(monkeypatch, {})

    body = health_mod.health(db=_FakeDB())

    assert body["components"]["collectors"] == "unknown"
    assert body["status"] == "degraded"


# ---------------------------------------------------------------------------
# The writer half: a failed query must not be stored as "no instances"
# ---------------------------------------------------------------------------

def _instance_mapping(monkeypatch, oc_result):
    from cli import babylon_worker

    monkeypatch.setattr(babylon_worker, "_oc", lambda *a, **k: oc_result)
    return babylon_worker.collect_all_instance_mapping()


def test_a_failed_oc_query_is_an_error_block_not_an_empty_mapping(monkeypatch):
    """`_oc` returns `None` on failure, `""` on a successful query with no rows.

    `if not raw` collapsed both into `{}`, so an expired token or a refused API
    was stored as "this fleet has no labs mapped" — a calm-looking mapping about
    a query that never ran.
    """
    result = _instance_mapping(monkeypatch, None)

    assert result == {"error": "oc get anarchysubjects failed"}
    assert _shared_collector_failed(result)


def test_an_empty_but_successful_query_is_really_zero(monkeypatch):
    """Genuinely zero subjects is a measurement, and stays one."""
    result = _instance_mapping(monkeypatch, "")

    assert result == {}
    assert not _shared_collector_failed(result)


def _shared_collector_failed(block):
    from api.routers._shared import collector_failed

    return collector_failed(block)


def test_the_worker_error_block_reaches_health(monkeypatch):
    """Writer to reader, in one test.

    The worker stores an error block, `cycle_errors` names it, and `/health`
    reports a failed collector instead of a quiet fleet. Each half is tested
    above; this is the join that the defect actually lived in.
    """
    artifact = dict(CLEAN)
    artifact["instance_mapping"] = _instance_mapping(monkeypatch, None)

    status, detail = health_mod._collector_health(artifact)

    assert status == "error"
    assert detail["failed"] == [
        {"block": "instance_mapping", "error": "oc get anarchysubjects failed"}
    ]

    _stub_health(monkeypatch, artifact)
    body = health_mod.health(db=_FakeDB())

    assert body["components"]["collectors"] == "error"
    assert body["status"] == "degraded"

