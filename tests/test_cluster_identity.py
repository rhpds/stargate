"""`cluster_name` must never hold an unrendered template.

Live evidence for the rule: 385 evaluations carried

    {{ virt_bastion_ansible_host | default(base_bastion_ansible_host) }}

from 2026-11-10 to at least 2026-12-10 05:26Z, written by
`parse_aap_failure` from the AAP Grafana export's `cluster` field. One lab
became a cluster of its own in every fleet group-by.

The tests also pin what the rule must *not* do: the column legitimately holds
scopes (dependency hosts, LLM gateways, management clusters), and blank versus
NULL are different statements.
"""

from datetime import datetime, timezone

from db.cluster_identity import is_unrendered_template, sanitize_cluster_name
from db.models import EvaluationRecord


def test_unrendered_jinja_is_rejected():
    assert sanitize_cluster_name(
        "{{ virt_bastion_ansible_host | default(base_bastion_ansible_host) }}"
    ) is None


def test_other_template_forms_are_rejected():
    for value in ("{% if x %}ocpv06{% endif %}", "ocpv06-{{ suffix }}", "{{cluster}}"):
        assert sanitize_cluster_name(value) is None, value
        assert is_unrendered_template(value)


def test_real_names_survive_unchanged():
    # Clusters, management clusters, partner clouds: the column's normal use.
    for value in (
        "ocpv06",
        "ocpv-infra01",
        "ocp-us-east-1",
        "ocpvdev01",
    ):
        assert sanitize_cluster_name(value) == value


def test_scope_values_survive_unchanged():
    # Not clusters, but deliberately recorded here by the dependency, LLM and
    # credential probes. A predicate that dropped these would hide real
    # evidence — the failure mode db/lab_identity.py warns about.
    for value in (
        "sso.redhat.com",
        "api.openshift.com",
        "racmaas",
        "maas-gateway",
        "github:agnosticv",
        "babylon",
        "primary",
        "unknown",
    ):
        assert sanitize_cluster_name(value) == value


def test_blank_stays_blank_and_missing_stays_missing():
    # "" is "collected, source said nothing"; None is "no name at all".
    assert sanitize_cluster_name("") == ""
    assert sanitize_cluster_name(None) is None
    assert sanitize_cluster_name("   ") == ""


def test_surrounding_whitespace_is_trimmed():
    assert sanitize_cluster_name("  ocpv08\n") == "ocpv08"


def test_control_characters_are_rejected():
    assert sanitize_cluster_name("ocpv0\x006") is None
    assert sanitize_cluster_name("\x02") is None


def test_orm_assignment_is_guarded(db):
    """The validator sits on the model, so direct ORM writers are covered."""
    record = EvaluationRecord(
        run_id="run-template-guard",
        stage_id="aap-provisioning",
        outcome="fail",
        failure_class="unclassified",
        message="job failed",
        criteria_results=[],
        evaluated_at=datetime.now(timezone.utc),
        lab_code="lab-template-guard",
        cluster_name="{{ virt_bastion_ansible_host | default(base_bastion_ansible_host) }}",
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    assert record.cluster_name is None


def test_orm_keeps_a_real_name(db):
    record = EvaluationRecord(
        run_id="run-valid-name",
        stage_id="aap-provisioning",
        outcome="fail",
        failure_class="unclassified",
        message="job failed",
        criteria_results=[],
        evaluated_at=datetime.now(timezone.utc),
        lab_code="lab-valid-name",
        cluster_name=" ocpv07 ",
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    assert record.cluster_name == "ocpv07"
