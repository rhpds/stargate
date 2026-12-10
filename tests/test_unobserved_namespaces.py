"""Labs that exist but that tier 3 can never see.

Tier 2 builds the rotation from ``oc get pods -A``: a namespace joins
``all_sandbox_namespaces`` only when something is running in it. A lab whose
workloads are all stopped therefore has no pods, is never a tier-3 candidate,
and produces no run — which is indistinguishable from a healthy lab nobody
needed to look at.

Found 2026-12-03 on ocpv06: ``sandbox-g84r9-ocp4-cluster`` had no run for 15
days, no warning, and no log line. Its published live list omitted it in 215
of 223 surviving snapshots, and all five of its pods were created the
afternoon the gap ended — the lab had simply been powered off
(docs/operating/cluster-fleet.md). Fleet-wide that day: 272 of 1,197 lab namespaces.

These tests pin the *measurement* of that gap. Selection is unchanged on
purpose: scanning a powered-off lab reports every VM stage as failed, and
"stopped" is not "broken" — that is a rubric decision, not an inventory one.
"""

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import tier3_freshness
from cli.scheduler import scan_row
from cli.worker import ClusterWorker, looks_like_lab, parse_lab_namespaces


def _completed(stdout="", returncode=0, stderr=""):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def _worker(monkeypatch, api_url=None):
    # ClusterWorker resolves a kubeconfig path in __init__; the tests never
    # shell out to a real cluster, so any readable path will do.
    monkeypatch.setattr("cli.worker.resolve_kubeconfig", lambda *a, **k: Path("/dev/null"))
    return ClusterWorker("ocpv06", "kubeconfig-ocpv06", api_url=api_url)


class TestLabNamespacePredicate:
    def test_lab_shapes_are_recognised(self):
        assert looks_like_lab("sandbox-g84r9-ocp4-cluster")
        assert looks_like_lab("showroom-abc123")
        assert looks_like_lab("ocp4-cluster-cnv-us-south-ocp-1")

    def test_non_lab_namespaces_are_not(self):
        assert not looks_like_lab("openshift-monitoring")
        assert not looks_like_lab("sandbox-assignment-api")
        # `user-*` holds showroom pods, but only the pod scan can say so.
        assert not looks_like_lab("user-alice")

    def test_parse_accepts_oc_name_output(self):
        out = "\n".join([
            "namespace/sandbox-live-ocp4-cluster",
            "namespace/openshift-monitoring",
            "namespace/ocp4-cluster-cnv-us-south-ocp-1",
            "",
        ])
        assert parse_lab_namespaces(out) == {
            "sandbox-live-ocp4-cluster",
            "ocp4-cluster-cnv-us-south-ocp-1",
        }

    def test_parse_accepts_the_table_form(self):
        # `oc get ns --no-headers` prints NAME STATUS AGE; the STATUS column
        # must never be mistaken for a namespace.
        out = "sandbox-live-ocp4-cluster   Active   2d\nopenshift-monitoring   Active   30d\n"
        assert parse_lab_namespaces(out) == {"sandbox-live-ocp4-cluster"}


class TestNamespaceInventory:
    def test_a_failed_lookup_is_unknown_not_empty(self, monkeypatch):
        w = _worker(monkeypatch)
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: _completed(returncode=1))

        assert w._lab_namespaces() is None

    def test_a_raising_lookup_is_unknown_not_empty(self, monkeypatch):
        w = _worker(monkeypatch)

        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="oc", timeout=30)

        monkeypatch.setattr(subprocess, "run", boom)

        assert w._lab_namespaces() is None

    def test_namespaces_are_returned_with_or_without_pods(self, monkeypatch):
        w = _worker(monkeypatch)
        monkeypatch.setattr(
            subprocess, "run",
            lambda *a, **k: _completed("namespace/sandbox-a-ocp4-cluster\nnamespace/sandbox-b-ocp4-cluster\n"),
        )

        assert w._lab_namespaces() == {"sandbox-a-ocp4-cluster", "sandbox-b-ocp4-cluster"}


class TestTier2ReportsCoverage:
    def _run(self, pods_stdout, ns_stdout, ns_rc=0):
        def fake_run(cmd, *a, **k):
            if "namespaces" in cmd:
                return _completed(ns_stdout, returncode=ns_rc)
            return _completed(pods_stdout)

        return fake_run

    def test_zero_pod_labs_are_counted(self, monkeypatch):
        w = _worker(monkeypatch)
        pods = "sandbox-live-ocp4-cluster virt-launcher-x 1/1 Running\n"
        namespaces = "\n".join([
            "namespace/sandbox-live-ocp4-cluster",
            "namespace/sandbox-stopped-ocp4-cluster",
            "namespace/openshift-monitoring",
        ])
        monkeypatch.setattr(subprocess, "run", self._run(pods, namespaces))

        result = w._tier2_pods()

        assert result["sandbox_active"] == 1
        assert result["lab_namespaces"] == 2
        assert result["unobserved_namespaces"] == 1
        assert result["unobserved_sample"] == ["sandbox-stopped-ocp4-cluster"]

    def test_a_failed_inventory_is_not_reported_as_full_coverage(self, monkeypatch):
        w = _worker(monkeypatch)
        pods = "sandbox-live-ocp4-cluster virt-launcher-x 1/1 Running\n"
        monkeypatch.setattr(subprocess, "run", self._run(pods, "", ns_rc=1))

        result = w._tier2_pods()

        # None, not 0: the metric must go missing rather than claim the gap
        # closed exactly when it became unmeasurable.
        assert result["unobserved_namespaces"] is None
        assert result["lab_namespaces"] is None
        assert result["unobserved_sample"] is None
        assert result["sandbox_active"] == 1


class TestSnapshotCarriesCoverage:
    def _thread(self, pods):
        from cli.worker import ClusterState

        return SimpleNamespace(
            worker=SimpleNamespace(state=ClusterState(name="ocpv06", kubeconfig="k")),
            last_result={
                "timestamp": "2026-12-03T16:00:00+00:00",
                "nodes": {"compute_nodes": 5, "avg_cpu": 20, "hot_nodes": 0},
                "pods": {"total_vms": 0, **pods},
            },
            last_tick_at=None,
        )

    def test_counts_reach_the_scan_row(self):
        row = scan_row(self._thread({
            "lab_namespaces": 205,
            "unobserved_namespaces": 54,
            "unobserved_sample": ["sandbox-4bpgx-ocp4-cluster"],
        }))

        assert row["lab_namespaces"] == 205
        assert row["unobserved_namespaces"] == 54
        assert row["unobserved_sample"] == ["sandbox-4bpgx-ocp4-cluster"]

    def test_an_older_tick_yields_none_not_zero(self):
        row = scan_row(self._thread({}))

        assert row["unobserved_namespaces"] is None
        assert row["lab_namespaces"] is None


class TestCoverageGauge:
    def _values(self):
        from api.metrics import tier3_unobserved_namespaces

        return {
            s.labels["cluster"]: s.value
            for s in tier3_unobserved_namespaces.collect()[0].samples
        }

    def test_measured_clusters_are_published(self):
        from api.app import _publish_coverage

        _publish_coverage([
            {"cluster": "ocpv06", "unobserved_namespaces": 54},
            {"cluster": "ocpv07", "unobserved_namespaces": 82},
        ])

        assert self._values() == {"ocpv06": 54.0, "ocpv07": 82.0}

    def test_unmeasured_and_unknown_clusters_are_omitted(self):
        from api.app import _publish_coverage

        _publish_coverage([
            {"cluster": "ocpv06", "unobserved_namespaces": 54},
            {"cluster": "ocpv07", "unobserved_namespaces": None},
            {"cluster": "ocpv08"},
        ])

        assert self._values() == {"ocpv06": 54.0}

    def test_an_unreadable_snapshot_clears_the_series(self):
        from api.app import _publish_coverage

        _publish_coverage([{"cluster": "ocpv06", "unobserved_namespaces": 54}])
        _publish_coverage([])

        assert self._values() == {}


@pytest.fixture(autouse=True)
def _reset_state():
    tier3_freshness._state.clear()
    tier3_freshness._last_warn.clear()
    tier3_freshness._cache["clusters"] = []
    tier3_freshness._cache["computed_at"] = None
    yield
    tier3_freshness._state.clear()
    tier3_freshness._last_warn.clear()
    tier3_freshness._cache["clusters"] = []
    tier3_freshness._cache["computed_at"] = None


class TestFreshnessPayload:
    def _run(self, db, namespace, minutes_ago):
        from db.models import RunRecord

        db.add(RunRecord(
            run_id=f"run-{namespace}-{minutes_ago}",
            demo_id="d",
            namespace=namespace,
            requested_by="scanner",
            status="completed",
            rubric_version="v",
            cluster_name="ocpv06",
            started_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        ))
        db.commit()

    def test_unobserved_travels_with_the_snapshot(self, db):
        self._run(db, "sandbox-live-ocp4-cluster", 2)
        scan = [{
            "cluster": "ocpv06",
            "all_sandbox_namespaces": ["sandbox-live-ocp4-cluster"],
            "lab_namespaces": 2,
            "unobserved_namespaces": 1,
            "unobserved_sample": ["sandbox-stopped-ocp4-cluster"],
        }]

        [cluster] = tier3_freshness.compute(db, scan)

        assert cluster["live"] == 1
        assert cluster["unobserved"] == 1
        assert cluster["unobserved_sample"] == ["sandbox-stopped-ocp4-cluster"]

    def test_older_snapshots_report_unknown(self, db):
        self._run(db, "sandbox-live-ocp4-cluster", 2)
        scan = [{"cluster": "ocpv06", "all_sandbox_namespaces": ["sandbox-live-ocp4-cluster"]}]

        [cluster] = tier3_freshness.compute(db, scan)

        assert cluster["unobserved"] is None
