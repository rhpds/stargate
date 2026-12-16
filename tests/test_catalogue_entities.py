"""Catalogue entity health — the join, the thresholds, and the honesty lines.

The endpoint reads ``mv_lab_eval_summary`` (a 24 h rolling window rebuilt every
60 s) and resolves entities in Python from ``lab_mappings``. These tests seed
both tables directly, which is why the regex work lives outside SQL: the same
contract can be exercised on SQLite.

Behaviour is exercised by calling the handler directly. The application's
summary refresh loop starts with the app and replaces these tables from
``evaluations`` on its first cycle, so going through the HTTP client after
seeding a summary table would race that loop. ``TestMounting`` covers the route
itself.
"""

from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def clear_mapping_cache():
    """The sid map is process-cached; a seeded test must not inherit a stale one."""
    from api.routers.dashboard.catalogue import reset_mapping_cache

    reset_mapping_cache()
    yield
    reset_mapping_cache()


def _mapping(db, sid, slug, lab_code=None):
    from db.models import LabMapping

    db.add(LabMapping(
        lab_code=lab_code or f"guid:{sid}",
        ci_slug=slug,
        namespace_pattern=f"sandbox-{sid}-*",
    ))
    db.commit()


def _row(db, lab_code, cluster="ocpv08", total=10, passed=None, failed=0, warned=0,
         top_failure_class=None, last_evaluated_at=None, updated_at=None):
    from db.models import MVLabEvalSummary

    if passed is None:
        passed = total - failed - warned
    db.add(MVLabEvalSummary(
        lab_code=lab_code,
        cluster_name=cluster,
        total_evals=total,
        passed=passed,
        failed=failed,
        warned=warned,
        top_failure_class=top_failure_class,
        health_rate=round((passed + warned) / total * 100, 1) if total else 0.0,
        last_evaluated_at=last_evaluated_at or NOW,
        updated_at=updated_at or NOW,
    ))
    db.commit()


def _get(db, **params):
    from api.routers.dashboard.catalogue import dashboard_catalogue_entities

    arguments = {"limit": 50, "status": None, "program": None, "include_unmapped": True}
    arguments.update(params)
    return dashboard_catalogue_entities(db=db, **arguments)


class TestIdentity:
    def test_deployment_stage_is_dropped_and_clusters_fold_into_one_entity(self, db):
        _mapping(db, "gl552", "zt-ansiblebu.zt-ans-bu-rhel.prod")
        _row(db, "sandbox-gl552-zt-ansiblebu", cluster="ocpv08", total=100, failed=2)
        _row(db, "sandbox-gl552-zt-ansiblebu", cluster="ocpv03", total=50, failed=0)

        entities = _get(db)["entities"]

        assert len(entities) == 1
        entity = entities[0]
        assert entity["entity"] == "zt-ansiblebu.zt-ans-bu-rhel"
        assert entity["program"] == "zt-ansiblebu"
        assert entity["item"] == "zt-ans-bu-rhel"
        assert entity["source"] == "mapping"
        assert entity["sid"] == "gl552"
        assert entity["evaluations"] == 150
        assert entity["failed"] == 2
        assert entity["clusters"] == ["ocpv03", "ocpv08"]
        assert entity["lab_codes"] == 1

    def test_each_attribution_route_is_labelled(self, db):
        _mapping(db, "gl552", "published.ai-driven-aap.prod")
        # A lab code is trusted as a slug only when the catalogue knows it.
        _mapping(db, "zzzzz", "published.ocp4-first-look.prod")

        _row(db, "sandbox-gl552-zt-ansiblebu", cluster="ocpv08")
        _row(db, "sandbox-5bz2j-ocp4-cluster", cluster="ocpv02")
        _row(db, "published.ocp4-first-look.prod", cluster="ocpv09")
        _row(db, "LB2142", cluster="ocpv04")
        _row(db, "gpt-oss-120b", cluster="ocpv05")

        sources = {row["entity"]: row["source"]
                   for row in _get(db, include_infrastructure=True)["entities"]}

        assert sources == {
            "published.ai-driven-aap": "mapping",
            "ocp4-cluster": "suffix",
            "published.ocp4-first-look": "slug",
            "LB2142": "unmapped",
            "gpt-oss-120b": "infrastructure",
        }

    def test_a_model_id_is_not_a_catalogue_slug(self, db):
        # StarGate's provider probes record the model id as the lab code. It is
        # dotted, so shape alone cannot tell it from a catalogue slug.
        _mapping(db, "zzzzz", "published.ocp4-first-look.prod")
        _row(db, "us.anthropic.claude-sonnet-4-6", total=25, failed=25)
        _row(db, "published.ocp4-first-look.prod", total=1000, failed=0)

        body = _get(db)

        assert [row["entity"] for row in body["entities"]] == ["published.ocp4-first-look"]
        assert body["coverage"]["lab_codes_infrastructure"] == 1
        assert body["coverage"]["lab_codes_slug"] == 1

    def test_infrastructure_is_reported_but_not_ranked_by_default(self, db):
        # A 25-evaluation LLM probe that fails every time is the most broken
        # row in the window and has no business leading a catalogue page.
        _mapping(db, "zzzzz", "published.ocp4-first-look.prod")
        _row(db, "gpt-oss-120b", total=25, failed=25)
        _row(db, "published.ocp4-first-look.prod", total=1000, failed=30)

        body = _get(db)

        assert [row["entity"] for row in body["entities"]] == ["published.ocp4-first-look"]
        assert body["coverage"]["lab_codes_infrastructure"] == 1
        assert body["coverage"]["evaluations_infrastructure"] == 25
        assert body["summary"]["evaluations"] == 1000

        with_infrastructure = _get(db, include_infrastructure=True)
        assert len(with_infrastructure["entities"]) == 2
        # The summary stays catalogue-scoped even when the page is not, and the
        # infrastructure line keeps the two reconcilable.
        assert with_infrastructure["summary"]["entities"] == 1
        assert with_infrastructure["summary"]["evaluations"] == 1000
        assert with_infrastructure["summary"]["failed"] == 30
        assert with_infrastructure["summary"]["infrastructure"] == {
            "entities": 1, "evaluations": 25, "failed": 25,
        }
        assert with_infrastructure["coverage"]["evaluations"] == 1025

    def test_unrendered_jinja_and_duration_slugs_never_become_entities(self, db):
        # These values are in production `lab_mappings`: 22,531 `{{ config }}`
        # rows and a handful of boolean/duration strings. A wildcard row also
        # has no sid to key on, so it must not resolve anything.
        _mapping(db, "aaaaa", "{{ config }}")
        _mapping(db, "bbbbb", "true")
        _mapping(db, "ccccc", "6d23h")
        _row(db, "sandbox-aaaaa-ocp4-cluster")
        _row(db, "sandbox-bbbbb-zt-rhelbu")
        _row(db, "sandbox-ccccc-zt-ansiblebu")

        body = _get(db)

        names = {row["entity"] for row in body["entities"]}
        assert names == {"ocp4-cluster", "zt-rhelbu", "zt-ansiblebu"}
        assert all("{" not in name for name in names)
        assert all(row["source"] == "suffix" for row in body["entities"])

    def test_conflicting_mappings_for_one_sid_are_reported_not_hidden(self, db):
        _mapping(db, "gl552", "alpha.item.prod")
        _mapping(db, "gl552", "zulu.item.prod", lab_code="guid:other")
        _row(db, "sandbox-gl552-zt-ansiblebu")

        body = _get(db)

        assert body["coverage"]["mapping_collisions"] == 1
        # Stable winner, so repeated calls agree with each other.
        assert body["entities"][0]["entity"] == "alpha.item"

    def test_top_failure_class_is_weighted_by_that_lab_s_failures(self, db):
        _mapping(db, "gl552", "published.x.prod")
        _row(db, "sandbox-gl552-a", cluster="c1", total=10, failed=9,
             top_failure_class="pods_not_ready")
        _row(db, "sandbox-gl552-a", cluster="c2", total=10, failed=1,
             top_failure_class="showroom_not_ready")

        assert _get(db)["entities"][0]["top_failure_class"] == "pods_not_ready"


class TestStatus:
    def test_error_rate_gate_warning_and_success(self, db):
        _row(db, "sandbox-aaaaa-broken", total=100, failed=10)
        _row(db, "sandbox-bbbbb-bruised", total=100, failed=9)
        _row(db, "sandbox-ccccc-healthy", total=100, failed=0)

        body = _get(db)
        by_name = {row["entity"]: row for row in body["entities"]}

        assert body["error_rate"] == 0.1
        # Exactly at the threshold is an error, not a warning.
        assert by_name["broken"]["status"] == "error"
        assert by_name["bruised"]["status"] == "warning"
        assert by_name["healthy"]["status"] == "success"
        assert body["summary"]["error"] == 1
        assert body["summary"]["warning"] == 1
        assert body["summary"]["success"] == 1

    def test_error_rate_is_configurable(self, db, monkeypatch):
        monkeypatch.setenv("STARGATE_CATALOGUE_ERROR_RATE", "0.5")
        _row(db, "sandbox-aaaaa-broken", total=100, failed=10)

        body = _get(db)

        assert body["error_rate"] == 0.5
        assert body["entities"][0]["status"] == "warning"

    def test_a_percentage_shaped_threshold_falls_back_to_the_default(self, db, monkeypatch):
        # 10 would be read as 1000%; a fraction is the documented unit.
        monkeypatch.setenv("STARGATE_CATALOGUE_ERROR_RATE", "10")
        _row(db, "sandbox-aaaaa-broken", total=100, failed=10)

        assert _get(db)["error_rate"] == 0.1

    def test_warning_is_not_a_failure_but_the_entity_is_flagged(self, db):
        _row(db, "sandbox-aaaaa-bruised", total=100, failed=1, warned=10)

        entity = _get(db)["entities"][0]

        assert entity["status"] == "warning"
        # Health keeps the rest of the app's convention: warned is not failed.
        assert entity["health_rate"] == 99.0
        assert entity["failure_rate"] == 1.0


class TestCoverage:
    def test_mapped_named_only_and_infrastructure_are_counted_separately(self, db):
        _mapping(db, "gl552", "published.ai-driven-aap.prod")
        _row(db, "sandbox-gl552-zt-ansiblebu", total=100)
        _row(db, "sandbox-xxxxx-ocp4-cluster", total=50)
        _row(db, "babylon-prod", total=10)

        body = _get(db)
        coverage = body["coverage"]

        assert coverage["lab_codes"] == 3
        assert coverage["lab_codes_mapped"] == 1
        assert coverage["lab_codes_named_only"] == 1
        assert coverage["lab_codes_infrastructure"] == 1
        assert coverage["lab_codes_unmapped"] == 0
        # Infrastructure is outside the catalogue universe, in both directions.
        assert coverage["evaluations"] == 160
        assert coverage["evaluations_catalogue"] == 150
        assert coverage["evaluations_mapped_pct"] == 66.7
        assert coverage["evaluations_resolved_pct"] == 100.0
        assert body["summary"]["evaluations"] == 150
        assert coverage["mapping_sids"] == 1

    def test_uncatalogueable_lab_code_is_unmapped_not_infrastructure(self, db):
        # LB2142 is a registered lab code: a catalogue item whose namespace we
        # could not resolve. It must stay visible, labelled honestly.
        _mapping(db, "gl552", "published.ai-driven-aap.prod")
        _row(db, "LB2142", total=63, failed=58)

        body = _get(db)

        assert body["entities"][0]["source"] == "unmapped"
        assert body["entities"][0]["status"] == "error"
        assert body["coverage"]["lab_codes_unmapped"] == 1
        assert body["coverage"]["lab_codes_infrastructure"] == 0

    def test_mapping_scan_happens_once_per_ttl(self, db):
        _mapping(db, "gl552", "published.ai-driven-aap.prod")
        _row(db, "sandbox-gl552-zt-ansiblebu")

        first = _get(db)["coverage"]
        second = _get(db)["coverage"]

        assert first["mapping_cache"] == "miss"
        assert second["mapping_cache"] == "hit"
        assert second["mapping_rows_scanned"] == first["mapping_rows_scanned"] >= 1

    def test_unmapped_entities_can_be_excluded_without_changing_totals(self, db):
        _row(db, "LB2142", total=10)
        _row(db, "sandbox-xxxxx-ocp4-cluster", total=5)

        body = _get(db, include_unmapped=False)

        assert body["summary"]["entities"] == 2
        assert body["returned"] == 1
        assert body["entities"][0]["source"] == "suffix"


class TestPage:
    def test_worst_entity_leads_regardless_of_volume(self, db):
        _row(db, "sandbox-aaaaa-busy-good", total=1000, failed=0)
        _row(db, "sandbox-bbbbb-quiet-bad", total=10, failed=10)

        entities = _get(db)["entities"]

        assert [row["entity"] for row in entities] == ["quiet-bad", "busy-good"]

    def test_filtering_is_presentation_only(self, db):
        _row(db, "sandbox-aaaaa-broken", total=10, failed=10)
        _row(db, "sandbox-bbbbb-healthy", total=10, failed=0)

        body = _get(db, status="error")

        assert body["summary"]["entities"] == 2
        assert body["returned"] == 1
        assert body["entities"][0]["status"] == "error"

    def test_limit_truncates_the_page_not_the_summary(self, db):
        for suffix, sid in (("ocp4-cluster", "aaaaa"), ("zt-rhelbu", "bbbbb"),
                            ("zt-ansiblebu", "ccccc")):
            _row(db, f"sandbox-{sid}-{suffix}")

        body = _get(db, limit=2)

        assert body["summary"]["entities"] == 3
        assert body["matched"] == 3
        assert body["returned"] == 2
        assert body["truncated"] is True

    def test_fresh_summary_is_not_stale(self, db):
        _row(db, "sandbox-xxxxx-ocp4-cluster", updated_at=NOW)

        body = _get(db)

        assert body["stale"] is False
        assert body["as_of"] is not None
        assert body["window_hours"] == 24

    def test_stale_summary_is_flagged_because_the_numbers_would_lie(self, db):
        _row(db, "sandbox-xxxxx-ocp4-cluster", updated_at=NOW - timedelta(hours=3))

        body = _get(db)

        assert body["stale"] is True
        assert body["age_seconds"] > body["stale_after_seconds"]

    def test_empty_window_is_stale_not_healthy(self, db):
        body = _get(db)

        assert body["entities"] == []
        assert body["summary"] == {
            "entities": 0, "evaluations": 0, "passed": 0, "failed": 0, "warned": 0,
            "health_rate": 0.0, "success": 0, "warning": 0, "error": 0,
            "infrastructure": {"entities": 0, "evaluations": 0, "failed": 0},
        }
        assert body["as_of"] is None
        assert body["stale"] is True


class TestMounting:
    def test_route_is_served_and_validates_the_status_filter(self, client):
        response = client.get("/dashboard/catalogue-entities")

        assert response.status_code == 200
        body = response.json()
        assert "entities" in body and "coverage" in body

        rejected = client.get("/dashboard/catalogue-entities", params={"status": "melted"})
        assert rejected.status_code == 422
