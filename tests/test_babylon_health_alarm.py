"""A stale dataset has to be able to fail something.

#328 fixed the *measurement*: the Babylon loader stamps the artifact's collection
time instead of the read's, so `source_freshness` reports 10,076,840 seconds
instead of 0. That fix was deliberately read-only, which left a gap of its own —
nothing consumed the number. `stale` was computed and never alarmed, so a dead
Babylon worker was still invisible at the one surface an operator checks first.

These tests pin the `/health` component that consumes it:

  * the age comes from the artifact, through the same loader every dashboard uses,
    and a re-read does not renew it;
  * `unknown` when there is no artifact — never `ok`, because "nothing to be fresh
    about" is not health;
  * the threshold is the worker cadence (600 s, `STARGATE_BABYLON_SCAN_STALE_SECONDS`),
    not the dashboard's generic 300/900 s bands: this component answers "is the
    collector landing", which is a different question from "how old is this data";
  * payload lives under `babylon_detail` because `all_ok` reads every *string*
    component as a status — an ISO timestamp at the top level would silently
    mark the whole platform degraded;
  * `/health` still returns 200 when it says `stale`: it is diagnostic, not a probe.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api import contracts
from api.routers import _shared

#: The artifact the production API was actually serving on 2026-12-16.
STALE_AT = datetime(2026, 8, 21, 13, 43, 48, tzinfo=timezone.utc)

#: What that file contains, in the shape the loader accepts (`pools` must be
#: present or the snapshot is dismissed as not-scan-shaped). Verbatim from
#: `scan-history/babylon-20260821-134348.json`: both Babylon queries failed and
#: the cycle still stamped itself complete.
STALE_SCAN = {
    "pools": {"error": "failed to get resourcepools"},
    "provisioning": {"error": "failed to get anarchysubjects"},
    "instance_mapping": {},
    "stuck_teardowns": {
        "error": "error: the server doesn't have a resource type \"anarchysubjects\"",
        "stuck": [],
    },
    "_cycle_complete": True,
}


@pytest.fixture(autouse=True)
def _isolated_loader_state(monkeypatch):
    """Fresh process-like state: no inherited stamps, cold Babylon cache, no env."""
    contracts._source_timestamps.clear()
    monkeypatch.setattr(_shared, "_babylon_cache", {"data": {}, "ts": 0.0})
    monkeypatch.delenv("STARGATE_BABYLON_SCAN_STALE_SECONDS", raising=False)
    yield
    contracts._source_timestamps.clear()


def _write_scan(directory: Path, collected_at: datetime) -> Path:
    path = directory / f"babylon-{collected_at.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(STALE_SCAN))
    stamp = collected_at.timestamp()
    os.utime(path, (stamp, stamp))
    return path


class _StubDB:
    """`health()` needs `SELECT 1` to succeed and nothing else."""

    def execute(self, *args, **kwargs):
        return None


def _health(monkeypatch):
    """`/health` with every other check pinned, so only Babylon varies."""
    from api import tier3_freshness
    from api.routers import health as health_mod
    from db import repository

    monkeypatch.setattr(health_mod, "_load_latest_scan", lambda: [
        {"timestamp": datetime.now(timezone.utc).isoformat()},
    ])
    # Phase 3b added a `collectors` component that reads the same artifact. This
    # suite asks only "is the Babylon scan age reported correctly", so the
    # collector verdict is pinned fresh rather than derived from the fixture
    # below — `STALE_SCAN` genuinely has two failed collectors, and asserting
    # `ok` against it would be asserting a falsehood. That case lives in
    # `test_health_failed_collectors.py`.
    monkeypatch.setattr(
        health_mod, "_collector_health", lambda scan: ("ok", {"failed": []})
    )
    monkeypatch.setattr(health_mod, "_check_llm_status", lambda: "ok")
    monkeypatch.setattr(health_mod, "_check_executor_kubeconfig", lambda: "ok")
    monkeypatch.setattr(health_mod, "_check_sandbox_api", lambda: "ok")
    monkeypatch.setattr(repository, "latest_aap_metric_age", lambda db: 60.0)
    monkeypatch.setattr(tier3_freshness, "cached", lambda: {})
    return health_mod.health(_StubDB())


# ---------------------------------------------------------------------------
# The age is the artifact's, not the reader's
# ---------------------------------------------------------------------------

def test_the_age_is_measured_from_the_artifact(tmp_path, monkeypatch):
    monkeypatch.setenv("STARGATE_SCAN_HISTORY_DIR", str(tmp_path))
    _write_scan(tmp_path, STALE_AT)

    from api.routers.health import _babylon_scan_age

    expected = (datetime.now(timezone.utc) - STALE_AT).total_seconds()
    assert _babylon_scan_age() == pytest.approx(expected, abs=120)


def test_reading_twice_does_not_renew_the_age(tmp_path, monkeypatch):
    monkeypatch.setenv("STARGATE_SCAN_HISTORY_DIR", str(tmp_path))
    _write_scan(tmp_path, STALE_AT)

    from api.routers.health import _babylon_scan_age

    first = _babylon_scan_age()
    # Defeat the 30 s cache so the loader really runs again.
    monkeypatch.setattr(_shared, "_babylon_cache", {"data": {}, "ts": 0.0})

    assert _babylon_scan_age() >= first, "the second read made the data look younger"


def test_no_artifact_is_unknown_not_a_reader_timestamp(tmp_path, monkeypatch):
    monkeypatch.setenv("STARGATE_SCAN_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(_shared, "get_db", lambda: iter([None]))
    monkeypatch.setattr(
        _shared.repository, "get_latest_scan_snapshot_with_timestamp",
        lambda db, t, require_complete=True: (None, None),
    )
    contracts.record_source_fetch("babylon")  # a previous good read

    from api.routers.health import _babylon_scan_age

    assert _babylon_scan_age() is None


# ---------------------------------------------------------------------------
# The classification
# ---------------------------------------------------------------------------

def test_a_117_day_old_scan_is_stale(monkeypatch):
    from api.routers import health as health_mod

    age = int((datetime.now(timezone.utc) - STALE_AT).total_seconds())
    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: age)

    components = _health(monkeypatch)["components"]

    assert components["babylon"] == "stale"
    assert components["babylon_age_minutes"] > 100_000
    assert components["babylon_detail"]["stale_after_seconds"] == 600


def test_a_live_worker_is_ok(monkeypatch):
    from api.routers import health as health_mod

    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: 90)

    body = _health(monkeypatch)

    assert body["components"]["babylon"] == "ok"
    assert body["components"]["babylon_age_minutes"] == 1.5
    # The whole point of the component: a healthy Babylon does not degrade the
    # platform, so `babylon_detail` must not be read as a status string.
    assert body["status"] == "ok", body["components"]


@pytest.mark.parametrize("age,expected", [(600, "ok"), (601, "stale")])
def test_the_threshold_is_two_missed_300s_cycles(monkeypatch, age, expected):
    from api.routers import health as health_mod

    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: age)

    assert _health(monkeypatch)["components"]["babylon"] == expected


def test_the_threshold_follows_the_env_knob(monkeypatch):
    from api.routers import health as health_mod

    monkeypatch.setenv("STARGATE_BABYLON_SCAN_STALE_SECONDS", "60")
    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: 120)

    components = _health(monkeypatch)["components"]

    assert components["babylon"] == "stale"
    assert components["babylon_detail"]["stale_after_seconds"] == 60


def test_uncollected_babylon_is_unknown_and_degrades(monkeypatch):
    from api.routers import health as health_mod

    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: None)

    body = _health(monkeypatch)

    assert body["components"]["babylon"] == "unknown"
    # No artifact is not a healthy fleet. Same rule as `aap: missing`.
    assert body["status"] == "degraded"
    assert "babylon_age_minutes" not in body["components"]


def test_a_failing_read_reports_unknown_instead_of_500(monkeypatch):
    from api.routers import health as health_mod

    def _boom():
        raise OSError("scan-history is on a dead volume")

    monkeypatch.setattr(health_mod, "_babylon_scan_age", _boom)

    body = _health(monkeypatch)

    assert body["components"]["babylon"] == "unknown"
    assert body["components"]["api"] == "ok"


# ---------------------------------------------------------------------------
# It is diagnostic, not a probe
# ---------------------------------------------------------------------------

def test_stale_babylon_still_answers_200(client, monkeypatch):
    from api.routers import health as health_mod

    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: 10_000_000)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["components"]["babylon"] == "stale"


# The chart's probes are pinned to /healthz by
# `tests/test_api_probes.py::test_chart_probes_target_healthz`; that is what makes
# a `degraded` /health unable to fail a rollout, and it is not restated here.


# ---------------------------------------------------------------------------
# The shape is stable enough for a dashboard to read
# ---------------------------------------------------------------------------

def test_detail_carries_the_measurement_not_a_status_string(monkeypatch):
    from api.routers import health as health_mod

    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: 900)

    components = _health(monkeypatch)["components"]

    assert isinstance(components["babylon_detail"], dict)
    assert set(components["babylon_detail"]) == {"age_seconds", "stale_after_seconds"}
    assert isinstance(components["babylon_age_minutes"], float)
    # Every other added value would be a string and therefore a status.
    assert all(
        not isinstance(v, str) or k in {
            "api", "database", "scanners", "babylon", "llm",
            "executor_kubeconfig", "sandbox_api", "aap", "tier3", "collectors",
        }
        for k, v in components.items()
    ), components
