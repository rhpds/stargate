"""Failure class YAML validation — ensures all definitions are valid and complete."""

import pytest
from pathlib import Path
import yaml


FAILURE_CLASSES_DIR = Path(__file__).parent.parent / "failure-classes"
CLASS_CATALOG_FILES = sorted(path for path in FAILURE_CLASSES_DIR.glob("*.yaml")
                             if path.name != "sub-classes.yaml")


class TestYAMLStructure:
    """All failure class YAML files parse and have required fields."""

    def test_yaml_files_exist(self):
        files = list(FAILURE_CLASSES_DIR.glob("*.yaml"))
        assert len(files) >= 3, f"Expected at least 3 YAML files, found {len(files)}"

    @pytest.mark.parametrize("yaml_file", CLASS_CATALOG_FILES)
    def test_yaml_parses(self, yaml_file):
        with open(yaml_file) as f:
            data = yaml.safe_load(f)
        assert isinstance(data, dict)
        assert "id" in data
        assert "version" in data
        assert "classes" in data

    @pytest.mark.parametrize("yaml_file", CLASS_CATALOG_FILES)
    def test_each_class_has_required_fields(self, yaml_file):
        with open(yaml_file) as f:
            data = yaml.safe_load(f)
        for cls_name, cls_data in data.get("classes", {}).items():
            assert "severity" in cls_data, f"{yaml_file.name}:{cls_name} missing severity"
            assert "remediation" in cls_data, f"{yaml_file.name}:{cls_name} missing remediation"
            assert len(cls_data["remediation"]) > 0, f"{yaml_file.name}:{cls_name} has empty remediation"
            assert cls_data["severity"] in ("low", "medium", "high", "critical", "warning", "info", "none"), \
                f"{yaml_file.name}:{cls_name} invalid severity: {cls_data['severity']}"

    def test_subclass_rules_have_their_own_schema(self):
        import re

        data = yaml.safe_load((FAILURE_CLASSES_DIR / "sub-classes.yaml").read_text())
        assert isinstance(data, dict) and data
        for parent, rules in data.items():
            assert isinstance(parent, str)
            assert isinstance(rules, list) and rules
            for rule in rules:
                assert isinstance(rule["sub_class"], str) and rule["sub_class"]
                assert isinstance(rule["workload"], str)
                assert rule["auto_fix_confidence"] in {"low", "medium", "high"}
                assert rule["pattern"] is None or isinstance(rule["pattern"], str)
                if rule["pattern"] is not None:
                    re.compile(rule["pattern"])


class TestFailureClassLoader:
    def test_loader_loads_all_classes(self):
        from engine.failure_class_loader import get_all_classes, reload
        reload()
        classes = get_all_classes()
        assert len(classes) >= 50, f"Expected at least 50 classes, got {len(classes)}"

    def test_classify_by_pattern(self):
        from engine.failure_class_loader import classify_by_pattern, reload
        reload()
        cls, data = classify_by_pattern("Back-off pulling image quay.io/test:broken")
        assert cls == "image_pull_backoff"
        assert "remediation" in data

    def test_classify_aap_shapes_measured_from_unclassified(self):
        """The shapes here are the measured contents of the unclassified
        bucket (7 days to 8 Dec 2026, source_events): task text the registry
        did not cover. Each case is a real error+task pair, trimmed."""
        from engine.failure_class_loader import classify_by_pattern, reload
        reload()
        cases = [
            ("", "Wait for bootstrap ArgoCD application to become healthy",
             "argocd_convergence_timeout"),
            ("Failed to find exact match for argoproj.io/v1alpha1.Application",
             "Remove bootstrap ArgoCD application", "argocd_convergence_timeout"),
            ("Nodes are not ready after 90*10 seconds",
             "Fail if less worker nodes are ready than requested",
             "node_readiness_timeout"),
            ("Task failed: Action failed: Unknown error.",
             "Wait until InstallPlan is created (gpu-operator)",
             "olm_installplan_timeout"),
            ("Insights upload or report processing did not become ready on node1",
             "node1 — Report Insights upload or processing status",
             "wait_condition_timeout"),
            ("Task failed: Failed to connect to the host via ssh: "
             "Warning: Permanently added 'bastion.57jmq.s'", "",
             "ssh_connection_failed"),
            ("error: pathspec 'fix/wait-for-hosts-create-cluster-safe-json' "
             "did not match any file(s) known to git",
             "Install collections from requirements.yml", "git_revision_not_found"),
        ]
        for error, task, expected in cases:
            cls, _ = classify_by_pattern(f"{error} {task}", source="aap2_grafana")
            assert cls == expected, f"{error[:50]!r} -> {cls}, wanted {expected}"

    def test_aap_no_signal_stays_unclassified(self):
        """The largest unclassified shape is the collector-level no-signal
        pair — error and task both absent. No pattern should invent a class
        for it; that is the tri-state doctrine, and the fix belongs
        upstream in collection, not in the patterns."""
        from engine.failure_class_loader import classify_by_pattern, reload
        reload()
        cls, _ = classify_by_pattern("Unknown error Unknown task", source="aap2_grafana")
        assert cls == "unclassified"

    def test_classify_by_alertname(self):
        from engine.failure_class_loader import classify_by_alertname, reload
        reload()
        cls, data = classify_by_alertname("TargetDown")
        assert cls == "monitoring_target_down"

    def test_get_classes_by_source(self):
        from engine.failure_class_loader import get_classes_by_source, reload
        reload()
        aap = get_classes_by_source("aap2_grafana")
        k8s = get_classes_by_source("k8s_events")
        alerts = get_classes_by_source("alertmanager")
        assert len(aap) >= 11
        assert len(k8s) >= 24
        assert len(alerts) >= 15
