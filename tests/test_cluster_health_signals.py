"""The fleet signal must distinguish pressure from failure, and say so.

Two defects sat behind a single alert, found on 2026-11-30:

- ``StarGateClustersUnhealthy`` compared the count of ``status == "healthy"``
  clusters to the fleet size. ``warning`` is set for capacity pressure alone
  (avg CPU > 70%, any hot node, > 50 VMs/node), so the rule was true in 64% of
  hourly samples over the preceding week and bottomed at one cluster of five.
  A warning that is always on carries no information.
- A tick that raised produced no node or pod data, so every threshold computed
  to zero and ``_run_history_writer`` recorded the cluster as ``healthy``.
  The one failure mode the alert existed to catch was the one it could not see.

The fix splits availability from capacity: ``cli.scheduler.cluster_snapshot_status``
grades a tick, ``api.app._publish_cluster_health`` exposes the verdict per
cluster, and the rules alert on ``< 1`` (critical/error) and on a cluster
ceasing to report.
"""

import pytest

from cli.scheduler import cluster_snapshot_status


class TestSnapshotGrading:
    def test_a_quiet_cluster_is_healthy(self):
        assert cluster_snapshot_status() == ("healthy", [])

    def test_capacity_pressure_is_a_warning_not_a_failure(self):
        # 75% CPU is routine on a demo platform; it must not read as unhealthy.
        status, issues = cluster_snapshot_status(avg_cpu=75)
        assert status == "warning"
        assert issues == []

    def test_a_hot_node_warns_rather_than_fails(self):
        status, issues = cluster_snapshot_status(hot_nodes=2)
        assert status == "warning"
        assert any("nodes >80% CPU" in i for i in issues)

    def test_overcommitment_warns_rather_than_fails(self):
        status, _ = cluster_snapshot_status(vms_per_node=61.5)
        assert status == "warning"

    def test_sustained_cpu_is_critical(self):
        status, issues = cluster_snapshot_status(avg_cpu=85)
        assert status == "critical"
        assert any("85%" in i for i in issues)

    def test_a_failed_tick_is_an_error_not_healthy(self):
        # The regression: empty node/pod data used to grade "healthy".
        status, issues = cluster_snapshot_status(tick_error="kubeconfig expired")
        assert status == "error"
        assert any("kubeconfig expired" in i for i in issues)

    def test_the_error_wins_over_the_zeroes(self):
        # A failed tick has avg_cpu=0, hot_nodes=0, vms_per_node=0 — all of
        # which would otherwise compute "healthy". Critical data from a
        # previous tick must not outrank a current failure either.
        status, _ = cluster_snapshot_status(avg_cpu=95, tick_error="timeout")
        assert status == "error"


@pytest.fixture
def published():
    """Publish a snapshot and return the gauges as {cluster: verdict}."""
    from api.app import _publish_cluster_health
    from api.metrics import generate_latest

    def _publish(scans):
        _publish_cluster_health(scans)
        out = {}
        for line in generate_latest().decode().splitlines():
            if line.startswith("stargate_cluster_health{"):
                cluster = line.split('cluster="')[1].split('"')[0]
                out[cluster] = float(line.rsplit(" ", 1)[1])
        return out

    yield _publish

    from api.metrics import cluster_health
    cluster_health.clear()


class TestClusterHealthGauge:
    def test_verdicts_map_to_numbers(self, published):
        got = published([
            {"cluster": "ocpv03", "status": "healthy"},
            {"cluster": "ocpv07", "status": "warning"},
            {"cluster": "ocpv08", "status": "critical"},
            {"cluster": "ocpv09", "status": "error"},
        ])
        assert got == {"ocpv03": 2, "ocpv07": 1, "ocpv08": 0, "ocpv09": 0}

    def test_an_unknown_status_is_not_health(self, published):
        # A typo or a new status must fail closed. Alerting on < 1 means an
        # unrecognised value has to land at 0, never at 2.
        got = published([{"cluster": "ocpv06", "status": "unknown"}])
        assert got == {"ocpv06": 0}

    def test_a_cluster_that_stops_reporting_loses_its_series(self, published):
        """The count-based rule depends on this: no series, not a stale one."""
        published([
            {"cluster": "ocpv03", "status": "healthy"},
            {"cluster": "ocpv06", "status": "healthy"},
        ])
        got = published([{"cluster": "ocpv03", "status": "healthy"}])
        assert got == {"ocpv03": 2}

    def test_an_unreadable_snapshot_clears_everything(self, published):
        """No snapshot means no known state; frozen verdicts would hide it."""
        published([{"cluster": "ocpv03", "status": "healthy"}])
        assert published([]) == {}


class TestRulesUseTheSplitSignal:
    def test_availability_and_capacity_are_separate_alerts(self):
        from pathlib import Path

        template = (
            Path(__file__).resolve().parent.parent
            / "deploy" / "helm" / "stargate" / "templates" / "monitoring.yaml"
        ).read_text()
        assert "alert: StarGateClusterCritical" in template
        assert "alert: StarGateClusterMissing" in template
        # The rule that fired on CPU load must be gone, not merely reworded.
        assert "StarGateClustersUnhealthy" not in template
        assert "stargate_scanner_clusters_healthy <" not in template

    def test_the_missing_cluster_rule_counts_clusters_not_series(self):
        """Two replicas publish each cluster; a raw count would double it."""
        from pathlib import Path

        template = (
            Path(__file__).resolve().parent.parent
            / "deploy" / "helm" / "stargate" / "templates" / "monitoring.yaml"
        ).read_text()
        assert "count(count by (cluster) (stargate_cluster_health))" in template
