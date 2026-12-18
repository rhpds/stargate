"""Tests for attention classification and auto-investigation gating."""

import os
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock


class TestExtractCatalogItem:
    def test_sandbox_namespace(self):
        from engine.attention_classifier import extract_catalog_item
        assert extract_catalog_item("sandbox-ab12c-ocp4-cluster") == "ocp4-cluster"

    def test_sandbox_simple(self):
        from engine.attention_classifier import extract_catalog_item
        assert extract_catalog_item("sandbox-xy99z-zt-rhel") == "zt-rhel"

    def test_non_sandbox(self):
        from engine.attention_classifier import extract_catalog_item
        assert extract_catalog_item("my-namespace") == "my-namespace"


class TestClassifyNamespace:
    def _baselines(self, catalog_item="ocp4", fc="pods_crashlooping", rate=0.15, p95=45.0, total_evals=100):
        return {
            catalog_item: {
                "total_evals": total_evals,
                "namespace_count": 10,
                "failure_profiles": {
                    fc: {"rate": rate, "count": int(rate * total_evals), "p95_ttr_minutes": p95},
                },
            }
        }

    def test_provisioning_young_namespace(self):
        from engine.attention_classifier import classify_namespace
        first_eval = datetime.now(timezone.utc) - timedelta(minutes=5)
        result = classify_namespace(
            "sandbox-ab12c-ocp4", "ocp4",
            {"pods_crashlooping": 3}, first_eval,
            self._baselines(),
        )
        assert result["attention"] == "provisioning"

    def test_stuck_exceeds_p95(self):
        from engine.attention_classifier import classify_namespace
        first_eval = datetime.now(timezone.utc) - timedelta(minutes=90)
        result = classify_namespace(
            "sandbox-ab12c-ocp4", "ocp4",
            {"pods_crashlooping": 3}, first_eval,
            self._baselines(p95=45.0),
        )
        assert result["attention"] == "stuck"

    def test_anomalous_rare_failure(self):
        from engine.attention_classifier import classify_namespace
        first_eval = datetime.now(timezone.utc) - timedelta(minutes=25)
        result = classify_namespace(
            "sandbox-ab12c-ocp4", "ocp4",
            {"weird_failure": 1}, first_eval,
            self._baselines(total_evals=100),
        )
        assert result["attention"] == "anomalous"

    def test_expected_normal_failure(self):
        from engine.attention_classifier import classify_namespace
        first_eval = datetime.now(timezone.utc) - timedelta(minutes=25)
        result = classify_namespace(
            "sandbox-ab12c-ocp4", "ocp4",
            {"pods_crashlooping": 3}, first_eval,
            self._baselines(rate=0.15, p95=120.0),
        )
        assert result["attention"] == "expected"

    def test_stuck_no_baseline_ttr(self):
        from engine.attention_classifier import classify_namespace
        first_eval = datetime.now(timezone.utc) - timedelta(minutes=90)
        baselines = self._baselines(p95=None)
        baselines["ocp4"]["failure_profiles"]["pods_crashlooping"]["p95_ttr_minutes"] = None
        result = classify_namespace(
            "sandbox-ab12c-ocp4", "ocp4",
            {"pods_crashlooping": 3}, first_eval,
            baselines,
        )
        assert result["attention"] == "stuck"


class TestShouldAutoInvestigate:
    def test_skips_covered_pattern_on_same_cluster(self, db):
        from db.repository import complete_investigation, create_investigation
        create_investigation(
            db, job_id="inv-pattern01", lab_code="sandbox-first-ocp4",
            cluster="east", failure_class="new_failure",
        )
        complete_investigation(db, "inv-pattern01", analysis="representative finding")

        baselines = {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "new_failure": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value=baselines):
            should, reason, _att = should_auto_investigate(
                db, "sandbox-second-ocp4", "new_failure", "east"
            )
        assert not should
        assert "pattern covered" in reason

    def test_pattern_dedup_does_not_cross_clusters(self, db):
        from db.repository import complete_investigation, create_investigation
        create_investigation(
            db, job_id="inv-pattern02", lab_code="sandbox-first-ocp4",
            cluster="east", failure_class="new_failure",
        )
        complete_investigation(db, "inv-pattern02", analysis="representative finding")

        baselines = {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "new_failure": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value=baselines), \
             patch.dict(os.environ, {"STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "0"}):
            should, _reason, _att = should_auto_investigate(
                db, "sandbox-second-ocp4", "new_failure", "west"
            )
        assert should

    def test_skips_daily_limit(self, db):
        from db.repository import create_investigation
        for i in range(2):
            create_investigation(
                db,
                job_id=f"inv-daily{i}",
                lab_code=f"sandbox-daily{i}-ocp4",
                cluster="east",
                failure_class="fc1",
            )

        baselines = {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "new_failure": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value=baselines), \
             patch.dict(os.environ, {
                 "STARGATE_INVESTIGATE_MAX_PER_DAY": "2",
                 "STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "10",
             }):
            should, reason, _att = should_auto_investigate(
                db, "sandbox-zz99z-ocp4", "new_failure", "east"
            )
        assert not should
        assert "daily investigation budget: 2/2" in reason

    def test_skips_expected(self, db):
        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value={}):
            should, reason, _att = should_auto_investigate(db, "sandbox-ab12c-ocp4", "pods_crashlooping", "east")
        assert not should
        assert "expected" in reason or "attention=" in reason

    def test_skips_dedup(self, db):
        from db.repository import create_investigation, complete_investigation
        create_investigation(db, job_id="inv-dedup01", lab_code="sandbox-ab12c-ocp4", cluster="east", failure_class="pods_crashlooping")
        complete_investigation(db, "inv-dedup01", analysis="done")

        baselines = {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "pods_crashlooping": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value=baselines):
            should, reason, _att = should_auto_investigate(db, "sandbox-ab12c-ocp4", "pods_crashlooping", "east")
        assert not should
        assert "already investigated" in reason

    def test_skips_rate_limit(self, db):
        from db.repository import create_investigation
        for i in range(5):
            create_investigation(db, job_id=f"inv-rate{i}", lab_code=f"sandbox-ab{i:02d}c-ocp4", cluster="east", failure_class="fc1")

        baselines = {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "new_failure": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value=baselines), \
             patch.dict(os.environ, {"STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "3"}):
            should, reason, _att = should_auto_investigate(db, "sandbox-zz99z-ocp4", "new_failure", "east")
        assert not should
        assert "rate limit" in reason

    def test_zero_disables_rate_limit(self, db):
        from db.repository import create_investigation
        for i in range(5):
            create_investigation(db, job_id=f"inv-unlimited{i}", lab_code=f"sandbox-unlimited{i}-ocp4", cluster="east", failure_class="fc1")

        baselines = {
            "ocp4": {
                "total_evals": 100,
                "failure_profiles": {
                    "new_failure": {"rate": 0.01, "count": 1, "p95_ttr_minutes": None},
                },
            }
        }

        from engine.attention_classifier import should_auto_investigate
        with patch("engine.attention_classifier.get_cached_baselines", return_value=baselines), \
             patch.dict(os.environ, {
                 "STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "0",
                 "STARGATE_INVESTIGATE_MAX_PER_DAY": "200",
             }):
            should, reason, _att = should_auto_investigate(
                db, "sandbox-zz99z-ocp4", "new_failure", "east"
            )
        assert should
        assert "attention=" in reason


class TestLearnedSuppressionScope:
    """A stored verdict is evidence produced by a rule, and both are scoped.

    Measured 2026-12-18: 2,700 of 2,728 gate decisions on one api pod were
    "learned: <class> on <catalog> was TRANSIENT", the verdicts came from a
    prompt that told the agent to answer TRANSIENT for a vanished namespace,
    and the override that should have re-opened the gate was keyed on a
    namespace-wide pass that always existed (46 of 46 failing namespaces had
    one inside 4h). These tests pin the three properties that close the loop:
    a retired rule's verdicts do not suppress, verdicts expire, and the
    override looks at the stage that is failing.
    """

    CATALOG = "ocp4-cluster"
    LAB = "sandbox-ab12c-ocp4-cluster"
    FC = "namespace_missing"
    STAGE = "namespace-ready"

    def _baselines(self):
        return {
            self.CATALOG: {
                "total_evals": 100,
                "namespace_count": 10,
                "failure_profiles": {
                    self.FC: {"rate": 0.15, "count": 15, "p95_ttr_minutes": 30},
                },
            }
        }

    def _eval(self, db, stage, outcome, minutes_ago, failure_class=None):
        from db.models import EvaluationRecord
        db.add(EvaluationRecord(
            run_id=f"run-{stage}-{outcome}-{minutes_ago}",
            stage_id=stage,
            outcome=outcome,
            failure_class=failure_class,
            lab_code=self.LAB,
            cluster_name="east",
            evaluated_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        ))
        db.commit()

    def _past(self, db, verdict="TRANSIENT", rule=None, age_days=0):
        """Three completed investigations for this catalog item and class."""
        from db.models import InvestigationRecord
        from db.repository import complete_investigation, create_investigation
        for i in range(3):
            job = f"past-learned-{i}"
            create_investigation(
                db, job_id=job, lab_code=f"sandbox-aa{i:03d}-ocp4-cluster",
                # Pattern dedup (step 5) is cluster-scoped and would otherwise
                # answer before the learned check runs.
                cluster="west", failure_class=self.FC,
            )
            dimensions = {"verdict": verdict, "confidence": 70}
            if rule is not None:
                dimensions["verdict_rule"] = rule
            complete_investigation(db, job, analysis="done", trust_dimensions=dimensions)
            if age_days:
                row = db.query(InvestigationRecord).filter_by(job_id=job).one()
                row.created_at = datetime.now(timezone.utc) - timedelta(days=age_days)
        db.commit()

    def _gate(self, db, stage_id=STAGE, decay_days="7"):
        from engine.attention_classifier import should_auto_investigate
        env = {
            "STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "0",
            "STARGATE_INVESTIGATE_MAX_PER_DAY": "200",
            "STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY": "0",
            "STARGATE_INVESTIGATE_LEARNED_DECAY_DAYS": decay_days,
        }
        with patch("engine.attention_classifier.get_cached_baselines",
                   return_value=self._baselines()), \
             patch.dict(os.environ, env):
            return should_auto_investigate(
                db, self.LAB, self.FC, "east", stage_id=stage_id,
            )

    def test_retired_rule_verdicts_do_not_suppress(self, db):
        from engine.attention_classifier import VERDICT_RULE_VERSION
        assert VERDICT_RULE_VERSION == 2
        self._eval(db, "vm-runtime-ready", "fail", 200, "vmi_not_running")
        self._eval(db, self.STAGE, "pass", 10)
        # Unstamped rows are version 1: their TRANSIENT was produced by a rule
        # that answered absence with "teardown explains it".
        self._past(db, rule=None)

        should, reason, _ = self._gate(db)

        assert should, reason
        assert "attention=stuck" in reason

    def test_current_rule_suppresses_while_the_failing_stage_still_passes(self, db):
        from engine.attention_classifier import VERDICT_RULE_VERSION
        self._eval(db, "vm-runtime-ready", "fail", 200, "vmi_not_running")
        self._eval(db, self.STAGE, "pass", 10)
        self._past(db, rule=VERDICT_RULE_VERSION)

        should, reason, _ = self._gate(db)

        assert not should
        assert "learned:" in reason
        assert "3/3" in reason

    def test_override_is_scoped_to_the_failing_stage(self, db):
        from engine.attention_classifier import VERDICT_RULE_VERSION
        self._eval(db, self.STAGE, "fail", 200, self.FC)
        # Healthy elsewhere, ten minutes ago — the namespace-wide pass this
        # override used to be satisfied by.
        self._eval(db, "vm-runtime-ready", "pass", 10)
        self._past(db, rule=VERDICT_RULE_VERSION)

        should, reason, _ = self._gate(db)

        assert should, reason
        assert "override learned suppression" in reason
        assert self.STAGE in reason

    def test_learned_verdicts_expire(self, db):
        from engine.attention_classifier import VERDICT_RULE_VERSION
        self._eval(db, "vm-runtime-ready", "fail", 200, "vmi_not_running")
        self._eval(db, self.STAGE, "pass", 10)
        self._past(db, rule=VERDICT_RULE_VERSION, age_days=10)

        should, reason, _ = self._gate(db)

        assert should, reason
        assert "attention=stuck" in reason

    def test_zero_disables_the_decay(self, db):
        from engine.attention_classifier import VERDICT_RULE_VERSION
        self._eval(db, "vm-runtime-ready", "fail", 200, "vmi_not_running")
        self._eval(db, self.STAGE, "pass", 10)
        self._past(db, rule=VERDICT_RULE_VERSION, age_days=10)

        should, reason, _ = self._gate(db, decay_days="0")

        assert not should, reason
        assert "learned:" in reason

    def test_display_only_calls_are_not_tallied(self, db):
        from engine import gate_stats
        from engine.attention_classifier import should_auto_investigate
        gate_stats.reset()
        self._eval(db, "vm-runtime-ready", "fail", 200, "vmi_not_running")
        self._eval(db, self.STAGE, "pass", 10)
        self._past(db, rule=None)

        with patch("engine.attention_classifier.get_cached_baselines",
                   return_value=self._baselines()), \
             patch.dict(os.environ, {"STARGATE_INVESTIGATE_MAX_PER_CATALOG_HOUR": "0"}):
            should_auto_investigate(db, self.LAB, self.FC, "east",
                                    stage_id=self.STAGE, record_decision=False)
            assert gate_stats.snapshot()["decisions"] == 0
            should_auto_investigate(db, self.LAB, self.FC, "east", stage_id=self.STAGE)
            assert gate_stats.snapshot()["decisions"] == 1

        gate_stats.reset()
