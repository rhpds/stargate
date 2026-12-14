"""The destroy job's sandbox namespace is the lifecycle identity.

Measured 2026-12-14 across 83 recent prod0 destroy jobs: 65 (78%) name a
`sandbox-*` namespace in `extra_vars`, but the collector's compaction kept only
the bastion/target hosts and the successful-jobs branch never parsed
`extra_vars` at all. So every `destroy-complete` episode and every
`ResolutionRecord` was keyed by the catalog item, and replaying 6,241 destroy
jobs against 69 teardown-shaped TRANSIENT investigations found **no join
through that key** — while 16/69 matched a successful destroy job naming their
exact namespace.

These tests pin the three links of that join: the collector keeps the
namespace without keeping the credentials beside it, the event carries it, and
the API writer keys the episode + resolution on it — with the catalog key kept
as the fallback so one job never counts twice.
"""

import json

import pytest

from api import app as stargate_app
from api.routers import _shared
from db.models import EvaluationRecord, ResolutionRecord


# ---------------------------------------------------------------------------
# Extraction — namespace only, validated, primary first
# ---------------------------------------------------------------------------

class TestExtractSandboxNamespaces:
    def test_primary_namespace_is_read_from_extra_vars(self):
        from collectors.aap import collect_aap as collector

        assert collector.extract_sandbox_namespaces(
            {"sandbox_openshift_namespace": "sandbox-jwbgg-zt-rhelbu"}
        ) == ["sandbox-jwbgg-zt-rhelbu"]

    def test_multi_sandbox_entries_are_all_read_primary_first(self):
        from collectors.aap import collect_aap as collector

        extra_vars = {
            "sandbox_openshift_namespace": "sandbox-67wv7-2-ocp4-cluster",
            "sandboxes": [
                {"namespace": "sandbox-67wv7-2-ocp4-cluster"},
                {"namespace": "sandbox-67wv7-1-ocp4-cluster"},
            ],
        }
        assert collector.extract_sandbox_namespaces(extra_vars) == [
            "sandbox-67wv7-2-ocp4-cluster",
            "sandbox-67wv7-1-ocp4-cluster",
        ]

    def test_duplicates_are_dropped_so_one_job_counts_once(self):
        from collectors.aap import collect_aap as collector

        extra_vars = {
            "sandbox_openshift_namespace": "sandbox-abc",
            "sandboxes": [{"namespace": "sandbox-abc"}, {"namespace": "sandbox-def"}],
        }
        assert collector.extract_sandbox_namespaces(extra_vars) == ["sandbox-abc", "sandbox-def"]

    def test_showroom_namespaces_are_accepted(self):
        from collectors.aap import collect_aap as collector

        assert collector.extract_sandbox_namespaces(
            {"sandbox_openshift_namespace": "showroom-summit-2026"}
        ) == ["showroom-summit-2026"]

    @pytest.mark.parametrize("bogus", [
        "ocpv08",                       # a cluster, not a namespace
        "bastion.example.com",          # a hostname
        "lmarshal-zt-rhelbu",           # a user lab code, not a sandbox
        "",
        None,
        42,
    ])
    def test_anything_that_is_not_a_sandbox_namespace_is_rejected(self, bogus):
        from collectors.aap import collect_aap as collector

        assert collector.extract_sandbox_namespaces(
            {"sandbox_openshift_namespace": bogus}
        ) == []

    def test_a_string_extra_vars_blob_is_parsed(self):
        from collectors.aap import collect_aap as collector

        assert collector.extract_sandbox_namespaces(
            json.dumps({"sandbox_openshift_namespace": "sandbox-from-string"})
        ) == ["sandbox-from-string"]

    @pytest.mark.parametrize("broken", ["", "{}", "not json", None, [], {"sandboxes": "nope"}])
    def test_unparseable_extra_vars_yields_no_namespaces_instead_of_raising(self, broken):
        from collectors.aap import collect_aap as collector

        assert collector.extract_sandbox_namespaces(broken) == []


# ---------------------------------------------------------------------------
# Collector — the namespace survives compaction, the credentials do not
# ---------------------------------------------------------------------------

class _Response:
    def __init__(self, data):
        self.data = data

    def read(self):
        return json.dumps(self.data).encode()

    def close(self):
        pass


def _job(id_, extra_vars):
    return {"id": id_, "name": "catalog.item.prod-test-destroy",
            "status": "successful", "finished": "2026-12-14T12:00:00Z",
            "extra_vars": extra_vars}


class TestFetchJobsCompaction:
    def _fetch(self, monkeypatch, jobs):
        from collectors.aap import collect_aap as collector

        monkeypatch.setattr(
            collector.urllib.request, "urlopen",
            lambda *a, **kw: _Response({"results": jobs, "next": None}),
        )
        return collector._fetch_jobs({"url": "https://aap.example", "token": "test"}, "page_size=200")

    def test_namespace_is_retained_and_credentials_still_dropped(self, monkeypatch):
        extra_vars = {
            "sandbox_openshift_namespace": "sandbox-abc-zt-rhelbu",
            "bastion_ansible_host": "ssh.ocpv08.example",
            "bastion_ansible_ssh_pass": "do-not-retain",
            "sandbox_openshift_api_key": "also-do-not-retain",
        }
        result = self._fetch(monkeypatch, [_job(1, json.dumps(extra_vars))])

        assert result[0]["namespaces"] == ["sandbox-abc-zt-rhelbu"]
        serialised = json.dumps(result)
        assert "do-not-retain" not in serialised
        assert json.loads(result[0]["extra_vars"])["bastion_ansible_host"] == "ssh.ocpv08.example"

    def test_a_job_without_extra_vars_still_carries_an_empty_list(self, monkeypatch):
        result = self._fetch(monkeypatch, [_job(2, {})])
        assert result[0]["namespaces"] == []


class TestCollectedEventsCarryNamespaces:
    def _collect(self, monkeypatch, jobs):
        from collectors.aap import collect_aap as collector

        monkeypatch.setattr(collector, "_cache", {"data": None, "ts": 0})
        monkeypatch.setattr(collector, "load_aap_controllers", lambda: [
            {"name": "prod0", "url": "https://aap.example", "scope": "production"},
        ])
        monkeypatch.setattr(
            collector, "_fetch_jobs",
            lambda c, query: [j for j in jobs if j["expect"] in query],
        )
        monkeypatch.setattr(collector, "_fetch_job_events", lambda c, job_id: [])
        monkeypatch.setattr(collector, "_fetch_job_counts", lambda *a: {"failed": 0, "total": 0})
        return collector.collect_aap_jobs()

    def test_a_successful_destroy_carries_its_namespaces(self, monkeypatch):
        jobs = [{"id": 7, "name": "catalog.item.prod-test-destroy", "status": "successful",
                 "finished": "2026-12-14T12:00:00Z", "elapsed": 60,
                 "namespaces": ["sandbox-abc", "sandbox-def"],
                 "expect": "status=successful"}]
        result = self._collect(monkeypatch, jobs)
        event = next(e for e in result["recent_events"] if e["job_id"] == 7)
        assert event["type"] == "destroy"
        assert event["namespaces"] == ["sandbox-abc", "sandbox-def"]

    def test_a_failed_destroy_carries_its_namespaces_too(self, monkeypatch):
        jobs = [{"id": 8, "name": "catalog.item.prod-test-destroy", "status": "failed",
                 "finished": "2026-12-14T12:00:00Z", "elapsed": 60,
                 "namespaces": ["sandbox-ghi"], "expect": "status=failed"}]
        result = self._collect(monkeypatch, jobs)
        event = next(e for e in result["recent_events"] if e["job_id"] == 8)
        assert event["namespaces"] == ["sandbox-ghi"]


# ---------------------------------------------------------------------------
# API writer — episode + resolution keyed by namespace
# ---------------------------------------------------------------------------

def _run_gap_detections(db, events):
    """Run the destroy-success writer with an empty babylon payload and a
    patched AAP cache, so only the destroy branch can produce records."""
    from unittest.mock import patch

    monkeypatch_target = patch.object(
        _shared, "_aap_cache", {"data": {"recent_events": events}, "ts": 0}, create=True
    )
    with patch.object(stargate_app._event_bus, "emit"):
        with patch("api.routers._shared._load_latest_babylon", return_value={}):
            with monkeypatch_target:
                stargate_app._record_gap_detections(db)


def _destroy_event(job_id="9001", namespaces=None, lab_code=None):
    return {
        "job_id": job_id, "type": "destroy", "outcome": "success",
        "lab_code": lab_code, "catalog_item": "catalog.item",
        "namespaces": namespaces or [],
        "name": "catalog.item.prod-test-destroy",
        "finished": "2026-12-14T12:00:00Z", "status": "successful",
    }


class TestDestroySuccessIsKeyedByNamespace:
    def test_one_pass_episode_per_namespace(self, db):
        _run_gap_detections(db, [_destroy_event(namespaces=["sandbox-abc", "sandbox-def"])])

        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "destroy-complete").all()
        assert {row.lab_code for row in rows} == {"sandbox-abc", "sandbox-def"}
        assert all(row.outcome == "pass" for row in rows)

    def test_one_resolution_record_per_namespace(self, db):
        _run_gap_detections(db, [_destroy_event(namespaces=["sandbox-abc", "sandbox-def"])])

        rows = db.query(ResolutionRecord).all()
        assert {row.lab_code for row in rows} == {"sandbox-abc", "sandbox-def"}
        assert all(row.resolution_type == "reclaimed" for row in rows)
        assert all(row.failure_class == "lifecycle_complete" for row in rows)

    def test_a_namespaced_job_does_not_also_write_the_catalog_key(self, db):
        """Double counting would inflate reclamation ground truth: the same
        teardown recorded as the namespace AND as the catalog item."""
        _run_gap_detections(db, [_destroy_event(
            namespaces=["sandbox-abc"], lab_code="RHPDS sandbox-open")])

        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "destroy-complete").all()
        assert [row.lab_code for row in rows] == ["sandbox-abc"]
        assert [row.lab_code for row in db.query(ResolutionRecord).all()] == ["sandbox-abc"]

    def test_repeated_cycles_refresh_instead_of_duplicating(self, db):
        events = [_destroy_event(namespaces=["sandbox-abc"])]
        _run_gap_detections(db, events)
        _run_gap_detections(db, events)

        assert db.query(EvaluationRecord).count() == 1
        assert db.query(ResolutionRecord).count() == 1

    def test_two_jobs_naming_the_same_namespace_are_two_observations(self, db):
        """One episode per job, not per namespace: the identity keeps job_id
        (a reused namespace legitimately has two teardowns), and the resolver
        reads the most recent resolution anyway."""
        _run_gap_detections(db, [
            _destroy_event(job_id="9001", namespaces=["sandbox-abc"]),
            _destroy_event(job_id="9002", namespaces=["sandbox-abc"]),
        ])
        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "destroy-complete").all()
        assert len(rows) == 2
        assert {row.lab_code for row in rows} == {"sandbox-abc"}
        assert db.query(ResolutionRecord).count() == 2

    def test_a_job_naming_no_namespace_falls_back_to_the_catalog_key(self, db):
        _run_gap_detections(db, [_destroy_event(
            namespaces=[], lab_code="RHPDS sandbox-open")])

        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "destroy-complete").all()
        assert [row.lab_code for row in rows] == ["RHPDS sandbox-open"]
        assert [row.lab_code for row in db.query(ResolutionRecord).all()] == ["RHPDS sandbox-open"]

    def test_the_episode_is_still_idempotent_for_a_fallback_job(self, db):
        events = [_destroy_event(namespaces=[], lab_code="RHPDS sandbox-open")]
        _run_gap_detections(db, events)
        _run_gap_detections(db, events)
        assert db.query(EvaluationRecord).count() == 1

    def test_a_job_with_neither_namespace_nor_lab_uses_the_catalog_item(self, db):
        """Pre-existing fallback order, unchanged: namespace, then lab, then
        catalog item, then "unknown"."""
        event = _destroy_event(namespaces=[], lab_code=None)
        event["catalog_item"] = "sandbox-open.lab"
        _run_gap_detections(db, [event])

        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "destroy-complete").all()
        assert [row.lab_code for row in rows] == ["sandbox-open.lab"]

    def test_a_job_with_no_identity_at_all_still_keeps_its_unknown_row(self, db):
        """Left alone on purpose: this branch used to write `lab_code="unknown"`
        for a destroy job that named nothing at all, and this change does not
        start dropping rows the ground-truth queries already see.
        """
        event = _destroy_event(namespaces=[], lab_code=None)
        event["catalog_item"] = ""
        _run_gap_detections(db, [event])

        rows = db.query(EvaluationRecord).filter(
            EvaluationRecord.stage_id == "destroy-complete").all()
        assert [row.lab_code for row in rows] == ["unknown"]
