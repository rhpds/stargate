"""Teardown is a lifecycle outcome, not a failure.

Measured 2026-12-09 against production: 1,251 of 3,537 failing labs (35%) fail
**only** after their last pass, and 97% of `namespace_missing` labs are in that
group. The most common recovery the platform records is the lab being reclaimed
(24,480 of 35,804 fail→pass resolutions in 90 days), which is the same event
`namespace_missing` scores as a defect. E1 in
`docs/classification-roadmap.md` is exactly this: a reclaimed lab is not a
broken lab, and calling it one inflates the failing-lab count every dashboard
inherits.

Decision D1 (2026-12-09) made the shape of the fix: a reclaimed lab evaluates
`pass` **with a lifecycle tag**, not a fourth `outcome` value and not
`indeterminate`. Consumers keep working; the tag is what lets a readiness claim
exclude a reclaim. Anything saying "readiness improved" must filter
`lifecycle_state IS NULL`.

**This mechanism is currently inert, and the measurement says so.** A
read-only dry run against production on 2026-12-09 replayed the decision
against seven days of real absences: 4,785 `namespace_missing` fail rows
across 1,573 labs, and **0 would reclassify**. The cause is a key mismatch,
not a logic error:

* `evaluations.lab_code` is the *namespace* (`sandbox-8mpgx-ocp4-cluster`).
* `resolution_records` reclamation rows are keyed by *lab template*
  (`LB1048`, `ZT-RHEL-BU-LAB-DEVELOPER-CNV`, `RHPDS agd-v2.*`). Of 24,527
  reclamation rows, **zero** are namespace-shaped.
* `lab_mappings` is namespace-keyed and carries no template→namespace map, and
  the AAP destroy path (`collectors/aap/collect_aap.py`) records only the
  template code from the job name.

So `reclamation_state_for()` joins on `lab_code` and finds nothing, every time.
The 1,251-labs figure is an **upper bound that no current evidence can reach**,
not a delivered number. C1 ships as the correct mechanism waiting for the
prerequisite: reclamation evidence has to carry the namespace it reclaimed
(AAP destroy-job extra vars, or a template→namespace resolution at write time).
Until then the honest status is "the label is right and it never fires".
`test_lifecycle_classification.py` proves the reclassification logic; only a
production query can prove the join, and it does not yet.

What this module does **not** do: invent a lifecycle record. The evidence has to
exist already, written by an explicit observation (an AAP destroy job that
reported success, via `db.repository.record_reclamation_resolution`). Absence
alone — no lifecycle episode — is not a reclaim, and this module leaves the
failure alone in that case. `resolution_type='namespace_recycled'` is also
excluded: it is attributed from "no evaluations in 30 min", which is the
ordering signature the roadmap explicitly refuses to treat as proof.
"""

from __future__ import annotations

import os

from engine.models import StageOutcome
from engine.rubric_evaluator import EvaluationResult

#: The class that means "I looked and there was no namespace". The other three
#: stages that can emit it (`storage-clone-ready`, `deployment-ready`,
#: `model-endpoint-ready`) emit it because their entry gate is the same fact,
#: so they are reclassified too — see `test_lifecycle_classification.py` for
#: why the stage count is not a correctness problem.
ABSENCE_CLASS = "namespace_missing"

#: Tag values written to `evaluations.lifecycle_state`.
RECLAIMED = "reclaimed"
PROVISION_SETTLED_FAILED = "provision_settled_failed"
UNKNOWN = "unknown"

FLAG = "STARGATE_LIFECYCLE_CLASSIFICATION"


def lifecycle_classification_enabled() -> bool:
    """On by default.

    The wrong label is the defect, so the default has to be the fixed
    behaviour or the fix never runs. This flag is the *rollback*: set
    `STARGATE_LIFECYCLE_CLASSIFICATION=false` to restore the previous
    labelling without a deploy or a data change — the rows written while it
    was on keep their tag either way.
    """
    value = os.environ.get(FLAG)
    if value is None:
        return True
    return value.strip().lower() in ("1", "true", "yes", "on")


def explains_absence(result: EvaluationResult) -> bool:
    """Is this result the plain 'the namespace is not there' observation?"""
    return (
        result.outcome is StageOutcome.FAIL
        and result.failure_class == ABSENCE_CLASS
    )


def reclassify(result: EvaluationResult, lifecycle_state: str) -> EvaluationResult:
    """Turn an absence failure into a tagged pass, preserving the observation.

    `failure_class` is cleared rather than kept: a passing row carrying
    `namespace_missing` would be counted as a failure by every query that
    groups on the class and ignores `outcome`, and `create_evaluation` writes a
    resolution record for `outcome == 'pass' and failure_class` — a second,
    contradictory history entry for the same event. The class moves into the
    message, and `criteria_results` still records `namespace_exists: false`,
    so nothing about what was observed is lost.
    """
    original = result.message or "namespace absent"
    return EvaluationResult(
        stage_id=result.stage_id,
        outcome=StageOutcome.PASS,
        failure_class=None,
        sub_class=None,
        message=(
            f"{original} — reclassified: {lifecycle_state} "
            f"(was {ABSENCE_CLASS}; the lab is gone, not broken)"
        ),
        criteria_results=result.criteria_results,
        timeout_seconds=result.timeout_seconds,
    )


def apply(result: EvaluationResult, lifecycle_state: str | None) -> tuple[EvaluationResult, str | None]:
    """Reclassify when enabled and the lifecycle evidence explains the absence.

    Returns the result to persist and the tag to store beside it. A `None` tag
    means "nothing changed", and is what every non-absence result gets.
    """
    if lifecycle_state is None or not lifecycle_classification_enabled():
        return result, None
    if not explains_absence(result):
        return result, None
    return reclassify(result, lifecycle_state), lifecycle_state
