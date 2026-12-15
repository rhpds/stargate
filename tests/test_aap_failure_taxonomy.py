"""Name the cause, not the task sentence.

Three failures measured on 2026-12-15 through the AAP controllers, all of which
the collector stored without the fact that named them:

* `ocp4_workload_rhacs` spent two hours polling `Wait for Central availability`
  against a StackRox `Central` whose own status said `Irreconcilable=True`,
  `reason=ReconcileError`, "tainted resource ... RHSB-2026-022". The stored
  cause was the task name.
* `ocp4_workload_rhacs` and a genuinely slow catalog produced the identical task
  text, so grouping on task alone merged two causes into one 21-job group.
* 29 of 104 failed RHPDS jobs were `-destroy` jobs failing on dead-cluster DNS,
  which ranked `install_operator` above every real provision failure.

These tests pin the extraction, the grouping key, and the ranking.
"""

import json

import pytest

from collectors.aap import collect_aap


def _event_page(*events):
    return json.dumps({"results": list(events)})


class _Response:
    def __init__(self, payload: str):
        self._payload = payload.encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        return None


def _central_result(**condition_overrides):
    condition = {
        "type": "Irreconcilable",
        "status": "True",
        "reason": "ReconcileError",
        "message": (
            "terminal error: tainted resource: The operator could not verify that "
            "RBAC was safe for this resource. See "
            "https://access.redhat.com/security/vulnerabilities/RHSB-2026-022"
        ),
    }
    condition.update(condition_overrides)
    return {
        "api_found": True,
        "attempts": 120,
        "resources": [{
            "apiVersion": "platform.stackrox.io/v1alpha1",
            "kind": "Central",
            "metadata": {"name": "stackrox-central-services"},
            "status": {
                "conditions": [
                    {"type": "Available", "status": "False", "reason": "NoWorkloads"},
                    condition,
                ],
            },
        }],
    }


class TestTerminalCondition:
    def test_irreconcilable_is_read(self):
        terminal = collect_aap._terminal_condition(_central_result())

        assert terminal["type"] == "Irreconcilable"
        assert terminal["reason"] == "ReconcileError"
        assert "RHSB-2026-022" in terminal["message"]

    def test_non_terminal_conditions_are_not_reported(self):
        """Available=False is a symptom; Irreconcilable=True is the verdict."""
        res = {"resources": [{"status": {"conditions": [
            {"type": "Available", "status": "False", "reason": "NoWorkloads"},
            {"type": "Progressing", "status": "True", "reason": "Reconciling"},
        ]}}]}

        assert collect_aap._terminal_condition(res) is None

    def test_terminal_type_with_false_status_is_not_a_cause(self):
        """Kubernetes keeps the condition after recovery; False is not terminal."""
        terminal = collect_aap._terminal_condition(_central_result(status="False"))

        assert terminal is None

    def test_shapes_without_resources_are_ignored(self):
        for res in ({}, {"resources": None}, {"resources": []}, {"msg": "Timed out"},
                    {"resources": [{"kind": "Cluster", "status": {"status": "adding-hosts"}}]}):
            assert collect_aap._terminal_condition(res) is None

    def test_credentials_in_the_result_cannot_leak(self):
        """The Assisted Installer result carries a live access_token.

        Job 115331's `res` is 4,332 bytes and includes `access_token`; the
        terminal-condition reader must only ever touch four fields of a
        condition, never the surrounding dict.
        """
        res = {
            "access_token": "eyJhbGciOiJIUzI1NiJ9.LIVE-TOKEN",
            "result": {"status": "insufficient", "hosts": []},
            "resources": [{"status": {"conditions": [
                {"type": "Degraded", "status": "True", "reason": "Insufficient",
                 "message": "cluster is not ready for install"},
            ]}}],
        }

        terminal = collect_aap._terminal_condition(res)

        assert terminal["reason"] == "Insufficient"
        assert "LIVE-TOKEN" not in json.dumps(terminal)
        assert set(terminal) == {"type", "status", "reason", "message"}

    def test_condition_message_is_capped(self):
        terminal = collect_aap._terminal_condition(
            _central_result(message="x" * 5000))

        assert len(terminal["message"]) == 300


class TestAssistedClusterStatus:
    """The wait module times out on a cluster that may still be moving.

    Storing that as "Timed out waiting for hosts to be ready" makes a scale-up
    that never registered a host look identical to a cluster that registered
    two and refused to install — the two measured modes on 2026-12-15.
    """

    @staticmethod
    def _res(status, hosts, status_info="cluster is adding hosts to existing OCP cluster"):
        return {
            "msg": "Timed out waiting for hosts to be ready",
            "result": {
                "kind": "Cluster",
                "id": "c1a2b3c4",
                "status": status,
                "status_info": status_info,
                "hosts": hosts,
                "progress": {"current_stage": "preparing-for-installation"},
            },
        }

    def test_scale_up_with_no_hosts(self):
        cluster = collect_aap._assisted_cluster(self._res("adding-hosts", []))

        assert cluster["status"] == "adding-hosts"
        assert cluster["hosts"] == 0
        assert cluster["stage"] == "preparing-for-installation"

    def test_install_with_too_few_hosts(self):
        cluster = collect_aap._assisted_cluster(
            self._res("insufficient", [{"id": "h1"}, {"id": "h2"}]))

        assert cluster["status"] == "insufficient"
        assert cluster["hosts"] == 2

    def test_hosts_are_counted_not_reproduced(self):
        """A host object carries credentials; only the count leaves here."""
        hosts = [{"id": "h1", "access_token": "LIVE-TOKEN", "inventory": "x" * 500}]

        cluster = collect_aap._assisted_cluster(self._res("insufficient", hosts))

        assert cluster["hosts"] == 1
        assert "LIVE-TOKEN" not in json.dumps(cluster)
        assert set(cluster) == {"status", "status_info", "hosts", "stage"}

    def test_non_cluster_results_are_ignored(self):
        for res in ({}, {"result": None}, {"result": {"msg": "boom"}},
                    {"result": {"status": "ok"}}, {"msg": "Timed out"}):
            assert collect_aap._assisted_cluster(res) is None

    def test_terminal_condition_and_assisted_are_independent(self):
        """One is a verdict, the other is the state the clock ran out on."""
        rhacs = _central_result()
        assisted = self._res("adding-hosts", [])

        assert collect_aap._terminal_condition(assisted) is None
        assert collect_aap._assisted_cluster(rhacs) is None


class TestGroupingNamesTheRole:
    def test_same_task_different_role_is_two_groups(self):
        grouped = collect_aap.group_failures([
            {"failing_task": "Stop before creating a Subscription", "role": "ocp4_workload_rhacs",
             "error": "tainted resource", "type": "provision"},
            {"failing_task": "Stop before creating a Subscription", "role": "ocp4_days_workload_ztwim",
             "error": "catalog not usable", "type": "provision"},
        ])

        assert len(grouped) == 2
        assert {g["role"] for g in grouped} == {"ocp4_workload_rhacs", "ocp4_days_workload_ztwim"}

    def test_role_is_reported_even_when_absent(self):
        grouped = collect_aap.group_failures([
            {"failing_task": "Task A", "error": "boom", "type": "provision"},
        ])

        assert grouped[0]["role"] == ""

    def test_counts_still_add_up_per_group(self):
        grouped = collect_aap.group_failures([
            {"failing_task": "Wait for Central availability", "role": "ocp4_workload_rhacs",
             "error": "tainted", "type": "provision", "cluster": "ocpv05", "lab_code": "LB1543"},
            {"failing_task": "Wait for Central availability", "role": "ocp4_workload_rhacs",
             "error": "tainted", "type": "provision", "cluster": "ocpv06", "lab_code": "LB1543"},
        ])

        assert len(grouped) == 1
        assert grouped[0]["count"] == 2
        assert grouped[0]["clusters"] == ["ocpv05", "ocpv06"]
        assert grouped[0]["labs"] == ["LB1543"]

    def test_terminal_reason_survives_grouping(self):
        grouped = collect_aap.group_failures([
            {"failing_task": "Wait for Central availability", "role": "ocp4_workload_rhacs",
             "error": "tainted", "type": "provision", "terminal_reason": "ReconcileError"},
        ])

        assert grouped[0]["terminal_reason"] == "ReconcileError"

    def test_assisted_status_survives_grouping(self):
        grouped = collect_aap.group_failures([
            {"failing_task": "Wait for the hosts to be ready",
             "role": "host_ocp4_assisted_scale", "error": "Timed out",
             "type": "provision", "cluster_status": "adding-hosts"},
        ])

        assert grouped[0]["cluster_status"] == "adding-hosts"

    def test_scale_and_install_waits_do_not_merge(self):
        """Same task text, different role, different reason: hosts 0 vs hosts 2."""
        grouped = collect_aap.group_failures([
            {"failing_task": "Wait for the hosts to be ready",
             "role": "host_ocp4_assisted_scale", "error": "Timed out",
             "type": "provision", "cluster_status": "adding-hosts", "cluster_hosts": 0},
            {"failing_task": "Wait for the hosts to be ready",
             "role": "host_ocp4_assisted_installer", "error": "Timed out",
             "type": "provision", "cluster_status": "insufficient", "cluster_hosts": 2},
        ])

        assert {g["role"] for g in grouped} == {
            "host_ocp4_assisted_scale", "host_ocp4_assisted_installer"}


class TestEventFetchKeepsTheTerminalCondition:
    def test_failed_event_carries_terminal_condition(self, monkeypatch):
        page = _event_page({
            "id": 11,
            "event": "runner_on_failed",
            "task": "Wait for Central availability",
            "play": "Step 004 Software",
            "role": "ocp4_workload_rhacs",
            "event_data": {
                "task": "Wait for Central availability",
                "role": "ocp4_workload_rhacs",
                "res": dict(_central_result(), msg=""),
            },
        })
        monkeypatch.setattr(collect_aap.urllib.request, "urlopen",
                            lambda *a, **kw: _Response(page))

        events = collect_aap._fetch_job_events({"url": "https://aap.example", "token": "t"}, 7)

        assert events[0]["role"] == "ocp4_workload_rhacs"
        assert events[0]["terminal"]["type"] == "Irreconcilable"
        assert events[0]["terminal"]["reason"] == "ReconcileError"
        # Always present, so consumers never branch on the key existing.
        assert events[0]["assisted"] is None


class TestTeardownIsNotACause:
    """Fleet collection: destroy failures are counted, never ranked."""

    @staticmethod
    def _run_collection(monkeypatch, failures):
        controllers = [{"name": "event1", "url": "https://aap.example", "token": "t",
                        "scope": "event"}]
        monkeypatch.setattr(collect_aap, "load_aap_controllers", lambda: controllers)
        monkeypatch.setattr(collect_aap, "_collection_lock", collect_aap.threading.Lock())
        monkeypatch.setattr(collect_aap, "_fetch_jobs",
                            lambda controller, query: failures
                            if "status=failed" in query else [])
        monkeypatch.setattr(collect_aap, "_fetch_job_events",
                            lambda controller, job_id: [{
                                "id": job_id,
                                "task": {1: "Get Installed CSV", 2: "Wait for Central availability"}[job_id],
                                "play": "Step 004 Software",
                                "role": {1: "install_operator", 2: "ocp4_workload_rhacs"}[job_id],
                                "terminal": None,
                                "event_data": {"res": {"msg": "boom"}},
                            }])
        monkeypatch.setattr(collect_aap, "_fetch_job_counts",
                            lambda controller, cutoff: {"total": 5, "successful": 3, "failed": 2,
                                                        "running": 0, "provision_total": 5,
                                                        "provision_success": 3})
        collect_aap._cache["data"] = None
        collect_aap._cache["ts"] = 0
        return collect_aap._collect_aap_jobs(24)

    def test_destroy_failure_is_counted_but_not_ranked(self, monkeypatch):
        failures = [
            {"id": 1, "name": "RHPDS agd-v2.platform-eng-ocp5-aws.event-aaaaa-1-destroy-bbbb",
             "status": "failed", "elapsed": 60, "finished": "2026-12-15T10:00:00Z"},
            {"id": 2, "name": "RHPDS rh1-2027.lb1543-ocp-ops-day-cnv.event-ccccc-1-provision-dddd",
             "status": "failed", "elapsed": 7200, "finished": "2026-12-15T11:00:00Z"},
        ]

        data = self._run_collection(monkeypatch, failures)

        assert data["summary"]["destroy_failures_24h"] == 1
        assert data["summary"]["provision_failures_24h"] == 1
        assert [g["role"] for g in data["top_errors"]] == ["ocp4_workload_rhacs"]

    def test_lab_top_error_is_a_provision_failure(self, monkeypatch):
        failures = [
            {"id": 1, "name": "RHPDS rh1-2027.lb1066-rh1-ocp5-opp.event-aaaaa-1-destroy-bbbb",
             "status": "failed", "elapsed": 60, "finished": "2026-12-15T10:00:00Z"},
            {"id": 2, "name": "RHPDS rh1-2027.lb1066-rh1-ocp5-opp.event-ccccc-1-provision-dddd",
             "status": "failed", "elapsed": 7200, "finished": "2026-12-15T11:00:00Z"},
        ]

        data = self._run_collection(monkeypatch, failures)

        assert data["by_lab"]["LB1066"]["destroy"] == 1
        assert data["by_lab"]["LB1066"]["provision"] == 1
        assert data["by_lab"]["LB1066"]["top_role"] == "ocp4_workload_rhacs"


class TestPersistedTopErrorNamesTheRole:
    def test_role_prefixes_the_column(self, db):
        from db import repository
        from db.models import AAPJobMetric

        repository.save_aap_metrics(db, {
            "summary": {"total_jobs": 10, "successful": 9, "failed": 1, "running": 0},
            "top_errors": [{"role": "ocp4_workload_rhacs", "error": "tainted resource"}],
        })

        row = db.query(AAPJobMetric).one()
        assert row.top_error == "ocp4_workload_rhacs: tainted resource"

    def test_missing_role_still_writes_the_error(self, db):
        from db import repository
        from db.models import AAPJobMetric

        repository.save_aap_metrics(db, {
            "summary": {"total_jobs": 1, "successful": 0, "failed": 1, "running": 0},
            "top_errors": [{"error": "boom"}],
        })

        assert db.query(AAPJobMetric).one().top_error == "boom"

    def test_no_top_errors_writes_null(self, db):
        from db import repository
        from db.models import AAPJobMetric

        repository.save_aap_metrics(db, {"summary": {"total_jobs": 0}, "top_errors": []})

        assert db.query(AAPJobMetric).one().top_error is None
