"""The fleet signal must distinguish pressure from failure, and say so.

Three defects sat behind a single alert, found on 2026-11-30:

- ``StarGateClustersUnhealthy`` compared the count of ``status == "healthy"``
  clusters to the fleet size. ``warning`` is set for capacity pressure alone
  (avg CPU > 70%, any hot node, > 50 VMs/node), so the rule was true in 64% of
  hourly samples over the preceding week and bottomed at one cluster of five.
  A warning that is always on carries no information.
- A tick that raised produced no node or pod data, so every threshold computed
  to zero and ``_run_history_writer`` recorded the cluster as ``healthy``.
  The one failure mode the alert existed to catch was the one it could not see.
- ``StarGateClusterMissing`` counted published series, but a dead cluster keeps
  its series: the history writer re-emits the last result it has into every new
  snapshot, and the API keeps serving the last complete snapshot even when the
  scheduler is gone. The count never drops, so the rule could not fire.

The fix splits availability from capacity, and separates "quiet" from "gone":
``cli.scheduler.cluster_snapshot_status`` grades a tick,
``api.app._publish_cluster_health`` exposes the verdict and the scan's own
timestamp per cluster, and the rules alert on ``< 1`` (critical/error) and on
the age of the last completed scan.
"""

import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from cli.scheduler import cluster_snapshot_status, scan_row, scan_verdict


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


class TestPodHealthGrading:
    """Pod trouble is a warning, because it is not availability loss.

    Before this, a crashloop appended an issue but left ``status`` alone, and
    the failing-namespace share never reached the grader at all. ocpv09 served
    as ``status: healthy`` while carrying ``sandbox_crashloop: 1``; the
    dashboard drew it green.
    """

    def test_a_crashloop_warns(self):
        status, issues = cluster_snapshot_status(crashloops=1)
        assert status == "warning"
        assert any("CrashLoopBackOff" in i for i in issues)

    def test_a_tenth_of_labs_failing_warns(self):
        status, issues = cluster_snapshot_status(sandbox_active=100, sandbox_failing=10)
        assert status == "warning"
        assert any("10/100 labs failing" in i for i in issues)

    def test_a_high_failing_share_still_warns(self):
        # 40% of labs failing is bad, but it is not availability loss: paging
        # on it would teach the reader to ignore the page.
        status, issues = cluster_snapshot_status(sandbox_active=100, sandbox_failing=40)
        assert status == "warning"
        assert any("40/100 labs failing" in i for i in issues)

    def test_failures_below_the_threshold_stay_healthy(self):
        # One bad lab in twenty is ordinary churn, not a cluster verdict.
        status, issues = cluster_snapshot_status(sandbox_active=20, sandbox_failing=1)
        assert status == "healthy"
        assert issues == []

    def test_an_idle_cluster_cannot_divide_by_zero(self):
        status, issues = cluster_snapshot_status(sandbox_active=0, sandbox_failing=0)
        assert status == "healthy"
        assert issues == []

    def test_pod_trouble_does_not_upgrade_a_critical(self):
        status, _ = cluster_snapshot_status(
            avg_cpu=95, crashloops=2, sandbox_active=100, sandbox_failing=50,
        )
        assert status == "critical"

    def test_pod_trouble_does_not_overwrite_an_error(self):
        status, issues = cluster_snapshot_status(
            crashloops=3, sandbox_active=100, sandbox_failing=50, tick_error="timeout",
        )
        assert status == "error"
        assert issues == ["scan error: timeout"]


class TestScanVerdict:
    """The real failure shapes, not the one the code assumed."""

    def test_a_failed_tier1_read_is_an_error(self):
        # `_tier1_nodes` catches its own exceptions and returns the error in
        # place of the metrics, so nothing escapes `tick()` — which is why
        # looking only at result["error"] never saw a dead cluster.
        result = {
            "cluster": "ocpv03",
            "nodes": {"error": "oc top nodes exited 1: Unauthorized"},
            "pods": {"total_vms": 0, "crashloops": 0},
        }
        status, issues = scan_verdict(result)
        assert status == "error"
        assert any("Unauthorized" in i for i in issues)

    def test_an_escaped_exception_is_an_error(self):
        status, issues = scan_verdict({"cluster": "ocpv03", "error": "timeout"})
        assert status == "error"
        assert any("timeout" in i for i in issues)

    def test_zeroes_without_an_error_are_still_healthy(self):
        # A cluster that really reported nothing is quiet, not broken. If this
        # graded error the fix would trade a false negative for a false alarm.
        result = {"nodes": {"total_nodes": 6, "compute_nodes": 5, "avg_cpu": 0, "hot_nodes": 0}}
        assert scan_verdict(result)[0] == "healthy"

    def test_a_loaded_cluster_still_grades_on_its_numbers(self):
        result = {"nodes": {"compute_nodes": 5, "avg_cpu": 85, "hot_nodes": 0}}
        assert scan_verdict(result)[0] == "critical"

    def test_no_result_fails_closed(self):
        assert scan_verdict({})[0] == "error"

    def test_pod_counts_reach_the_grader(self):
        # The wiring, not the grading: `scan_verdict` must pass the worker's
        # failing-share through, or the tier-1 threshold can never fire.
        result = {
            "nodes": {"compute_nodes": 5, "avg_cpu": 20, "hot_nodes": 0},
            "pods": {"total_vms": 100, "sandbox_active": 200, "sandbox_failing": 60},
        }
        status, issues = scan_verdict(result)
        assert status == "warning"
        assert any("60/200 labs failing" in i for i in issues)

    def test_a_crashloop_reaches_the_grader(self):
        result = {
            "nodes": {"compute_nodes": 5, "avg_cpu": 20, "hot_nodes": 0},
            "pods": {"crashloops": 1},
        }
        assert scan_verdict(result)[0] == "warning"


class TestTier1ReadFailure:
    """`oc` exiting non-zero must not become an idle cluster."""

    def _worker(self):
        from cli.worker import ClusterState, ClusterWorker

        w = ClusterWorker.__new__(ClusterWorker)
        w.state = ClusterState(name="ocpv03", kubeconfig="kubeconfig-ocpv03")
        w._env = {}
        return w

    def test_a_non_zero_exit_is_an_error(self, monkeypatch):
        import cli.worker as worker_mod

        monkeypatch.setattr(
            worker_mod.subprocess, "run",
            lambda *a, **k: SimpleNamespace(
                returncode=1, stdout="", stderr="error: You must be logged in\n",
            ),
        )
        result = self._worker()._tier1_nodes()
        assert "error" in result
        assert "logged in" in result["error"]
        # The previous numbers must not survive as if they were current.
        assert "avg_cpu" not in result

    def test_headers_with_no_rows_is_an_error(self, monkeypatch):
        # Exit 0, nothing parsed: still no data. A zero-node cluster is not
        # something this platform runs, so this cannot mean "idle".
        import cli.worker as worker_mod

        monkeypatch.setattr(
            worker_mod.subprocess, "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        result = self._worker()._tier1_nodes()
        assert "no nodes" in result["error"]

    def test_a_good_read_still_parses(self, monkeypatch):
        import cli.worker as worker_mod

        stdout = (
            "ip-10-0-1-1.ec2.internal   4500m   12%   15000Mi   20%\n"
            "ip-10-0-1-2.ec2.internal   6000m   60%   20000Mi   40%\n"
        )
        monkeypatch.setattr(
            worker_mod.subprocess, "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout, stderr=""),
        )
        result = self._worker()._tier1_nodes()
        assert "error" not in result
        assert result["total_nodes"] == 2
        assert result["compute_nodes"] == 2
        assert result["avg_cpu"] == 36.0


class TestScanRowCarriesTheScanTime:
    """The age of the data, not the age of the file that repeats it."""

    def _thread(self, last_tick_at, result):
        from cli.worker import ClusterState

        wt = SimpleNamespace(
            worker=SimpleNamespace(state=ClusterState(name="ocpv03", kubeconfig="k")),
            last_result=result,
            last_tick_at=last_tick_at,
        )
        return wt

    def test_scanned_at_is_the_tick_time(self):
        tick_at = time.time() - 3600
        row = scan_row(self._thread(tick_at, {
            "timestamp": "2026-11-30T12:00:00+00:00",
            "nodes": {"total_nodes": 6, "compute_nodes": 5, "avg_cpu": 20, "hot_nodes": 0},
            "pods": {"total_vms": 100},
        }))
        scanned = datetime.fromisoformat(row["scanned_at"])
        assert abs(scanned.timestamp() - tick_at) < 1
        # The write time still says "now" — which is exactly why it cannot be
        # the staleness signal.
        written = datetime.fromisoformat(row["timestamp"])
        assert (datetime.now(timezone.utc) - written).total_seconds() < 5

    def test_a_dead_thread_keeps_its_old_scan_time(self):
        """Re-emission is why the count-based rule could never fire."""
        tick_at = time.time() - 7200
        result = {"nodes": {"compute_nodes": 5, "avg_cpu": 0, "hot_nodes": 0}, "pods": {}}
        first = scan_row(self._thread(tick_at, result))
        time.sleep(0.01)
        second = scan_row(self._thread(tick_at, result))
        assert first["scanned_at"] == second["scanned_at"]
        # …and it is still graded healthy, because the numbers are still
        # healthy. Age is the only signal left, hence the timestamp gauge.
        assert second["status"] == "healthy"

    def test_a_failed_tick_is_recorded_as_error(self):
        row = scan_row(self._thread(time.time(), {
            "nodes": {"error": "oc adm top nodes exited 1: Unauthorized"},
        }))
        assert row["status"] == "error"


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


@pytest.fixture
def scan_times():
    """Publish a snapshot and return the scan timestamps as {cluster: unix}."""
    from api.app import _publish_cluster_health
    from api.metrics import cluster_last_scan, generate_latest

    def _publish(scans):
        _publish_cluster_health(scans)
        out = {}
        for line in generate_latest().decode().splitlines():
            if line.startswith("stargate_cluster_last_scan_timestamp_seconds{"):
                cluster = line.split('cluster="')[1].split('"')[0]
                out[cluster] = float(line.rsplit(" ", 1)[1])
        return out

    yield _publish

    cluster_last_scan.clear()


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


class TestScanAgeGauge:
    def test_the_gauge_is_the_scan_time_not_the_write_time(self, scan_times):
        # A dead cluster's row carries an old scanned_at and a fresh timestamp.
        # Publishing the write time would make every cluster look current.
        got = scan_times([{
            "cluster": "ocpv03",
            "status": "healthy",
            "scanned_at": "2026-11-30T09:00:00+00:00",
            "timestamp": "2026-11-30T12:00:00+00:00",
        }])
        assert got == {"ocpv03": datetime(2026, 11, 30, 9, tzinfo=timezone.utc).timestamp()}

    def test_an_old_snapshot_falls_back_to_its_timestamp(self, scan_times):
        """Snapshots written before `scanned_at` existed must still publish."""
        got = scan_times([{
            "cluster": "ocpv06",
            "status": "healthy",
            "timestamp": "2026-11-30T12:00:00+00:00",
        }])
        assert got == {"ocpv06": datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp()}

    def test_an_unparseable_stamp_is_not_now(self, scan_times):
        # Fail closed: publishing "now" for a garbage timestamp would hide a
        # stale cluster behind a fresh-looking age.
        got = scan_times([{"cluster": "ocpv07", "status": "healthy", "scanned_at": "yesterday"}])
        assert got == {}

    def test_clearing_the_snapshot_drops_the_series(self, scan_times):
        scan_times([{"cluster": "ocpv03", "status": "healthy", "scanned_at": "2026-11-30T09:00:00Z"}])
        assert scan_times([]) == {}


class TestDashboardAgreesWithTheGauge:
    """The CLI dashboard is the surface a human reads during an incident."""

    def _scheduler(self, last_result):
        from cli.scheduler import Scheduler
        from cli.worker import ClusterState

        s = Scheduler.__new__(Scheduler)
        s.workers = [SimpleNamespace(
            worker=SimpleNamespace(state=ClusterState(name="ocpv03", kubeconfig="k")),
            tick_count=1,
            error_count=0,
            offset=0,
            running=True,
            last_result=last_result,
        )]
        return s

    def _row(self, last_result):
        lines = self._scheduler(last_result).format_dashboard().splitlines()
        return next(line for line in lines if "ocpv03" in line)

    def test_a_failed_read_is_red_not_green(self):
        row = self._row({"nodes": {"error": "oc adm top nodes exited 1: Unauthorized"}})
        assert "error" in row
        assert "🔴" in row

    def test_capacity_pressure_stays_yellow(self):
        row = self._row({"nodes": {"compute_nodes": 5, "avg_cpu": 75, "hot_nodes": 0}})
        assert "warning" in row
        assert "🟡" in row

    def test_an_idle_cluster_is_green(self):
        row = self._row({"nodes": {"compute_nodes": 5, "avg_cpu": 10, "hot_nodes": 0}})
        assert "healthy" in row
        assert "🟢" in row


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

    def test_the_gone_rule_measures_the_age_of_the_last_scan(self):
        from pathlib import Path

        template = (
            Path(__file__).resolve().parent.parent
            / "deploy" / "helm" / "stargate" / "templates" / "monitoring.yaml"
        ).read_text()
        assert "alert: StarGateClusterScanStale" in template
        # It must compute age in the expression. A precomputed age series only
        # moves when the publisher runs, which is the case that stops.
        assert "time() - stargate_cluster_last_scan_timestamp_seconds" in template
        assert "stargate_cluster_scan_age_seconds" not in template
