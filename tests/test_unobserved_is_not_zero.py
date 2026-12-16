"""A query that never ran is not a fleet with nothing wrong with it.

`scan-history/babylon-20260821-134348.json` — a real artifact — carries

    "pools":        {"error": "failed to get resourcepools"}
    "provisioning": {"error": "failed to get anarchysubjects"}

and the dashboards rendered that as `total_pools: 0`, `failed: 0`, an empty pool list,
and on the Ecosystem Health card, the words **"All healthy"**. The numbers were not
wrong so much as invented: `_cycle_complete` was stamped `true` because the cycle
finished, and `.get("failed", 0)` turned "we could not look" into "nothing to see".

This is the fourth instance of one shape — `avg_wasted_minutes = 15`, a
`babylon-*.json` written by a unit test, `_cycle_complete: true` from not crashing, and
`status: "fresh"` from being read. Each is a label asserting a measurement that was
never taken. These tests pin the corrected contract on the read path:

  * a failed collector block surfaces as `None`, and `_cycle_errors` names the block;
  * a real `0` from a collector that looked and found nothing stays `0`;
  * `stuck_teardowns` sets `error` *alongside* findings, so "has an error" cannot be
    the test for "measured nothing" — the test is "no keys besides `error`";
  * an error-shaped or malformed `instance_mapping` degrades instead of raising.
"""

import json
from pathlib import Path

import pytest

from api.routers import _shared

REPO = Path(__file__).resolve().parents[1]
#: Provenance projection of the real 2026-08-21 artifact: both Babylon queries failed,
#: the cycle "completed". The original lives in `scan-history/` (git-ignored, and it
#: carries a cluster-admin JWT in `spec.vars`), so what is committed is the blocks these
#: tests read, with the error strings verbatim.
FAILED_ARTIFACT = REPO / "tests" / "fixtures" / "babylon_failed_collectors_20260821.json"
#: The original, when this runs in the checkout that has it.
RAW_ARTIFACT = REPO / "scan-history" / "babylon-20260821-134348.json"

HEALTHY_PROVISIONING = {
    "total": 100, "started": 95, "failed": 5, "failure_rate": 5.0,
    "by_state": {"started": 95, "provision-failed": 5},
}
HEALTHY_POOLS = {
    "total_pools": 2,
    "exhausted": [],
    "low": [{"name": "pool-b"}],
    "all_pools": [
        {"name": "pool-a", "available": 4, "ready": 4, "min": 1},
        {"name": "pool-b", "available": 0, "ready": 0, "min": 1},
    ],
    "summit_pools": [],
}
EMPTY_PROVISIONING = {
    "total": 0, "started": 0, "failed": 0, "failure_rate": 0.0, "by_state": {},
}
EMPTY_POOLS = {
    "total_pools": 0, "exhausted": [], "low": [], "all_pools": [], "summit_pools": [],
}


def _serve(monkeypatch, scan):
    """Point both dashboard routers at one fabricated scan."""
    from api.routers.dashboard import infra, ops

    for module in (infra, ops):
        monkeypatch.setattr(module, "_load_latest_babylon", lambda: scan)
    return scan


# ---------------------------------------------------------------------------
# The helper's own contract
# ---------------------------------------------------------------------------

def test_collector_failed_is_narrow_enough_for_stuck_teardowns():
    # The real artifact: `error` next to a real `stuck` list. It measured something.
    real = json.loads(FAILED_ARTIFACT.read_text())["stuck_teardowns"]
    assert "error" in real and "stuck" in real
    assert _shared.collector_failed(real) is False


@pytest.mark.parametrize("block", [
    {"error": "failed to get resourcepools"},
    {"error": None},
])
def test_collector_failed_flags_error_only_blocks(block):
    assert _shared.collector_failed(block) is True


@pytest.mark.parametrize("block", [{}, None, [], "error", {"total": 0, "error": "x"}])
def test_collector_failed_leaves_empty_and_real_blocks_alone(block):
    # `{}` is "collected, found nothing" — not "did not collect". Only an error key with
    # nothing beside it is a non-measurement.
    assert _shared.collector_failed(block) is False


def test_cycle_errors_names_failed_blocks_and_ignores_worker_metadata():
    scan = {
        "pools": {"error": "failed to get resourcepools"},
        "provisioning": {"error": "failed to get anarchysubjects"},
        "catalog": {"babylon-catalog-prod": 3},
        "_cycle_complete": True,
        "_cycle_errors": "not a block the worker should be able to fake",
    }
    assert _shared.cycle_errors(scan) == [
        {"block": "pools", "error": "failed to get resourcepools"},
        {"block": "provisioning", "error": "failed to get anarchysubjects"},
    ]


def test_instances_by_lab_degrades_on_error_shaped_mapping():
    assert _shared.instances_by_lab({"instance_mapping": {"error": "oc failed"}}) == {}
    # A list where a lab->instances map belongs, and a string where a list belongs.
    assert _shared.instances_by_lab({"instance_mapping": ["nope"]}) == {}
    mapping = _shared.instances_by_lab({
        "instance_mapping": {"LB1": "not-a-list", "LB2": ["oops", {"state": "started"}]},
    })
    assert mapping == {"LB2": [{"state": "started"}]}


def test_instances_by_lab_falls_back_to_summit_mapping_only_when_absent():
    assert _shared.instances_by_lab({"summit_mapping": {"LB9": [{"state": "started"}]}}) == {
        "LB9": [{"state": "started"}],
    }
    # Present-but-failed is not "absent": falling through to summit here would silently
    # swap datasets.
    assert _shared.instances_by_lab({
        "instance_mapping": {"error": "oc failed"},
        "summit_mapping": {"LB9": [{"state": "started"}]},
    }) == {}


# ---------------------------------------------------------------------------
# The four endpoints
# ---------------------------------------------------------------------------

FAILED_SCAN = {
    "pools": {"error": "failed to get resourcepools"},
    "provisioning": {"error": "failed to get anarchysubjects"},
    "instance_mapping": {},
    "_cycle_complete": True,
}


def test_overview_reports_null_not_zero(client, monkeypatch):
    _serve(monkeypatch, FAILED_SCAN)
    body = client.get("/dashboard/overview").json()

    assert body["pools"]["total"] is None
    assert body["pools"]["exhausted"] is None
    assert body["pools"]["low"] is None
    assert body["provisioning"] == {
        "total": None, "started": None, "failed": None,
        "failure_rate": None, "by_state": None,
    }
    assert {e["block"] for e in body["_cycle_errors"]} == {"pools", "provisioning"}


def test_pools_dashboard_reports_null_not_zero(client, monkeypatch):
    _serve(monkeypatch, FAILED_SCAN)
    body = client.get("/dashboard/pools").json()

    assert body["total_pools"] is None
    assert body["pools"] == []
    assert body["provisioning"]["failed"] is None
    assert body["provisioning"]["by_state"] is None
    assert {e["block"] for e in body["_cycle_errors"]} == {"pools", "provisioning"}


def test_provisioning_overview_reports_null_not_zero(client, monkeypatch):
    _serve(monkeypatch, FAILED_SCAN)
    response = client.get("/dashboard/provisioning")
    assert response.status_code == 200
    body = response.json()

    for field in ("total", "started", "failed", "provision_failed",
                  "teardown_failed", "failure_rate", "by_state"):
        assert body[field] is None, field
    assert body["_cycle_errors"] == [
        {"block": "pools", "error": "failed to get resourcepools"},
        {"block": "provisioning", "error": "failed to get anarchysubjects"},
    ]


def test_stuck_instances_reports_null_state_counts(client, monkeypatch):
    _serve(monkeypatch, FAILED_SCAN)
    body = client.get("/dashboard/stuck-instances").json()

    assert body["total_stuck"] == 0
    assert set(body["platform_stuck"].values()) == {None}
    assert {"block": "provisioning"} in [{k: e[k] for k in ("block",)} for e in body["_cycle_errors"]]


def test_stuck_instances_survives_error_shaped_instance_mapping(client, monkeypatch):
    _serve(monkeypatch, {
        **FAILED_SCAN,
        "instance_mapping": {"error": "error: the server doesn't have a "
                                      "resource type \"anarchysubjects\""},
    })
    response = client.get("/dashboard/stuck-instances")
    assert response.status_code == 200
    body = response.json()
    # No lab named "error", and no 500 from `inst.get` on a character of the message.
    assert body["by_lab"] == {}
    assert body["total_stuck"] == 0


def test_pool_detail_is_unavailable_not_missing(client, monkeypatch):
    _serve(monkeypatch, FAILED_SCAN)
    response = client.get("/dashboard/pool/pool-a")
    assert response.status_code == 503
    assert "failed to get resourcepools" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Zero stays zero
# ---------------------------------------------------------------------------

def test_a_measured_zero_is_still_zero(client, monkeypatch):
    _serve(monkeypatch, {
        "pools": EMPTY_POOLS,
        "provisioning": EMPTY_PROVISIONING,
        "instance_mapping": {},
        "_cycle_complete": True,
    })

    overview = client.get("/dashboard/overview").json()
    assert overview["pools"]["total"] == 0
    assert overview["pools"]["exhausted"] == 0
    assert overview["provisioning"]["total"] == 0
    assert overview["provisioning"]["failed"] == 0
    assert overview["_cycle_errors"] == []

    provisioning = client.get("/dashboard/provisioning").json()
    assert provisioning["total"] == 0
    assert provisioning["failed"] == 0
    assert provisioning["by_state"] == {}
    assert provisioning["_cycle_errors"] == []

    pools = client.get("/dashboard/pools").json()
    assert pools["total_pools"] == 0
    assert pools["provisioning"]["failure_rate"] == 0


def test_a_healthy_scan_is_unchanged(client, monkeypatch):
    _serve(monkeypatch, {
        "pools": HEALTHY_POOLS,
        "provisioning": HEALTHY_PROVISIONING,
        "instance_mapping": {
            "LB1": [{"state": "started", "anarchy_name": "sandboxes-gpte.LB1.abc",
                     "namespace": "lb1-abc", "pool_name": "pool-a"}],
            "LB2": [{"state": "provision-failed", "anarchy_name": "sandboxes-gpte.LB2.def",
                     "namespace": "lb2-def", "pool_name": "pool-b"}],
        },
        "stuck_teardowns": {"error": "resource type missing", "stuck": []},
        "_cycle_complete": True,
    })

    overview = client.get("/dashboard/overview").json()
    assert overview["pools"] == {
        "total": 2, "exhausted": 0, "low": 1,
        "all_pools": HEALTHY_POOLS["all_pools"], "summit_pools": [],
    }
    assert overview["provisioning"]["failed"] == 5
    # `stuck_teardowns` carries an `error` *and* findings: not a failed collection.
    assert overview["_cycle_errors"] == []

    stuck = client.get("/dashboard/stuck-instances").json()
    assert stuck["total_stuck"] == 1
    assert stuck["by_lab"]["LB2"][0]["state"] == "provision-failed"
    assert stuck["platform_stuck"]["provision_failed"] == 5

    pool = client.get("/dashboard/pool/pool-a")
    assert pool.status_code == 200
    assert pool.json()["status"] == "healthy"


# ---------------------------------------------------------------------------
# The scheduler's own view of the last Babylon cycle
# ---------------------------------------------------------------------------

def _fake_scheduler(result):
    from types import SimpleNamespace

    return SimpleNamespace(workers=[], _babylon_result=result)


def test_scheduler_status_babylon_is_null_not_zero(client, monkeypatch):
    monkeypatch.setattr(_shared, "_scheduler", _fake_scheduler({
        "pools": {"error": "failed to get resourcepools"},
        "provisioning": {"error": "failed to get anarchysubjects"},
    }))
    body = client.get("/admin/scheduler/status").json()

    assert body["babylon"] == {
        "total_pools": None, "exhausted": None, "low": None,
        "total_subjects": None, "started": None, "failed": None,
    }


def test_scheduler_status_keeps_measured_counts(client, monkeypatch):
    monkeypatch.setattr(_shared, "_scheduler", _fake_scheduler({
        "pools": EMPTY_POOLS,
        "provisioning": EMPTY_PROVISIONING,
    }))
    body = client.get("/admin/scheduler/status").json()

    assert body["babylon"] == {
        "total_pools": 0, "exhausted": 0, "low": 0,
        "total_subjects": 0, "started": 0, "failed": 0,
    }


# ---------------------------------------------------------------------------
# The real artifact from the investigation
# ---------------------------------------------------------------------------

def test_real_failed_artifact_renders_as_unavailable(client, monkeypatch):
    scan = json.loads(FAILED_ARTIFACT.read_text())
    _serve(monkeypatch, scan)

    provisioning = client.get("/dashboard/provisioning").json()
    assert provisioning["total"] is None
    assert provisioning["failed"] is None
    assert {"block": "provisioning", "error": "failed to get anarchysubjects"} in provisioning["_cycle_errors"]

    pools = client.get("/dashboard/pools").json()
    assert pools["total_pools"] is None
    assert {"block": "pools", "error": "failed to get resourcepools"} in pools["_cycle_errors"]

    # A block that measured something is not reported as a failed collection, even
    # though it has an `error` key.
    assert not any(e["block"] == "stuck_teardowns" for e in pools["_cycle_errors"])


@pytest.mark.skipif(not RAW_ARTIFACT.exists(), reason="scan-history is git-ignored")
def test_committed_projection_still_matches_the_real_artifact():
    """The fixture is a projection, so it can drift. This is the check that it hasn't."""
    real = json.loads(RAW_ARTIFACT.read_text())
    projected = {k: v for k, v in json.loads(FAILED_ARTIFACT.read_text()).items()
                 if not k.startswith("_")}
    for block, value in projected.items():
        assert real[block] == value, block
