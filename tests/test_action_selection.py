"""The queued action must be chosen by a stated rule, not by string order.

`_queue_investigation_action` used to take `sorted(candidates)[0]`. On the
2026-12-17 ledger 421 of 537 rows held both an observation and a mutation and
the alphabet decided: `inspect_` beat `restart_`, `cleanup_` beat `inspect_`.
These tests pin the replacement policy and the reasoning stored on each row.
"""

import pytest

import db.repository as repository
from db.models import InvestigationRecord, PendingAction
from engine.action_selection import (
    UNMEASURED_CONFIDENCE, is_read_only, investigation_confidence, select_action,
)
from engine.models import Remediation, RemediationMode, RemediationRisk

from tests.test_functional_alignment import investigation


def entry(action_id, risk="low", requires_approval=False):
    return Remediation(
        id=action_id, risk=RemediationRisk(risk), mode=RemediationMode.RECOMMEND_ONLY,
        scope="namespace", requires_approval=requires_approval, commands=[],
    )


def test_observation_wins_over_a_mutation_that_sorts_first():
    """`cleanup_stuck` < `inspect_pod_status`, so the old code queued the mutation."""
    selection = select_action(["cleanup_stuck", "inspect_pod_status"])

    assert selection.chosen == "inspect_pod_status"
    assert selection.ranked == ["inspect_pod_status", "cleanup_stuck"]


def test_selection_names_the_mutation_it_declined():
    selection = select_action(["cleanup_stuck", "inspect_pod_status"])

    assert "cleanup_stuck" in selection.reason
    assert "read-only preferred" in selection.reason


def test_flipping_the_policy_reverses_it_and_still_explains_itself(monkeypatch):
    monkeypatch.setattr("engine.action_selection.PREFER_READ_ONLY", False)

    selection = select_action(["cleanup_stuck", "inspect_pod_status"])

    assert selection.chosen == "cleanup_stuck"
    assert "inspect_pod_status" in selection.reason
    assert "mutation preferred" in selection.reason


def test_lowest_risk_mutation_wins_when_no_observation_exists():
    catalog = [entry("restart_pod", risk="high"), entry("restart_deployment", risk="low")]

    selection = select_action(["restart_pod", "restart_deployment"], catalog=catalog)

    assert selection.chosen == "restart_deployment"
    assert "no read-only candidate" in selection.reason


def test_action_absent_from_the_catalog_ranks_below_a_known_one():
    catalog = [entry("restart_pod", risk="critical")]

    selection = select_action(["ghost_action", "restart_pod"], catalog=catalog)

    assert selection.chosen == "restart_pod"


def test_no_approval_needed_breaks_a_risk_tie():
    catalog = [
        entry("restart_b", risk="low", requires_approval=True),
        entry("restart_a", risk="low", requires_approval=False),
    ]

    selection = select_action(["restart_b", "restart_a"], catalog=catalog)

    assert selection.chosen == "restart_a"


def test_order_of_input_does_not_change_the_result():
    candidates = ["restart_c", "inspect_b", "create_a", "check_d"]

    forward = select_action(candidates)
    backward = select_action(list(reversed(candidates)))

    assert forward == backward


def test_empty_candidate_set_selects_nothing():
    selection = select_action([])

    assert selection.chosen is None
    assert selection.ranked == []
    assert selection.reason == "no candidates"


@pytest.mark.parametrize("action_id,expected", [
    ("inspect_pod_status", True), ("check_route_manifest", True),
    ("cleanup_stuck", False), ("create_namespace", False),
    ("restart_showroom", False), ("investigate_pods_not_ready", False),
])
def test_is_read_only(action_id, expected):
    assert is_read_only(action_id) is expected


def test_confidence_comes_from_the_investigation():
    assert investigation_confidence({"verdict": "ACTIONABLE", "confidence": 0.88}) == (
        0.88, "investigation_trust")


@pytest.mark.parametrize("trust", [None, {}, {"verdict": "ACTIONABLE"},
                                   {"confidence": None}, {"confidence": "high"},
                                   {"confidence": 1.7}, {"confidence": 80}])
def test_missing_or_invalid_confidence_is_marked_unmeasured(trust):
    value, basis = investigation_confidence(trust)

    assert value == UNMEASURED_CONFIDENCE
    assert basis == "unmeasured"


def test_queued_row_records_selection_confidence_and_provenance(db):
    record = investigation(
        db, failure_class="namespace_missing, vmi_not_running",
        trust_dimensions={"verdict": "ACTIONABLE", "confidence": 0.88},
    )
    record.diagnosis_version = 2
    db.commit()

    repository._queue_investigation_action(db, record)
    action = db.query(PendingAction).filter_by(proposed_by="investigation").one()

    assert action.confidence == 0.88
    assert action.parameters["confidence_basis"] == "investigation_trust"
    assert action.source_event_id == f"investigation:{record.id}:v2"
    selection = action.parameters["action_selection"]
    assert selection["chosen"] == action.action_type
    assert selection["ranked_candidates"][0] == action.action_type
    assert selection["reason"]
    assert action.action_type in action.parameters["catalog_actions"]


def test_unmeasured_confidence_is_not_reported_as_a_measurement(db):
    record = investigation(db, failure_class="namespace_missing",
                           trust_dimensions={"verdict": "ACTIONABLE"})
    db.commit()

    repository._queue_investigation_action(db, record)
    action = db.query(PendingAction).filter_by(proposed_by="investigation").one()

    assert action.confidence == UNMEASURED_CONFIDENCE
    assert action.parameters["confidence_basis"] == "unmeasured"
