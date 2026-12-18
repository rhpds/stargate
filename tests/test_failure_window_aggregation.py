"""Failure windows wider than a week — aggregation, not row hydration.

The overview and concentration views used to hydrate every matching
``EvaluationRecord`` and count in Python, so a 90-day window pulled ~251k
ORM objects per request on endpoints the dashboard polls every 30s
(measured 2026-12-16: 11.7s at 7d, 13.8s at 90d). They aggregate in SQL
now. These tests pin that the numbers did not change in the process:

- the window still cuts by ``evaluated_at``
- ``WARNING_CLASSES`` are still excluded from the failure panel
- ``total_failures`` still equals the sum of what is shown
- catalog channel normalization still merges RHPDS x / x.prod
"""

from datetime import datetime, timedelta, timezone

NOW = datetime.now(timezone.utc)


def _seed_eval(db, run_id, outcome, failure_class, days_ago=1, lab_code=None):
    from db.models import EvaluationRecord
    db.add(EvaluationRecord(
        run_id=run_id, stage_id="s", outcome=outcome,
        failure_class=failure_class,
        evaluated_at=NOW - timedelta(days=days_ago),
        lab_code=lab_code,
    ))
    db.commit()


def _overview(client, since_minutes):
    resp = client.get("/dashboard/overview",
                      params={"since_minutes": since_minutes})
    assert resp.status_code == 200, resp.text
    return resp.json()["errors"]


def test_overview_window_cuts_by_evaluated_at(db, client):
    _seed_eval(db, "r-recent", "fail", "pods_not_ready", days_ago=0.5)
    _seed_eval(db, "r-old", "fail", "showroom_not_ready", days_ago=39)

    recent = _overview(client, 60 * 24)          # 24h
    assert recent["failure_classes"].get("pods_not_ready") == 1
    assert "showroom_not_ready" not in recent["failure_classes"]

    wide = _overview(client, 60 * 24 * 40)       # 40d
    assert wide["failure_classes"]["pods_not_ready"] == 1
    assert wide["failure_classes"]["showroom_not_ready"] == 1


def test_overview_counts_every_row_in_window(db, client):
    for i in range(5):
        _seed_eval(db, "r-%d" % i, "fail", "service_has_no_endpoints", days_ago=2)
    _seed_eval(db, "r-pass", "pass", None, days_ago=2)

    errors = _overview(client, 60 * 24 * 90)
    assert errors["failure_classes"]["service_has_no_endpoints"] == 5
    # total is the sum of what the panel shows — a passing evaluation is not
    # a failure and must not inflate it.
    assert errors["total_failures"] == sum(errors["failure_classes"].values())
    assert errors["total_failures"] == 5


def test_overview_excludes_warning_classes(db, client):
    _seed_eval(db, "r-warn", "fail", "guest_agent_not_connected", days_ago=1)
    _seed_eval(db, "r-real", "fail", "namespace_missing", days_ago=1)

    errors = _overview(client, 60 * 24 * 90)
    assert "guest_agent_not_connected" not in errors["failure_classes"]
    assert errors["failure_classes"]["namespace_missing"] == 1
    assert errors["total_failures"] == 1


def test_overview_nulls_are_unclassified(db, client):
    _seed_eval(db, "r-null", "fail", None, days_ago=1)

    errors = _overview(client, 60 * 24 * 90)
    assert errors["failure_classes"]["unclassified"] == 1


def test_concentration_window_and_totals(db):
    from engine.concentration import failure_concentration

    for i in range(3):
        _seed_eval(db, "c-a-%d" % i, "fail", "pods_not_ready", days_ago=2,
                   lab_code="sandbox-aaaaa-zt-ansiblebu")
    _seed_eval(db, "c-b", "fail", "pods_not_ready", days_ago=40,
               lab_code="sandbox-bbbbb-ocp4-cluster")

    wide = failure_concentration(db, days=90)
    assert wide["total_failures"] == 4
    assert wide["distinct_lab_codes"] == 2

    narrow = failure_concentration(db, days=7)
    assert narrow["total_failures"] == 3
    assert narrow["distinct_lab_codes"] == 1
    assert narrow["entries"][0]["lab_code"] == "sandbox-aaaaa-zt-ansiblebu"


def test_concentration_keeps_lab_vs_platform_split(db):
    from engine.concentration import failure_concentration

    _seed_eval(db, "s-lab", "fail", "pods_not_ready", days_ago=1,
               lab_code="sandbox-aaaaa-zt-ansiblebu")
    _seed_eval(db, "s-plat", "fail", "pods_not_ready", days_ago=1,
               lab_code="openshift-storage")

    result = failure_concentration(db, days=30)
    assert result["total_failures"] == 2
    assert result["split"]["lab_pct"] == 50.0
    assert result["split"]["platform_pct"] == 50.0


def test_provision_concentration_merges_channels(db):
    from db.models import SourceEvent
    from engine.concentration import provision_concentration

    for idx, item in enumerate(["RHPDS demo.prod", "RHPDS demo.dev", "other"]):
        db.add(SourceEvent(
            source_system="aap", source_instance="prod0",
            source_event_id="j-%d" % idx, outcome="success",
            evidence_hash="h-%d" % idx, normalized_error="",
            catalog_item=item, first_seen_at=NOW - timedelta(days=1),
            occurred_at=NOW - timedelta(days=1),
            last_seen_at=NOW - timedelta(days=1),
        ))
    db.commit()

    result = provision_concentration(db, days=90)
    assert result["total_provisions"] == 3
    # 'RHPDS demo.prod' and 'RHPDS demo.dev' are one catalog item.
    assert result["distinct_items"] == 2
    assert result["entries"][0]["catalog_item"] == "demo"
    assert result["entries"][0]["jobs"] == 2
