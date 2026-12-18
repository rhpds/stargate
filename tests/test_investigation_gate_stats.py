"""Tests for the pod-local investigation-gate tally.

The tally exists because the Investigations page could only report budget
counters, and the counters were not what was closing the gate. These tests pin
the two properties that made the old log-only reasons unusable: the vocabulary
is stable enough to aggregate, and the window is a real window (an event from
yesterday is not evidence about today).
"""

from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture(autouse=True)
def _clean_tally():
    from engine import gate_stats
    gate_stats.reset()
    yield
    gate_stats.reset()


class TestReasonKey:
    @pytest.mark.parametrize("reason,expected", [
        # The reason that was 99% of production traffic on 2026-12-18.
        ("learned: namespace_missing on ocp4-cluster was TRANSIENT in 3/5 past investigations",
         "learned-transient"),
        ("override learned suppression: sandbox-ab12c-ocp4 has had 0 passes on vm-ready in 4h "
         "despite namespace_missing being TRANSIENT for ocp4-cluster generally",
         "learned-overridden"),
        ("attention=provisioning: namespace is 7m old", "provisioning"),
        ("attention=expected: 0.4% failure rate, below baseline", "expected"),
        ("attention=stuck: failing 240m, p95 TTR is 45m", "eligible"),
        ("attention=anomalous: rate 12% vs baseline 1%", "eligible"),
        ("already investigated within 4h", "recent"),
        ("known-diagnosis recurrence attached to investigation #412", "known-diagnosis"),
        ("pattern covered for 2h by sandbox-zz99z-ocp4 (auto-1a2b3c4d)", "pattern-covered"),
        ("rate limit: 3/3 for ocp4-cluster this hour", "catalog-hour-limit"),
        ("daily investigation budget: 400/400", "daily-budget"),
        ("daily anomalous investigation budget: 200/200", "anomalous-budget"),
        ("watch_and_wait: pods_crashlooping self-resolves 82.0% of the time for ocp4-cluster",
         "self-resolves"),
        ("not an RHDP namespace: openshift-monitoring", "not-rhdp"),
    ])
    def test_keys(self, reason, expected):
        from engine.gate_stats import reason_key
        assert reason_key(reason) == expected

    def test_anomalous_budget_is_not_counted_as_the_daily_budget(self):
        """Both are budgets; only one is the ceiling that actually closed."""
        from engine.gate_stats import reason_key
        assert reason_key(
            "daily anomalous investigation budget: 200/200"
        ) != reason_key("daily investigation budget: 400/400")

    def test_unknown_reason_is_other_not_dropped(self):
        """A reason we cannot name is still a skip. Silently losing it would
        recreate the bug: a page claiming nothing was skipped."""
        from engine.gate_stats import reason_key
        assert reason_key("something nobody anticipated") == "other"
        assert reason_key("") == "other"


class TestSnapshot:
    def test_counts_proceed_and_skip_separately(self):
        from engine.gate_stats import record_decision, snapshot
        for _ in range(3):
            record_decision(False, "learned: x on y was TRANSIENT in 3/5 past investigations")
        record_decision(True, "attention=stuck: failing 240m")
        record_decision(False, "attention=provisioning: namespace is 3m old")

        result = snapshot(hours=24)

        assert result["decisions"] == 5
        assert result["skipped"] == 4
        assert result["queued"] == 1
        assert result["by_reason"] == {"learned-transient": 3, "provisioning": 1}
        assert result["top_skip"] == {"reason": "learned-transient", "count": 3}

    def test_window_prunes_old_decisions(self):
        from engine.gate_stats import record_decision, snapshot
        now = datetime.now(timezone.utc)
        record_decision(False, "learned: old", at=now - timedelta(hours=30))
        record_decision(False, "learned: new", at=now - timedelta(hours=2))

        result = snapshot(hours=24, now=now)

        assert result["decisions"] == 1
        assert result["skipped"] == 1
        assert result["window_hours"] == 24
        assert result["oldest_decision_at"] is not None

    def test_empty_window_is_reportable(self):
        """A fresh pod must say \"no decisions\" rather than look like a gate
        that decided nothing was wrong."""
        from engine.gate_stats import snapshot
        result = snapshot(hours=24)
        assert result["decisions"] == 0
        assert result["queued"] == 0
        assert result["skipped"] == 0
        assert result["by_reason"] == {}
        assert result["top_skip"] is None
        assert result["oldest_decision_at"] is None

    def test_scope_says_it_is_one_process(self):
        """Two api replicas each scan; a fleet total would be a lie."""
        from engine.gate_stats import snapshot
        assert snapshot()["scope"] == "this api process"

    def test_unhashable_or_missing_reason_does_not_raise(self):
        """Instrumentation must never be the reason a scan tick dies."""
        from engine.gate_stats import record_decision, snapshot
        record_decision(False, None)
        record_decision(True, "")
        assert snapshot()["decisions"] == 2
