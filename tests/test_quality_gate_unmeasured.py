"""The quality gate's error path said "pass", and its rejections left no trace.

Two defects, and they compound. Measured on production 2026-12-17: 1,389 of 1,876
`proposed_classifications` rows carry `quality_passed = true` and
`quality_outcome = 'green'` — all of them, none red, none yellow, and the other 487 are
pre-June rows from before the columns existed. That number looks like a gate that has
never rejected anything. It is not:

1. **A rejection left no row.** `_classify_failure` did `if not quality_passed:
   return None` *before* the INSERT, so a rejected classification was dropped and the only
   surviving evidence was a log line on a pod that has since rotated. The pass rate was
   therefore not computable from the database at all — 1,389/1,389 is a survivorship
   count, not a pass rate. That returned `None` also made the rejection invisible to the
   dedup, so `_uncovered_groups` offered the same text every cycle forever (measured
   2026-12-18: 50 cycles, `classified 0, errors 1, from 1 candidates`, all on
   `hwjlh/unclassified`). **Fixed in revision 25**: a rejection now persists a
   `ProposedClassification` row with `quality_passed = false` and the
   `engine.auto_llm.GATE_REJECTED_MARKER` sentinel, hidden from the review queue and
   refused at approval. See `tests/test_auto_llm.py::TestGateRejectionIsNotRetried`.

2. **An evaluator crash was a pass.** `except Exception: return True, None` — the one
   path where the gate has no opinion was the one path that answered "yes". It has not
   fired yet (0 rows have `quality_passed` true with a null `quality_outcome`), which
   makes it latent rather than harmless: the failure mode is a rubric change or a
   pydantic bump silently turning the gate off while every row keeps saying green.
   Fixed here by returning `None` (not measured) instead of `True`.

The second fix is a behaviour-preserving change of *label*: the pipeline still runs when
the evaluator breaks, but the row now records "not measured" instead of claiming a pass.
"""

from __future__ import annotations

from pathlib import Path

from engine.llm_quality_gate import check_response_quality
from tests.llm_quality_fixtures import load_fixture


def _fixture(prompt_type: str, scenario: str):
    fixture = load_fixture(prompt_type, scenario)
    return fixture["response"], fixture["evidence"]


def test_good_response_passes():
    response, evidence = _fixture("classify", "good-known-failure")
    passed, result = check_response_quality("classify", response, evidence)
    assert passed is True
    assert result is not None


def test_bad_response_still_fails():
    """The gate can say no. Proves this change did not turn every answer into "unknown"."""
    response, evidence = _fixture("classify", "bad-invalid-json")
    passed, result = check_response_quality("classify", response, evidence)
    assert passed is False
    assert result is not None


def test_evaluator_crash_is_not_a_pass(monkeypatch):
    """An exception in the evaluator means the gate did not measure, not that it passed."""
    import engine.llm_quality_evaluator as evaluator

    def boom(**kwargs):
        raise RuntimeError("rubric missing")

    monkeypatch.setattr(evaluator, "evaluate_all_dimensions", boom)
    response, evidence = _fixture("classify", "good-known-failure")
    passed, result = check_response_quality("classify", response, evidence)
    assert passed is None, "an unmeasured gate must be None, never True"
    assert result is None


def test_unmeasured_proposal_persists_with_a_null_flag(db, monkeypatch):
    """The row must say "not measured" rather than claim green.

    `quality_passed` is a nullable column for exactly this reason; the caller was filling
    it with True on the error path, which is how a boolean stopped meaning anything.
    """
    from unittest.mock import patch

    import engine.llm_quality_evaluator as evaluator

    from db.models import ProposedClassification
    from engine import auto_llm

    class _Ev:
        run_id = "r-unmeasured"
        stage_id = "s1"
        message = "pod crashed with OOMKilled exit 137"
        lab_code = "lab-unmeasured"
        cluster_name = "c1"
        failure_class = None
        criteria_results = None

    def fake_call_llm(**kwargs):
        return {
            "success": True,
            "content": '{"proposed_class": "oom_killed", "conditions": ["exit 137"], '
            '"confidence": 0.9, "reasoning": "OOMKilled"}',
            "metric_id": None,
            "usage": {},
            "latency_ms": 1,
            "finish_reason": "stop",
            "error": None,
        }

    def boom(**kwargs):
        raise RuntimeError("rubric missing")

    monkeypatch.setattr(evaluator, "evaluate_all_dimensions", boom)
    with patch("api.llm.call_llm", fake_call_llm):
        auto_llm._classify_failure(db, _Ev())

    proposal = (
        db.query(ProposedClassification)
        .filter(ProposedClassification.run_id == "r-unmeasured")
        .one()
    )
    assert proposal.quality_passed is None
    assert proposal.quality_outcome is None
    # The proposal itself still lands: fail-open on availability, honest about it.
    assert proposal.proposed_class == "oom_killed"


def test_the_gate_module_documents_the_unknown_state():
    """A reader of the gate must learn that None means "not measured" without the tests."""
    source = (Path(__file__).parent.parent / "engine" / "llm_quality_gate.py").read_text()
    assert "None" in source
    assert "not measured" in source.lower() or "did not measure" in source.lower()
