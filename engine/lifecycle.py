"""Teardown is a lifecycle outcome, not a failure.

Measured 2026-12-09 against production: 1,251 of 3,537 failing labs (35%) fail
**only** after their last pass, and 97% of `namespace_missing` labs are in that
group. The most common recovery the platform records is the lab being reclaimed
(24,480 of 35,804 fail→pass resolutions in 90 days), which is the same event
`namespace_missing` scores as a defect. E1 in
`docs/intelligence/classification-roadmap.md` is exactly this: a reclaimed lab is not a
broken lab, and calling it one inflates the failing-lab count every dashboard
inherits.

Decision D1 (2026-12-09) made the shape of the fix: a reclaimed lab evaluates
`pass` **with a lifecycle tag**, not a fourth `outcome` value and not
`indeterminate`. Consumers keep working; the tag is what lets a readiness claim
exclude a reclaim. Anything saying "readiness improved" must filter
`lifecycle_state IS NULL`.

**The join was initially unreachable, and then was bridged.** A read-only dry
run against production on 2026-12-09 replayed the decision against seven days
of real absences: 4,785 `namespace_missing` fail rows across 1,573 labs, and
**0 would reclassify**. The cause was a key mismatch, not a logic error:

* `evaluations.lab_code` is the *namespace* (`sandbox-8mpgx-ocp4-cluster`).
* `resolution_records` reclamation rows are keyed by *lab template*
  (`LB1048`, `ZT-RHEL-BU-LAB-DEVELOPER-CNV`, `RHPDS agd-v2.*`). Of 24,527
  reclamation rows, **zero** are namespace-shaped.
* `lab_mappings` is namespace-keyed and carries no template→namespace map, and
  the AAP destroy path (`collectors/aap/collect_aap.py`) records only the
  template code from the job name.

The bridge is `lab_placements` (PR #248): the AnarchySubject carries both
identifiers while the lab is alive — the namespace in
`job_vars.sandbox_openshift_namespace`, the code in `metadata.name` — and
`collectors.babylon.collect_placement_identity` persists the pair every cycle,
because the subject is deleted at teardown. `reclamation_state_for()` resolves
namespace→code through it when no reclaim is keyed by the namespace directly.

That makes **8,800 of 24,638 reclaims (36%) joinable**, and no more. (24,638 is a
later pull the same day than the 24,527 above; the table grows as destroy jobs
run, and the share is unchanged at this rounding. These are snapshots, not
constants.)

* the 13,875 `RHPDS agd-v2.*` reclaims are keyed by catalog name, appear on no
  subject namespace, and still cannot be joined without AAP payload access;
* the bridge is forward-only — it explains absences whose placement was
  recorded while the lab was alive, not the historical rows in the dry run.

So the mechanism fires for the share of absences whose lab code the placement
table reached, and stays inert for the rest. Do not read "no lifecycle record"
as "the lab was not reclaimed"; read it as "this key cannot see it". The
1,251-labs figure remains an upper bound, now partially reachable. A reclaim
older than the placement's `first_seen_at` is also refused: the namespace was
reused, and the old reclaim belongs to a different tenant.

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
IDLE_STOPPED = "idle_stopped"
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


def _namespace_unobserved(result: EvaluationResult) -> bool:
    """Was the absence of the namespace itself never observed?

    After P0.3 an empty evidence set yields INDETERMINATE with
    ``namespace_exists: None`` instead of a manufactured ``namespace_missing``
    failure. The fact under test is the same — nothing says the namespace is
    there — so a recorded reclaim still explains it.
    """
    return any(
        criterion.name == "namespace_exists" and criterion.passed is None
        for criterion in result.criteria_results
    )


def explains_absence(result: EvaluationResult) -> bool:
    """Is this result the plain 'the namespace is not there' observation?

    Two shapes qualify. A FAIL carrying ``namespace_missing`` is an absence a
    collector actually saw (``oc get ns`` said NotFound). An INDETERMINATE
    whose ``namespace_exists`` was never observed is an absence nobody
    measured — now that "not observed" is not "failed", that shape must still
    reach the reclaim reclassification, or a reclaimed lab regresses from a
    tagged pass to "unknown". Everything else — a WARN, a PASS, an unrelated
    indeterminate — is left alone.
    """
    if result.outcome is StageOutcome.FAIL:
        return result.failure_class == ABSENCE_CLASS
    if result.outcome is StageOutcome.INDETERMINATE:
        return _namespace_unobserved(result)
    return False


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
    if result.outcome is StageOutcome.FAIL:
        detail = f"(was {ABSENCE_CLASS}; the lab is gone, not broken)"
    else:
        detail = "(was an unobserved namespace; the lab is gone, not broken)"
    return EvaluationResult(
        stage_id=result.stage_id,
        outcome=StageOutcome.PASS,
        failure_class=None,
        sub_class=None,
        message=f"{original} — reclassified: {lifecycle_state} {detail}",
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


def explains_idle_stop(result: EvaluationResult, evidence: dict) -> bool:
    """Is this failure the idle-stop controller's doing, not the lab's?

    The RHDP cost-management controller scales a lab's deployments to zero and
    leaves its own breadcrumb: the `sandbox.redhat.com/original-replicas`
    annotation, captured by `collect_deployment` as ``idle_stopped``.
    Measured (investigation 3461, human-confirmed 2026-12-21): an idle-stopped
    lab failed ``showroom_not_reachable`` and ``service_has_no_endpoints``
    every scan cycle — **535 evaluations/day on `zt-ansiblebu` alone** — while
    healthy by design. Only a FAIL whose own evidence carries the annotation
    signature qualifies; a pass, a warn, or a failure without the annotation
    is left alone.
    """
    if result.outcome is not StageOutcome.FAIL:
        return False
    return bool(evidence.get("idle_stopped"))


def apply_idle_stop(result: EvaluationResult, evidence: dict) -> tuple[EvaluationResult, str | None]:
    """Reclassify an idle-stop failure into a tagged pass (D1's shape).

    Same contract as `apply`: returns the result to persist and the tag to
    store beside it. The observation is preserved in the message and the
    criteria results; the failure class is dropped so failure-counting
    queries do not double-count a deliberate state as a defect.
    """
    if not lifecycle_classification_enabled():
        return result, None
    if not explains_idle_stop(result, evidence):
        return result, None
    original = result.message or "criteria failed"
    reclassified = EvaluationResult(
        stage_id=result.stage_id,
        outcome=StageOutcome.PASS,
        failure_class=None,
        sub_class=None,
        message=(
            f"{original} — reclassified: {IDLE_STOPPED} "
            "(the idle-stop controller scaled this lab to zero; "
            "healthy by design)"
        ),
        criteria_results=result.criteria_results,
        timeout_seconds=result.timeout_seconds,
    )
    return reclassified, IDLE_STOPPED
