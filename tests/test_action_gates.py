"""The remediation gate list is one list, and the README agrees with it.

The drift this pins down was four numbers for one thing: the README said five
gates, the approval preview rendered seven, the executor enforced six, and
`stargate-test` skipped three of them without the bypass appearing anywhere. All
four were "true" of the code that produced them.

`api/action_gates.py` is now the only list. These tests hold the three
properties that let it stay authoritative:

* the counts are what the README claims;
* every enforced gate has a refusal reason the executor can actually return;
* the test-namespace bypass is exactly the trio, all or nothing — the executor
  asks one of the three and treats the answer as the group's.
"""

import inspect
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parent.parent


class TestTheList:
    def test_counts(self):
        from api import action_gates

        assert action_gates.RENDERED_GATE_COUNT == 7
        assert action_gates.ENFORCED_GATE_COUNT == 6
        assert action_gates.RENDERED_GATE_COUNT == len(action_gates.EXECUTION_GATES)

    def test_ids_and_labels_are_unique(self):
        from api import action_gates

        ids = [gate.id for gate in action_gates.EXECUTION_GATES]
        labels = [gate.label for gate in action_gates.EXECUTION_GATES]
        assert len(set(ids)) == len(ids)
        assert len(set(labels)) == len(labels)

    def test_only_ecosystem_check_is_informational(self):
        from api import action_gates

        informational = {g.id for g in action_gates.EXECUTION_GATES if not g.enforced}
        assert informational == {"ecosystem_check"}

    def test_every_enforced_gate_has_a_refusal_reason(self):
        from api import action_gates

        for gate in action_gates.ENFORCED_GATES:
            assert gate.blocked_reason, f"{gate.id} can refuse but names no reason"

    def test_by_id_rejects_unknown_gates(self):
        from api import action_gates

        with pytest.raises(KeyError):
            action_gates.by_id("no_such_gate")


class TestExecutorAgrees:
    """Every refusal reason in the list must be returnable by the executor."""

    def test_blocked_reasons_appear_in_the_executor(self):
        from api import action_gates

        source = inspect.getsource(__import__("api.action_executor", fromlist=["x"]))
        for gate in action_gates.ENFORCED_GATES:
            assert gate.blocked_reason in source, (
                f"api/action_gates.py promises {gate.id!r} refuses with "
                f"{gate.blocked_reason!r}; api/action_executor.py never returns it"
            )

    def test_executor_asks_the_canonical_list(self):
        import api.action_executor as executor

        source = inspect.getsource(executor.execute_action)
        assert "_gate_applies(" in source, "the executor is not consulting api.action_gates"


class TestTestNamespaceBypass:
    def test_bypass_is_exactly_the_trio(self):
        from api import action_gates

        assert action_gates.BYPASSED_IN_TEST_NAMESPACE == frozenset(
            {"lab_execution_mode", "risk_assessment", "rate_limit"}
        )

    def test_bypassed_gates_are_enforced_gates(self):
        from api import action_gates

        enforced = {gate.id for gate in action_gates.ENFORCED_GATES}
        assert action_gates.BYPASSED_IN_TEST_NAMESPACE <= enforced

    def test_test_namespace_skip_is_all_or_nothing(self):
        """The executor asks one gate and treats it as the group's answer."""
        from api import action_gates

        applied = {
            gate.id
            for gate in action_gates.ENFORCED_GATES
            if action_gates.applies(gate.id, "stargate-test", "stargate-test")
        }
        skipped = {g.id for g in action_gates.ENFORCED_GATES} - applied
        assert skipped == set(action_gates.BYPASSED_IN_TEST_NAMESPACE)

    @pytest.mark.parametrize(
        "gate_id", ["namespace_allowlist", "dry_run", "confidence"]
    )
    def test_other_gates_still_apply_in_the_test_namespace(self, gate_id):
        from api import action_gates

        assert action_gates.applies(gate_id, "stargate-test", "stargate-test")

    def test_normal_namespace_gets_every_enforced_gate(self):
        from api import action_gates

        assert len(action_gates.gates_for("lab-user1", "stargate-test")) == 6


class TestReadmeAgrees:
    def _readme(self) -> str:
        return (PROJECT_DIR / "README.md").read_text()

    def test_readme_states_the_enforced_count_in_words(self):
        from api import action_gates

        words = {5: "five", 6: "six", 7: "seven"}
        assert words[action_gates.ENFORCED_GATE_COUNT] in self._readme().lower()

    def test_readme_names_every_gate(self):
        from api import action_gates

        readme = self._readme().lower()
        for gate in action_gates.EXECUTION_GATES:
            # Labels are title-cased for display; the README is prose.
            assert gate.label.lower() in readme, f"README never mentions {gate.label!r}"

    def test_readme_names_the_test_namespace_bypass(self):
        readme = self._readme().lower()
        assert "stargate-test" in readme
        assert "skipped" in readme or "bypass" in readme


class TestPreviewRendersTheList:
    def test_preview_returns_every_gate_in_order(self, client, monkeypatch):
        from api import action_executor, llm
        from api import action_gates
        from api.routers import _shared

        def forbidden(*args, **kwargs):
            raise AssertionError("A preview must not execute actions or call models")

        monkeypatch.setattr(action_executor, "execute_action", forbidden)
        monkeypatch.setattr(llm, "call_llm", forbidden)
        monkeypatch.setattr(_shared, "_dry_run_enabled", True)

        result = client.post(
            "/admin/remediation/preview",
            json={"namespace": "stargate-test", "cluster": "infra01",
                  "failure_class": "showroom_not_ready"},
        )
        assert result.status_code == 200
        gates = result.json()["gates"]
        assert [g["id"] for g in gates] == [g.id for g in action_gates.EXECUTION_GATES]
        assert [g["gate"] for g in gates] == [g.label for g in action_gates.EXECUTION_GATES]
        assert {g["enforced"] for g in gates} == {True, False}

    def test_informational_gate_never_decides_would_execute(self, client, monkeypatch):
        """Ecosystem Check reports, the executor does not consult it."""
        from api import action_executor, llm
        from api.routers import _shared

        monkeypatch.setattr(action_executor, "execute_action", lambda *a, **k: None)
        monkeypatch.setattr(llm, "call_llm", lambda *a, **k: None)
        monkeypatch.setattr(_shared, "_dry_run_enabled", False)

        result = client.post(
            "/admin/remediation/preview",
            json={"namespace": "stargate-test", "cluster": "infra01",
                  "failure_class": "showroom_not_ready"},
        )
        assert result.status_code == 200
        body = result.json()
        ecosystem = next(g for g in body["gates"] if g["id"] == "ecosystem_check")
        assert ecosystem["enforced"] is False
        if body["blocked_by"] is not None:
            assert body["blocked_by"] != ecosystem["gate"]
