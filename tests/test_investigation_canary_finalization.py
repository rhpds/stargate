"""The usage canary must obey the same finalisation contract as every other path.

Production evidence (2026-12-14, 14-day window): of 160 investigations in the
`STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT` cohort, 135 (84%) were stored as
`status='complete'` with no verdict and an analysis averaging 346 characters —
progress narration such as "Let me gather more evidence before concluding — I
need to check the AnarchySubject state on the hub cluster". The canary's
early-return accepted any non-empty text as the report and hard-coded
`evidence_sufficient: True`, so the `analysis_is_incomplete` guard that both
other finalisation paths apply was never reached. The adjudicator then reviewed
the narration and returned "supported", paying reviewers to agree with a
sentence that contains no diagnosis.

These tests pin the contract for the canary answer: a narration is re-asked
once, and a narration that survives the retry is an error — never a complete
diagnosis. They also pin that the guard is shared, so a fourth finalisation
path cannot reintroduce the same hole.
"""

import pytest

# Verbatim from production rows 3410, 3350 and 3294.
CANARY_NON_ANSWER = (
    "Let me gather more evidence before concluding — I need to check the "
    "AnarchySubject state on the hub cluster, the lab config, and recent changes."
)
CANARY_NON_ANSWER_2 = (
    "I need more data before concluding. Let me check the init container logs, "
    "AgnosticV config, and recent changes."
)

REPORT = (
    "### 1. Diagnosis\n\nThe lab destroy job failed.\n\n"
    "### 2. Root Cause\n\nAAP job 8123 timed out on the AnarchySubject finalizer.\n\n"
    "### 3. Remediation Strategy\n\nRe-run the destroy from the Sandbox API.\n\n"
    "### 6. Verdict\n\n> **ACTIONABLE**\n\n### 7. Confidence\n\n86\n"
)


def _tool_call_response():
    return {
        "success": True,
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "oc_read", "arguments": '{"cmd": "oc get ns"}'},
                }
            ],
        },
        "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost_estimate": 0.001},
    }


class TestCanaryFinalization:
    def _run(self, monkeypatch, canary_text, retry_text=None, canary_success=True):
        import api.llm
        import engine.investigation_agent as agent

        monkeypatch.setenv("STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT", "100")
        monkeypatch.setattr(api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions")
        monkeypatch.setattr(agent, "_call_llm_with_tools", lambda **kwargs: _tool_call_response())
        monkeypatch.setattr(agent, "_dispatch_tool", lambda *a, **k: "namespace terminating")
        monkeypatch.setattr(agent, "_evidence_sufficient", lambda failure_class, calls: True)

        calls = []

        def _call_llm(endpoint="", **kwargs):
            calls.append(endpoint)
            if endpoint == "agent-investigation-final-canary":
                return {
                    "success": canary_success,
                    "content": canary_text,
                    "error": None if canary_success else "HTTP Error 502: Bad Gateway",
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost_estimate": 0.01},
                }
            if endpoint == "agent-investigation-final-retry":
                if retry_text is None:
                    raise AssertionError("retry must not run for a complete report")
                return {
                    "success": True,
                    "content": retry_text,
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost_estimate": 0.02},
                }
            raise AssertionError(f"unexpected endpoint {endpoint}")

        monkeypatch.setattr(api.llm, "call_llm", _call_llm)
        result = agent._run_investigation(
            namespace="sandbox-tp7px-ocp4-cluster",
            cluster="ocpvdev01",
            failure_class="destroy_failed",
            initial_evidence="Failure class: destroy_failed",
            db=None,
        )
        return result, calls

    def test_canary_non_answer_is_retried_into_a_report(self, monkeypatch):
        result, calls = self._run(monkeypatch, CANARY_NON_ANSWER, REPORT)

        assert calls == ["agent-investigation-final-canary", "agent-investigation-final-retry"]
        assert result["analysis"].startswith("### 1. Diagnosis")
        assert result["error"] is None
        assert result["fallback"] is True
        assert result["iterations"] == 1
        # 0.001 tool loop + 0.01 canary + 0.02 retry
        assert result["cost_estimate"] == pytest.approx(0.031)

    def test_canary_non_answer_that_survives_the_retry_is_an_error(self, monkeypatch):
        result, _ = self._run(monkeypatch, CANARY_NON_ANSWER, CANARY_NON_ANSWER_2)

        assert result["error"] == "LLM returned an incomplete final analysis"
        assert result["fallback"] is True

    def test_canary_report_is_not_retried(self, monkeypatch):
        result, calls = self._run(monkeypatch, REPORT)

        assert calls == ["agent-investigation-final-canary"]
        assert result["analysis"].startswith("### 1. Diagnosis")
        assert result["error"] is None
        assert result["fallback"] is False

    def test_empty_canary_answer_is_retried_here_not_in_the_tail(self, monkeypatch):
        """An empty canary answer used to fall through to the max-iterations path."""
        result, calls = self._run(monkeypatch, "", REPORT)

        assert calls == ["agent-investigation-final-canary", "agent-investigation-final-retry"]
        assert result["iterations"] == 1
        assert result["error"] is None

    def test_canary_provider_error_is_preserved_on_a_complete_answer(self, monkeypatch):
        result, _ = self._run(monkeypatch, REPORT, canary_success=False)

        assert result["error"] == "HTTP Error 502: Bad Gateway"


class TestSharedFinalizationContract:
    def test_finalize_report_preserves_an_incoming_error(self):
        from engine.investigation_agent import _finalize_report

        text, cost, error = _finalize_report(
            REPORT, "evidence", [], "model", 100, None, error="HTTP Error 500",
        )
        assert text == REPORT
        assert cost == 0.0
        assert error == "HTTP Error 500"

    def test_finalize_report_reasks_a_non_answer(self, monkeypatch):
        import engine.investigation_agent as agent

        monkeypatch.setattr(
            agent, "_retry_final_report",
            lambda *a, **k: (CANARY_NON_ANSWER_2, 0.02, None),
        )
        text, cost, error = _finalize_report_via(agent, CANARY_NON_ANSWER)

        assert text == CANARY_NON_ANSWER_2
        assert cost == pytest.approx(0.02)
        assert error == "LLM returned an incomplete final analysis"

    def test_finalize_report_keeps_the_retry_error(self, monkeypatch):
        import engine.investigation_agent as agent

        monkeypatch.setattr(
            agent, "_retry_final_report",
            lambda *a, **k: (CANARY_NON_ANSWER_2, 0.02, "timeout"),
        )
        _, _, error = _finalize_report_via(agent, CANARY_NON_ANSWER)

        assert error == "timeout"


def _finalize_report_via(agent, text):
    return agent._finalize_report(text, "evidence", [], "model", 100, None)
