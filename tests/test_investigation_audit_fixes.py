"""Investigation pipeline fixes from the 2026-11-30 audit.

Four defects, all verified against production data before being fixed:

1. A non-answer was stored as a complete diagnosis. 17 of 189 investigations
   in seven days were 98-391 characters of "I need more data before I can
   write a complete analysis", because the finalisation retry fired only on
   *empty* text and a non-answer is not empty.
2. Every LLM call was priced at a flat $0.003/$0.006 per 1K tokens regardless
   of model, so the agent's Sonnet output tokens were under-reported.
3. `evaluation.warned` was an investigation trigger. Every platform rubric
   defines `warn` as `optional_criteria_fail`, so a benign HTTP 426 on an
   optional health route drove 106 investigations of one lab in a month.
4. `investigations.evidence_hash` was returned by the API but written by no
   code path — always NULL — and `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY`
   was set on production and read by nothing.
"""

import os
from unittest.mock import patch

import pytest


# Verbatim from production rows 3145, 3138 and 3151.
PRODUCTION_NON_ANSWERS = [
    "I need a few more tool calls before I can write a complete analysis. Let me gather the remaining evidence.",
    "I need more data before concluding. Let me check the VM",
    "Let me do a few final checks before concluding.",
]

SUBSTANTIVE_REPORT = (
    "### 1. Diagnosis\n\nLab is failing because the VMI never reached Running.\n\n"
    "### 2. Root Cause\n\nThe `troshka-dedicated` catalog item requests 8Gi while the\n"
    "namespace quota allows 4Gi, so the virt-launcher pod stays Pending.\n\n"
    "### 3. Remediation Strategy\n\nFix in https://github.com/rhpds/agnosticv/tree/main/ocp4\n\n"
    "### 6. Verdict\n\n> **ACTIONABLE**\n\n### 7. Confidence\n\n88\n"
)


class TestNonAnswerDetection:
    def test_production_non_answers_are_rejected(self):
        from engine.investigation_agent import analysis_is_incomplete

        for text in PRODUCTION_NON_ANSWERS:
            assert analysis_is_incomplete(text), text

    def test_empty_text_is_incomplete(self):
        from engine.investigation_agent import analysis_is_incomplete

        assert analysis_is_incomplete("")
        assert analysis_is_incomplete("   \n\t ")

    def test_real_report_is_complete(self):
        from engine.investigation_agent import analysis_is_incomplete

        assert not analysis_is_incomplete(SUBSTANTIVE_REPORT)

    def test_short_report_with_cause_and_verdict_is_complete(self):
        """Length is not the contract; stating a cause and a verdict is."""
        from engine.investigation_agent import analysis_is_incomplete

        terse = "Root Cause: stale datavolume\nVerdict: TRANSIENT\n" * 3
        assert len(terse) < 600
        assert not analysis_is_incomplete(terse)

    def test_floor_matches_the_observed_corpus(self):
        from engine.investigation_agent import INCOMPLETE_ANALYSIS_FLOOR

        # Shortest substantive production report is above 1.5k characters.
        assert INCOMPLETE_ANALYSIS_FLOOR < 1500


class TestFinalizationRetry:
    def _run(self, monkeypatch, first_text, retry_text):
        import api.llm
        import engine.investigation_agent as agent

        monkeypatch.setattr(api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions")
        monkeypatch.setattr(
            agent, "_call_llm_with_tools",
            lambda **kwargs: {
                "success": True,
                "message": {"role": "assistant", "content": first_text},
                "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost_estimate": 0.001},
            },
        )
        monkeypatch.setattr(
            api.llm, "call_llm",
            lambda **kwargs: {
                "success": True,
                "content": retry_text,
                "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost_estimate": 0.002},
            },
        )
        return agent._run_investigation(
            namespace="sandbox-sg8nt-troshka",
            cluster="ocpv06",
            failure_class="health_check_failed",
            initial_evidence="Failure class: health_check_failed",
        )

    def test_non_answer_is_retried_into_a_report(self, monkeypatch):
        result = self._run(monkeypatch, PRODUCTION_NON_ANSWERS[0], SUBSTANTIVE_REPORT)

        assert result["analysis"].startswith("### 1. Diagnosis")
        assert result["error"] is None
        assert result["fallback"] is True
        # 0.001 from the live call + 0.002 from the retry.
        assert result["cost_estimate"] == pytest.approx(0.003)

    def test_non_answer_that_survives_the_retry_is_an_error(self, monkeypatch):
        result = self._run(monkeypatch, PRODUCTION_NON_ANSWERS[0], PRODUCTION_NON_ANSWERS[1])

        assert result["error"] == "LLM returned an incomplete final analysis"

    def test_good_first_answer_skips_the_retry(self, monkeypatch):
        import api.llm
        import engine.investigation_agent as agent

        monkeypatch.setattr(api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions")
        monkeypatch.setattr(
            agent, "_call_llm_with_tools",
            lambda **kwargs: {
                "success": True,
                "message": {"role": "assistant", "content": SUBSTANTIVE_REPORT},
                "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost_estimate": 0.001},
            },
        )

        def _no_retry(**kwargs):
            raise AssertionError("retry must not run for a complete report")

        monkeypatch.setattr(api.llm, "call_llm", _no_retry)

        result = agent._run_investigation(
            namespace="sandbox-sg8nt-troshka", cluster="ocpv06",
            failure_class="health_check_failed", initial_evidence="x",
        )
        assert result["error"] is None
        assert result["fallback"] is False


class TestModelAwarePricing:
    def test_default_table_is_flat(self, monkeypatch):
        from api import llm

        monkeypatch.delenv("STARGATE_LLM_PRICES", raising=False)
        assert llm.model_price("claude-sonnet-4-6") == (
            llm.COST_PER_1K_PROMPT, llm.COST_PER_1K_COMPLETION,
        )

    def test_per_model_rate_is_used(self, monkeypatch):
        from api import llm

        monkeypatch.setenv(
            "STARGATE_LLM_PRICES",
            '{"claude-sonnet-4-6": [0.003, 0.015], "llama-scout-17b": [0.0002, 0.0006]}',
        )
        assert llm.model_price("claude-sonnet-4-6") == (0.003, 0.015)
        assert llm.model_price("llama-scout-17b") == (0.0002, 0.0006)

    def test_dated_model_id_matches_its_family(self, monkeypatch):
        from api import llm

        monkeypatch.setenv("STARGATE_LLM_PRICES", '{"claude-sonnet-4-6": [0.003, 0.015]}')
        assert llm.model_price("claude-sonnet-4-6@2026-01-01") == (0.003, 0.015)

    def test_longest_prefix_wins(self, monkeypatch):
        from api import llm

        monkeypatch.setenv(
            "STARGATE_LLM_PRICES",
            '{"claude": [1, 1], "claude-sonnet-4-6": [0.003, 0.015]}',
        )
        assert llm.model_price("claude-sonnet-4-6") == (0.003, 0.015)

    def test_malformed_table_falls_back_instead_of_raising(self, monkeypatch):
        from api import llm

        monkeypatch.setenv("STARGATE_LLM_PRICES", "{not json")
        assert llm.model_price("claude-sonnet-4-6") == (
            llm.COST_PER_1K_PROMPT, llm.COST_PER_1K_COMPLETION,
        )

    def test_estimate_cost_matches_the_model_rate(self, monkeypatch):
        from api import llm

        monkeypatch.setenv("STARGATE_LLM_PRICES", '{"claude-sonnet-4-6": [0.003, 0.015]}')
        # 10k prompt at $3/M + 2k completion at $15/M
        assert llm.estimate_cost("claude-sonnet-4-6", 10000, 2000) == pytest.approx(0.06)

    def test_no_usage_means_no_estimate(self):
        from api import llm

        assert llm.estimate_cost("claude-sonnet-4-6", None, None) is None

    def test_tool_call_pricing_uses_the_agent_model(self, monkeypatch):
        from engine.investigation_agent import _price_usage

        monkeypatch.setenv(
            "STARGATE_LLM_PRICES",
            '{"claude-sonnet-4-6": [0.003, 0.015], "llama-scout-17b": [0.0002, 0.0006]}',
        )
        usage = {"prompt_tokens": 10000, "completion_tokens": 2000}

        assert _price_usage(usage, "claude-sonnet-4-6") == pytest.approx(0.06)
        assert usage["cost_estimate"] == pytest.approx(0.06)

        usage = {"prompt_tokens": 10000, "completion_tokens": 2000}
        assert _price_usage(usage, "llama-scout-17b") == pytest.approx(0.0032)


class TestWarnedIsNotAFault:
    def test_warned_events_do_not_trigger_investigation(self):
        from events.consumers import InvestigationConsumer
        from events.bus import Event

        consumer = InvestigationConsumer()
        consumer._enabled = True

        warned = Event(
            event_type="evaluation.warned", lab_code="sandbox-sg8nt-troshka",
            cluster_name="ocpv06", failure_class="health_check_failed", outcome="warn",
        )
        failed = Event(
            event_type="evaluation.failed", lab_code="sandbox-sg8nt-troshka",
            cluster_name="ocpv06", failure_class="health_check_failed", outcome="fail",
        )

        assert not consumer.should_receive(warned)
        assert consumer.should_receive(failed)


class TestAnomalousBudget:
    def _baselines(self):
        return {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "new_failure": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

    def test_anomalous_cap_is_enforced(self, db):
        from db.repository import create_investigation
        from engine.attention_classifier import should_auto_investigate

        for i in range(2):
            create_investigation(
                db, job_id=f"auto-anom{i}", lab_code=f"sandbox-anom{i}-ocp4",
                # A different cluster: pattern dedup is cluster-scoped and would
                # otherwise fire before the budget check we are testing.
                cluster="other", failure_class="new_failure",
                trigger_type="auto_anomalous",
            )

        with patch("engine.attention_classifier.get_cached_baselines", return_value=self._baselines()), \
             patch.dict(os.environ, {
                 "STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "0",
                 "STARGATE_INVESTIGATE_MAX_PER_DAY": "200",
                 "STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY": "2",
             }):
            should, reason, _att = should_auto_investigate(
                db, "sandbox-zz99z-ocp4", "new_failure", "east"
            )

        assert not should
        assert "anomalous investigation budget: 2/2" in reason

    def test_zero_disables_the_anomalous_cap(self, db):
        from db.repository import create_investigation
        from engine.attention_classifier import should_auto_investigate

        for i in range(2):
            create_investigation(
                db, job_id=f"auto-anom{i}", lab_code=f"sandbox-anom{i}-ocp4",
                # A different cluster: pattern dedup is cluster-scoped and would
                # otherwise fire before the budget check we are testing.
                cluster="other", failure_class="new_failure",
                trigger_type="auto_anomalous",
            )

        with patch("engine.attention_classifier.get_cached_baselines", return_value=self._baselines()), \
             patch.dict(os.environ, {
                 "STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "0",
                 "STARGATE_INVESTIGATE_MAX_PER_DAY": "200",
                 "STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY": "0",
             }):
            should, _reason, _att = should_auto_investigate(
                db, "sandbox-zz99z-ocp4", "new_failure", "east"
            )

        assert should


class TestEvidenceHashIsWritten:
    def test_completed_investigation_gets_a_digest(self, db):
        from db.repository import (
            complete_investigation, create_investigation, get_investigation,
        )

        create_investigation(db, job_id="inv-hash01", lab_code="ns1", cluster="c1", failure_class="fc1")
        complete_investigation(db, "inv-hash01", analysis="Root Cause: x\nVerdict: TRANSIENT")

        rec = get_investigation(db, "inv-hash01")
        assert rec.evidence_hash is not None
        assert len(rec.evidence_hash) == 64

    def test_digest_is_stable_and_distinct(self, db):
        from db.repository import (
            complete_investigation, create_investigation, get_investigation,
        )

        for job in ("inv-hash02", "inv-hash03"):
            create_investigation(db, job_id=job, lab_code="ns1", cluster="c1", failure_class="fc1")
        complete_investigation(db, "inv-hash02", analysis="same report")
        complete_investigation(db, "inv-hash03", analysis="same report")
        complete_investigation(db, "inv-hash03", analysis="different report")
        db.flush()

        same = get_investigation(db, "inv-hash02").evidence_hash
        different = get_investigation(db, "inv-hash03").evidence_hash
        assert same != different

    def test_adjudication_digest_is_preferred(self, db):
        from db.repository import (
            complete_investigation, create_investigation, get_investigation,
        )

        create_investigation(db, job_id="inv-hash04", lab_code="ns1", cluster="c1", failure_class="fc1")
        complete_investigation(
            db, "inv-hash04", analysis="report", evidence_hash="a" * 64,
        )
        assert get_investigation(db, "inv-hash04").evidence_hash == "a" * 64

    def test_empty_analysis_leaves_the_column_null(self, db):
        """A provider failure stores an error, not evidence — no hash to report."""
        from db.repository import (
            complete_investigation, create_investigation, get_investigation,
        )

        create_investigation(db, job_id="inv-hash05", lab_code="ns1", cluster="c1", failure_class="fc1")
        complete_investigation(
            db, "inv-hash05", analysis="", error="provider failed",
        )
        rec = get_investigation(db, "inv-hash05")
        assert rec.evidence_hash is None
        assert rec.error == "provider failed"
