"""aap_job_metrics has one writer, and it could not authenticate.

The chart gave the controller inventory to `stargate-api` and to nothing else.
`save_aap_metrics()` is called only by the Babylon worker, which had no
inventory and no `STARGATE_AAP_EVENT*_*` fallback variables, so
`load_aap_controllers()` returned `[]`, the collection reported zero jobs, and
the `total_jobs > 0` guard skipped the write — silently, on every cycle, from
2026-08-11 to 2026-12-15. The dashboard timeline rendered an empty window, which
reads exactly like a fleet with no failures.

These tests pin the two halves of the fix that can be verified without a
cluster: the chart ships the inventory to the writer, and /health calls a table
that has stopped growing what it is — stale or missing — instead of saying
nothing.
"""

from datetime import datetime, timedelta, timezone

import pytest

from db import models  # noqa: F401
from db.models import AAPJobMetric
from db import repository


def _row(db, age_seconds: float, **overrides):
    metric = AAPJobMetric(
        captured_at=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
        total_jobs=overrides.get("total_jobs", 10),
        successful=overrides.get("successful", 9),
        failed=overrides.get("failed", 1),
        running=overrides.get("running", 0),
    )
    db.add(metric)
    db.commit()
    return metric


class TestMetricAge:
    def test_no_rows_is_none_not_zero(self, db):
        """An empty table must not read as a fresh, healthy measurement."""
        assert repository.latest_aap_metric_age(db) is None

    def test_age_comes_from_the_newest_row(self, db):
        _row(db, age_seconds=30 * 24 * 3600)
        _row(db, age_seconds=120)
        assert 100 <= repository.latest_aap_metric_age(db) <= 240

    def test_naive_timestamps_do_not_raise(self, db):
        """SQLite hands back naive datetimes; the age must still be usable."""
        db.add(AAPJobMetric(
            captured_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5),
            total_jobs=1, successful=1, failed=0, running=0,
        ))
        db.commit()
        age = repository.latest_aap_metric_age(db)
        assert age is not None and 240 <= age <= 360


class TestHealthSurfacesTheGap:
    def test_empty_table_is_missing(self, client):
        body = client.get("/health").json()

        assert body["components"]["aap"] == "missing"
        assert body["status"] == "degraded"

    def test_four_month_old_row_is_stale(self, client, db):
        _row(db, age_seconds=126 * 24 * 3600)

        body = client.get("/health").json()

        assert body["components"]["aap"] == "stale"
        assert body["components"]["aap_age_minutes"] > 3000
        assert body["status"] == "degraded"

    def test_recent_row_is_ok(self, client, db):
        _row(db, age_seconds=90)

        body = client.get("/health").json()

        assert body["components"]["aap"] == "ok"
        assert body["components"]["aap_age_minutes"] < 5

    def test_threshold_is_an_hour(self):
        """>= 1h is several missed 180s intervals, not one slow cycle."""
        from api.routers.health import AAP_METRIC_STALE_SECONDS

        assert AAP_METRIC_STALE_SECONDS == 3600


class TestChartShipsTheInventory:
    def test_worker_mounts_the_aap_controller_inventory(self):
        """The chart, not the cluster, decides whether the writer can log in."""
        from pathlib import Path

        chart = Path(__file__).resolve().parents[1] / "deploy/helm/stargate/templates/scanner.yaml"
        text = chart.read_text()

        # The whole babylon-worker container, so an api-only match cannot pass.
        worker = text.split("name: stargate-babylon-worker", 1)[1]
        worker = worker.split("---", 1)[0]

        assert "STARGATE_AAP_CONTROLLERS_FILE" in worker
        assert "/var/run/secrets/stargate-aap" in worker
        assert "stargate-aap-controllers" in worker
