"""Knowledge is keyed on the failure, not the sandbox that failed.

Before this change a signature was `{lab_code}:{failure_class}` and `lab_code`
is an ephemeral sandbox namespace. 1,725 of 2,017 lab codes in the 2026-12
backlog were used exactly once, so an exact knowledge match could never fire
and the version-bump path could never run: every approval added another
near-duplicate keyed on a name that would never come back.
"""

from datetime import datetime, timedelta, timezone

import pytest

from db.models import InvestigationRecord, KnowledgeEntry
from engine.functional_alignment import find_knowledge, publish_reviewed_knowledge
from engine.knowledge_signature import (
    catalog_item_for,
    knowledge_signature,
    match_score,
    normalize_failure_class,
)


def investigation(db, **overrides):
    values = dict(
        job_id="knowledge-test", lab_code="sandbox-ab12c-ocp4-cluster",
        cluster="ocpv06", namespace="sandbox-ab12c-ocp4-cluster",
        failure_class="readiness_probe_failed", trigger_type="auto_anomalous",
        status="complete", analysis="Diagnosis text", root_cause="Probe timeout",
        remediation_suggestion="Raise initialDelaySeconds",
        trust_dimensions={"verdict": "ACTIONABLE", "confidence": 0.9},
        review_state="reviewed", diagnosis_version=1, fallback=False,
        created_at=datetime.now(timezone.utc),
    )
    values.update(overrides)
    row = InvestigationRecord(**values)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# The signature itself
# ---------------------------------------------------------------------------

def test_a_sandbox_key_becomes_the_catalog_item():
    assert catalog_item_for("sandbox-66lf5-ocp4-cluster") == "ocp4-cluster"
    assert knowledge_signature(
        "sandbox-66lf5-ocp4-cluster", "readiness_probe_failed",
    ) == "ocp4-cluster:readiness_probe_failed"


def test_a_non_sandbox_code_is_its_own_stable_key():
    """`showroom-soundcheck-dev` is not a sandbox namespace; it is still a
    name that recurs, so it stays the catalog half unchanged."""
    assert knowledge_signature(
        "showroom-soundcheck-dev", "showroom_not_ready",
    ) == "showroom-soundcheck-dev:showroom_not_ready"


def test_two_sandboxes_of_the_same_catalog_share_one_signature():
    first = knowledge_signature("sandbox-66lf5-ocp4-cluster", "readiness_probe_failed")
    second = knowledge_signature("sandbox-zzzzz-ocp4-cluster", "readiness_probe_failed")
    assert first == second


def test_failure_class_order_does_not_change_the_signature():
    assert normalize_failure_class("namespace_missing, vmi_not_running") == \
        "namespace_missing,vmi_not_running"
    assert knowledge_signature(
        "sandbox-1-ocp4-cluster", "namespace_missing, vmi_not_running",
    ) == knowledge_signature(
        "sandbox-2-ocp4-cluster", "vmi_not_running,namespace_missing",
    )


def test_duplicate_classes_collapse():
    assert knowledge_signature(
        "sandbox-1-ocp4-cluster", "quota_exceeded, quota_exceeded",
    ) == "ocp4-cluster:quota_exceeded"


def test_exact_match_is_one_and_partial_is_less():
    signature = knowledge_signature("sandbox-1-ocp4-cluster", "readiness_probe_failed")
    assert match_score(signature, "sandbox-2-ocp4-cluster", "readiness_probe_failed") == 1.0
    assert match_score(
        signature, "sandbox-2-ocp4-cluster", "readiness_probe_failed, pod_pending",
    ) == 0.7
    assert match_score(signature, "sandbox-2-zt-rhelbu", "quota_exceeded") == 0.0


def test_an_investigation_without_a_class_matches_nothing():
    signature = knowledge_signature("sandbox-1-ocp4-cluster", "readiness_probe_failed")
    assert match_score(signature, "sandbox-1-ocp4-cluster", "") == 0.0


# ---------------------------------------------------------------------------
# Publishing: one entry per failure class, versions instead of duplicates
# ---------------------------------------------------------------------------

def test_republishing_the_same_class_from_another_sandbox_bumps_the_version(db):
    first = investigation(db, job_id="knowledge-1")
    second = investigation(
        db, job_id="knowledge-2", lab_code="sandbox-other-ocp4-cluster",
    )

    entry_one = publish_reviewed_knowledge(db, first.id, "operator")
    entry_two = publish_reviewed_knowledge(db, second.id, "operator")

    assert entry_one.signature == entry_two.signature == "ocp4-cluster:readiness_probe_failed"
    assert entry_two.version == 2
    db.refresh(entry_one)
    assert not entry_one.active and entry_one.retired_at is not None

    active = db.query(KnowledgeEntry).filter(
        KnowledgeEntry.signature == entry_two.signature,
        KnowledgeEntry.active.is_(True),
    ).all()
    assert [e.id for e in active] == [entry_two.id]


def test_the_specific_sandbox_stays_in_provenance_and_metadata(db):
    inv = investigation(db, lab_code="sandbox-ab12c-ocp4-cluster")

    entry = publish_reviewed_knowledge(db, inv.id, "operator", notes="verified")

    assert entry.metadata_json["lab_code"] == "sandbox-ab12c-ocp4-cluster"
    assert entry.metadata_json["catalog_item"] == "ocp4-cluster"
    assert entry.metadata_json["review_notes"] == "verified"
    assert entry.provenance["investigation_id"] == inv.id


def test_find_knowledge_matches_another_sandbox_of_the_same_catalog(db):
    published = investigation(db, lab_code="sandbox-ab12c-ocp4-cluster")
    publish_reviewed_knowledge(db, published.id, "operator")

    matches = find_knowledge(db, "sandbox-newone-ocp4-cluster", "readiness_probe_failed")

    assert matches and matches[0]["score"] == 1.0
    assert matches[0]["signature"] == "ocp4-cluster:readiness_probe_failed"


def test_find_knowledge_ranks_an_exact_match_above_a_newer_partial(db):
    exact = investigation(db, job_id="knowledge-exact")
    partial = investigation(
        db, job_id="knowledge-partial",
        failure_class="readiness_probe_failed, pod_pending",
    )
    entry_exact = publish_reviewed_knowledge(db, exact.id, "operator")
    entry_partial = publish_reviewed_knowledge(db, partial.id, "operator")
    # Make the partial entry newer, which used to be enough to crowd out the
    # exact one inside matches[:3].
    entry_exact.reviewed_at = datetime.now(timezone.utc) - timedelta(days=30)
    db.commit()

    matches = find_knowledge(db, "sandbox-other-ocp4-cluster", "readiness_probe_failed")

    assert matches[0]["id"] == entry_exact.id and matches[0]["score"] == 1.0
    assert matches[1]["id"] == entry_partial.id and matches[1]["score"] == 0.7


def test_find_knowledge_returns_nothing_without_a_failure_class(db):
    inv = investigation(db)
    publish_reviewed_knowledge(db, inv.id, "operator")

    assert find_knowledge(db, "sandbox-other-ocp4-cluster", "") == []


def test_perform_review_publishes_the_catalog_signature(db):
    from engine.review_service import perform_review

    inv = investigation(db, review_state="unreviewed")

    parts = perform_review(db, inv.id, True, "looks right", "ui:user")

    entry = db.query(KnowledgeEntry).filter_by(investigation_id=inv.id).one()
    assert entry.signature == "ocp4-cluster:readiness_probe_failed"
    assert entry.version == 1
    assert any("ocp4-cluster:readiness_probe_failed v1" in part for part in parts)
