"""The gates between a proposed remediation and an executed command.

This module exists because the count was told four different ways. The README
said five gates, the approval preview rendered seven, the executor enforced six,
and `stargate-test` skipped the lab/risk/rate trio without saying so anywhere.
Each number was defensible from the code that produced it — which is exactly
what drift looks like.

One list, read by everything that names or counts a gate:

* the preview renders the gates in this order, using these labels;
* the executor uses :data:`BYPASSED_IN_TEST_NAMESPACE` rather than an
  `if not is_test_ns:` wrapper that hides which gates it is skipping;
* the tests pin the README's claim to :data:`ENFORCED_GATE_COUNT`.

A gate is **enforced** when failing it stops execution. `Ecosystem Check` is
not: it is reported so an operator can see whether a namespace belongs to the
ecosystem, and its result decides nothing. Counting it as a gate was the source
of the seven-versus-six confusion, so the distinction is a field rather than a
footnote
"""

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class Gate:
    """One check on the path from a recommendation to a command."""

    id: str
    label: str
    enforced: bool
    #: The executor's `reason` when this gate refuses the action.
    blocked_reason: str = ""


EXECUTION_GATES: Tuple[Gate, ...] = (
    Gate(
        "namespace_allowlist",
        "Namespace Allowlist",
        enforced=True,
        blocked_reason="namespace_not_allowed",
    ),
    Gate(
        "ecosystem_check",
        "Ecosystem Check",
        enforced=False,
    ),
    Gate(
        "lab_execution_mode",
        "Lab Execution Mode",
        enforced=True,
        blocked_reason="recommend_only",
    ),
    Gate(
        "risk_assessment",
        "Risk Assessment",
        enforced=True,
        blocked_reason="risk_too_high",
    ),
    Gate(
        "rate_limit",
        "Rate Limit",
        enforced=True,
        blocked_reason="rate_limited",
    ),
    Gate(
        "dry_run",
        "Dry-Run Mode",
        enforced=True,
        blocked_reason="dry_run",
    ),
    Gate(
        "confidence",
        "Confidence Threshold",
        enforced=True,
        blocked_reason="low_confidence",
    ),
)

#: Every gate the preview renders, in order.
RENDERED_GATE_COUNT = len(EXECUTION_GATES)

ENFORCED_GATES: Tuple[Gate, ...] = tuple(gate for gate in EXECUTION_GATES if gate.enforced)

#: How many checks can actually stop an action.
ENFORCED_GATE_COUNT = len(ENFORCED_GATES)

#: Gates the executor does not consult inside the test namespace. A lab that
#: exists to exercise the executor must not be rate-limited by its own tests,
#: and its catalog risk is the test's business. The namespace allowlist, dry-run
#: and confidence still apply.
BYPASSED_IN_TEST_NAMESPACE = frozenset(
    gate.id
    for gate in ENFORCED_GATES
    if gate.id in {"lab_execution_mode", "risk_assessment", "rate_limit"}
)


def by_id(gate_id: str) -> Gate:
    for gate in EXECUTION_GATES:
        if gate.id == gate_id:
            return gate
    raise KeyError(f"unknown remediation gate: {gate_id}")


def label(gate_id: str) -> str:
    """The display label for a gate id, for log lines that name the gate."""
    return by_id(gate_id).label


def applies(gate_id: str, namespace: str, test_namespace: str) -> bool:
    """Whether this gate is consulted for ``namespace``.

    True for every gate except the bypassed ones inside ``test_namespace``.
    """
    if gate_id not in BYPASSED_IN_TEST_NAMESPACE:
        return True
    return namespace != test_namespace


def gates_for(namespace: str, test_namespace: str) -> Tuple[Gate, ...]:
    """The enforced gates that apply to ``namespace``, in execution order."""
    return tuple(
        gate for gate in ENFORCED_GATES if applies(gate.id, namespace, test_namespace)
    )
