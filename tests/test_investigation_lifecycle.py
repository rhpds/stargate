"""Tests for the investigation agent's lifecycle-outcome integration.

Pins the phase-5 wiring: the query_lifecycle_outcomes tool, the
outcome-conditional TRANSIENT rule in the system prompt, dispatcher routing,
and metering of the previously-invisible tool-loop LLM calls.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from tests.conftest import TestSession, test_engine


@pytest.fixture
def seeded_db():
    """Session with lifecycle episodes the tool can query (its own factory)."""
    from db import models  # noqa: F401
    from db.database import Base
    from db.models import EvaluationRecord

    Base.metadata.create_all(bind=test_engine)
    session = TestSession()
    now = datetime.now(timezone.utc)
    records = [
        EvaluationRecord(run_id="gap-reclaim-abc123", stage_id="destroy-complete",
                         lab_code="sandbox-xyz", cluster_name="ocpv05", outcome="pass",
                         failure_class=None, message="AAP destroy job 99 for sandbox-xyz succeeded (reclamation-outcome/v1: reclaimed)",
                         evaluated_at=now - timedelta(hours=2)),
        EvaluationRecord(run_id="gap-teardown-def456", stage_id="destroy-complete",
                         lab_code="sandbox-xyz", cluster_name="ocpv05", outcome="fail",
                         failure_class="teardown_stuck",
                         message="AnarchySubject subj-1 stuck in destroying for 5.2h",
                         evaluated_at=now - timedelta(hours=1)),
        EvaluationRecord(run_id="gap-wp-789abc", stage_id="provisioning",
                         lab_code="sandbox-abc", cluster_name="babylon", outcome="fail",
                         failure_class="workshop_provision_stalled",
                         message="WorkshopProvision sandbox-abc stalled", evaluated_at=now),
    ]
    session.add_all(records)
    session.commit()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=test_engine)


def _patch_factory(monkeypatch):
    monkeypatch.setattr("db.database.get_session_factory", lambda: TestSession)


class TestLifecycleOutcomesTool:
    def test_returns_episodes_with_interpretation(self, seeded_db, monkeypatch):
        from engine.investigation_agent import tool_query_lifecycle_outcomes

        _patch_factory(monkeypatch)
        result = tool_query_lifecycle_outcomes("sandbox-xyz")
        assert "destroy-complete" in result
        assert "teardown_stuck" in result
        assert "Summary: 2 episodes — 1 pass, 1 fail" in result
        # The interpretation guidance is the point of the tool.
        assert "reclaimed" in result
        assert "not staleness" in result

    def test_no_episodes_does_not_infer_an_outcome(self, seeded_db, monkeypatch):
        from engine.investigation_agent import tool_query_lifecycle_outcomes

        _patch_factory(monkeypatch)
        result = tool_query_lifecycle_outcomes("sandbox-does-not-exist")
        assert "No lifecycle outcome episodes found" in result
        assert "do not infer" in result

    def test_finds_episodes_recorded_under_the_workshop_name(self, seeded_db, monkeypatch):
        """The join the Dec-10 investigations lacked (investigation 3380).

        Teardown episodes are recorded under the Babylon workshop name
        (ZT-ANS-BU-LAB-DEVELOPER-CNV), not the sandbox namespace. The tool
        must resolve the namespace through lab_placements or it reports
        "no outcome recorded" for teardowns that were observed.
        """
        from db.models import EvaluationRecord, LabPlacement
        from engine.investigation_agent import tool_query_lifecycle_outcomes

        session = TestSession()
        session.add(LabPlacement(
            namespace="sandbox-g5bfg-zt-ansiblebu",
            lab_code="ZT-ANS-BU-LAB-DEVELOPER-CNV",
            first_seen_at=datetime.now(timezone.utc) - timedelta(days=3),
            last_seen_at=datetime.now(timezone.utc) - timedelta(days=2),
        ))
        session.add(EvaluationRecord(
            run_id="gap-teardown-3380fix", stage_id="destroy-complete",
            lab_code="ZT-ANS-BU-LAB-DEVELOPER-CNV", cluster_name="ocpv08",
            outcome="pass", failure_class=None,
            message="destroy complete (reclamation-outcome/v1: reclaimed)",
            evaluated_at=datetime.now(timezone.utc) - timedelta(hours=3),
        ))
        session.commit()
        session.close()

        _patch_factory(monkeypatch)
        result = tool_query_lifecycle_outcomes("sandbox-g5bfg-zt-ansiblebu")
        # The episode seeded under the workshop name is now visible.
        assert "Lifecycle outcome episodes" in result
        assert "ZT-ANS-BU-LAB-DEVELOPER-CNV" in result
        assert "class-level" in result
        assert "may conflate sibling sandboxes" in result

    def test_instance_workshop_id_is_labelled_precise(self, seeded_db, monkeypatch):
        from db.models import EvaluationRecord, LabPlacement
        from engine.investigation_agent import tool_query_lifecycle_outcomes

        session = TestSession()
        session.add(LabPlacement(
            namespace="sandbox-6mzbj-ocp4-cluster",
            lab_code="LB2144",
            first_seen_at=datetime.now(timezone.utc) - timedelta(days=3),
            last_seen_at=datetime.now(timezone.utc) - timedelta(days=2),
        ))
        session.add(EvaluationRecord(
            run_id="gap-teardown-lb2144", stage_id="destroy-complete",
            lab_code="LB2144", cluster_name="ocpv01",
            outcome="pass", failure_class=None,
            message="destroy complete (reclamation-outcome/v1: reclaimed)",
            evaluated_at=datetime.now(timezone.utc) - timedelta(hours=3),
        ))
        session.commit()
        session.close()

        _patch_factory(monkeypatch)
        result = tool_query_lifecycle_outcomes("sandbox-6mzbj-ocp4-cluster")
        assert "[instance]" in result

    def test_db_error_returns_error_string(self, monkeypatch):
        from engine.investigation_agent import tool_query_lifecycle_outcomes

        def boom():
            raise RuntimeError("db down")

        monkeypatch.setattr("db.database.get_session_factory", boom)
        result = tool_query_lifecycle_outcomes("anywhere")
        assert result.startswith("ERROR querying lifecycle outcomes")

    def test_dispatcher_routes_the_tool(self):
        from engine.investigation_agent import _dispatch_tool

        result = _dispatch_tool("query_lifecycle_outcomes", {"namespace": "x"}, "c", "")
        assert not result.startswith("Unknown tool")

    def test_tool_is_registered_with_guidance(self):
        from engine.investigation_agent import TOOLS

        tool = next(t for t in TOOLS if t["function"]["name"] == "query_lifecycle_outcomes")
        assert "deleted namespace" in tool["function"]["description"]


class TestTransientRuleContract:
    def test_system_prompt_is_outcome_conditional(self):
        """Absence of a namespace is not evidence that teardown succeeded.

        Verdict rule v1 told the agent to answer TRANSIENT for a vanished
        namespace with no lifecycle outcome. Measured 2026-12-18: `namespace_missing`
        accumulated 253 TRANSIENT verdicts against 60 ACTIONABLE, those verdicts
        then closed the gate on the class ("learned: namespace_missing ...
        TRANSIENT in 3/5" was 2,700 of 2,728 decisions), and on the same day 61%
        of production destroy jobs failed — a vanished namespace is exactly what
        a failed destroy leaves behind.
        """
        from engine.investigation_agent import AGENT_SYSTEM_PROMPT

        assert "query_lifecycle_outcomes" in AGENT_SYSTEM_PROMPT
        assert "FAIL destroy-complete episode" in AGENT_SYSTEM_PROMPT
        assert "is itself the finding" in AGENT_SYSTEM_PROMPT
        # The safety floor is now positive evidence, not merely a prohibition.
        assert "A missing namespace is NOT evidence that teardown succeeded" in AGENT_SYSTEM_PROMPT
        assert "Answer UNKNOWN" in AGENT_SYSTEM_PROMPT
        # TRANSIENT requires a PASS episode; ACTIONABLE follows a FAIL episode.
        assert "the verdict must be TRANSIENT" in AGENT_SYSTEM_PROMPT
        assert "the verdict is ACTIONABLE" in AGENT_SYSTEM_PROMPT


class TestToolCallMetering:
    def test_tool_loop_calls_are_metered(self, db, monkeypatch):
        """The tool-loop LLM calls were invisible to llm_metrics despite
        being the bulk of agent spend; they must now be recorded."""
        from db.models import LLMMetric
        from engine import investigation_agent

        fake_response = MagicMock()
        fake_response.read.return_value = __import__("json").dumps({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        }).encode()
        fake_response.__enter__ = lambda s: s
        fake_response.__exit__ = MagicMock(return_value=False)

        with patch("urllib.request.urlopen", return_value=fake_response), \
             patch("api.llm.LLM_URL", "http://fake"), \
             patch("api.llm.LLM_API_KEY", "k"):
            result = investigation_agent._call_llm_with_tools(
                messages=[{"role": "user", "content": "x"}],
                tools=[],
                model="claude-sonnet-4-6",
                db=db,
            )
        assert result["success"] is True
        metric = db.query(LLMMetric).filter(
            LLMMetric.endpoint == "agent-investigation-tools").one()
        assert metric.model == "claude-sonnet-4-6"
        assert metric.success is True
        assert metric.total_tokens == 120

    def test_failed_tool_call_is_metered_with_error(self, db, monkeypatch):
        from db.models import LLMMetric
        from engine import investigation_agent

        with patch("urllib.request.urlopen", side_effect=TimeoutError("boom")), \
             patch("api.llm.LLM_URL", "http://fake"), \
             patch("api.llm.LLM_API_KEY", "k"):
            result = investigation_agent._call_llm_with_tools(
                messages=[], tools=[], db=db)
        assert result["success"] is False
        metric = db.query(LLMMetric).filter(
            LLMMetric.endpoint == "agent-investigation-tools").one()
        assert metric.success is False
        assert metric.error_type == "tool_call_error"


class TestAdjudicationLifecycleClause:
    def test_blind_reviewer_contract_distinguishes_failed_teardowns(self):
        """The adjudication prompt must not dismiss residual resources after a
        FAILED destroy as 'deleted resources' — that is the active fault."""
        from engine.adjudication import _CONTRACT

        assert "destroy FAILED" in _CONTRACT
        assert "resource_leak_pv" in _CONTRACT
        assert "the deletion did not succeed" in _CONTRACT


class TestAutoResolveOutcomes:
    """Namespace disappearance must not resolve an incident when the
    reclamation itself failed (phase 5.2)."""

    def _pending(self, db, ns):
        from db.models import PendingAction
        from datetime import datetime, timezone

        action = PendingAction(
            action_type="deepfield_probe_failure", target=ns,
            proposed_by="deepfield",
            parameters={"failure_class": "probe_failure", "cluster": "c"},
            confidence=0.9, status="pending",
            proposed_at=datetime.now(timezone.utc),
        )
        db.add(action)
        db.commit()
        return action

    def _stale_eval(self, db, ns, hours_old=120):
        from datetime import datetime, timedelta, timezone
        from db.models import EvaluationRecord

        db.add(EvaluationRecord(
            run_id=f"scan-{ns}", stage_id="cluster-health", lab_code=ns,
            cluster_name="c", outcome="fail", failure_class="probe_failure",
            message="old failure", evaluated_at=datetime.now(timezone.utc) - timedelta(hours=hours_old),
        ))
        db.commit()

    def test_failed_reclamation_blocks_auto_resolve(self, db):
        from datetime import datetime, timedelta, timezone
        from db.models import EvaluationRecord
        from api.app import _auto_resolve_incidents

        ns = "sandbox-failed-teardown"
        action = self._pending(db, ns)
        self._stale_eval(db, ns)
        db.add(EvaluationRecord(
            run_id="gap-teardown-x1", stage_id="destroy-complete", lab_code=ns,
            cluster_name="c", outcome="fail", failure_class="teardown_stuck",
            message="AnarchySubject subj stuck in destroying for 6h",
            evaluated_at=datetime.now(timezone.utc) - timedelta(hours=3),
        ))
        db.commit()

        _auto_resolve_incidents(db)

        db.refresh(action)
        assert action.status == "pending", (
            "a namespace gone with a FAILED destroy must keep the incident open — "
            "the failed reclamation is the finding"
        )

    def test_reclaimed_namespace_still_auto_resolves(self, db):
        from datetime import datetime, timedelta, timezone
        from db.models import EvaluationRecord
        from api.app import _auto_resolve_incidents

        ns = "sandbox-reclaimed"
        action = self._pending(db, ns)
        self._stale_eval(db, ns)
        db.add(EvaluationRecord(
            run_id="gap-reclaim-x2", stage_id="destroy-complete", lab_code=ns,
            cluster_name="c", outcome="pass", failure_class=None,
            message="AAP destroy job 7 succeeded (reclamation-outcome/v1: reclaimed)",
            evaluated_at=datetime.now(timezone.utc) - timedelta(hours=3),
        ))
        db.commit()

        _auto_resolve_incidents(db)

        db.refresh(action)
        assert action.status == "auto_resolved", (
            "a namespace gone with a successful reclamation is genuinely recycled"
        )

    def test_no_reclamation_record_still_auto_resolves(self, db):
        from api.app import _auto_resolve_incidents

        ns = "sandbox-plain-gone"
        action = self._pending(db, ns)
        self._stale_eval(db, ns)

        _auto_resolve_incidents(db)

        db.refresh(action)
        assert action.status == "auto_resolved"


class TestReclamationArtifactsTool:
    """list_reclamation_artifacts: the left-over-artifact enumeration."""

    def _patch_tools(self, monkeypatch, ns_output, pv_items, placement="placement gone"):
        from engine import investigation_agent as agent
        pv_json = json.dumps({"items": pv_items})
        monkeypatch.setattr(agent, "tool_oc_read", lambda cmd, cluster, kc: (
            ns_output if "namespace" in cmd else pv_json))
        monkeypatch.setattr(agent, "tool_get_sandbox_placement", lambda ns: placement)

        def fake_outcomes(ns, days=14):
            return f"Lifecycle outcome episodes for {ns}:\nSummary: 2 episodes — 0 pass, 2 fail"

        monkeypatch.setattr(agent, "tool_query_lifecycle_outcomes", fake_outcomes)

    def test_enumerates_leaked_pvs_and_lingering_namespace(self, monkeypatch):
        from engine import investigation_agent as agent
        self._patch_tools(
            monkeypatch,
            ns_output="namespace/sandbox-leaky",
            pv_items=[
                {"metadata": {"name": "pv-1"}, "spec": {"claimRef": {"namespace": "sandbox-leaky"},
                                                        "capacity": {"storage": "10Gi"}},
                 "status": {"phase": "Released"}},
                {"metadata": {"name": "pv-other"}, "spec": {"claimRef": {"namespace": "other-ns"}},
                 "status": {"phase": "Bound"}},
            ],
        )
        result = agent.tool_list_reclamation_artifacts("sandbox-leaky", "ocpv05", "/kc")
        assert "EXISTS (teardown incomplete)" in result
        assert "pv-1" in result and "Released" in result and "10Gi" in result
        assert "pv-other" not in result
        assert "reclaim pv pv-1" in result
        assert "final namespace cleanup" in result
        assert "Summary: 2 episodes" in result

    def test_fully_reclaimed_workload_reports_no_targets(self, monkeypatch):
        from engine import investigation_agent as agent
        self._patch_tools(
            monkeypatch,
            ns_output=f'Error from server (NotFound): namespaces "sandbox-clean" not found',
            pv_items=[],
        )
        result = agent.tool_list_reclamation_artifacts("sandbox-clean", "ocpv05", "/kc")
        assert "gone" in result
        assert "leaked PVs: none found" in result
        assert "none — workload appears fully reclaimed" in result

    def test_tool_is_registered_and_dispatched(self):
        from engine.investigation_agent import TOOLS, _dispatch_tool
        names = {t["function"]["name"] for t in TOOLS}
        assert "list_reclamation_artifacts" in names
        result = _dispatch_tool("list_reclamation_artifacts", {"namespace": "x"}, "c", "")
        assert not result.startswith("Unknown tool")
