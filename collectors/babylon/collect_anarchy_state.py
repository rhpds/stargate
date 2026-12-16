"""AnarchySubject state collector — parse oc get anarchysubject JSON into evidence.

Read-only. No mutation. No write verbs.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict

from collectors.openshift.collect_resource_state import CollectedEvidence


_SECRETISH = re.compile(
    r"password|passwd|token|secret|credential|api[_-]?key|private[_-]?key", re.IGNORECASE
)

# Keys in parameter_values.__meta__ that identify the lab source. An allowlist,
# not a blocklist: a namespace suffix is shared by a whole catalog, so this is
# what a reviewer needs to reproduce a failure.
_LAB_SOURCE_KEYS = ("repo_url", "repo", "ref", "branch", "config", "catalog")


def _catalog_item(spec_vars: Dict) -> str:
    item = spec_vars.get("catalog_item")
    if isinstance(item, dict):
        return str((item.get("metadata") or {}).get("name") or item.get("name") or "")
    if isinstance(item, str):
        return item
    return str(spec_vars.get("catalog_item_name") or "")


def _lab_source(spec_vars: Dict) -> Dict[str, str]:
    """The agnosticv repo/ref that produced this request, if present.

    Only allowlisted, non-secret-shaped keys — never arbitrary vars. Secrets in
    AnarchySubject vars are real; this collector must not copy them into
    evidence that is retained for 90 days.
    """
    meta = ((spec_vars.get("parameter_values") or {}).get("__meta__") or {})
    agnosticv = meta.get("agnosticv_meta") or {}
    source: Dict[str, str] = {}
    for key in _LAB_SOURCE_KEYS:
        if key in agnosticv and not _SECRETISH.search(key):
            source[key] = agnosticv[key]
    for key in ("lab_repo", "lab_ref"):
        if key in meta and not _SECRETISH.search(key):
            source[key] = meta[key]
    return source


#: Failure state -> the action whose attempt consumed the compute.
#: A provision failure never made a sandbox; a teardown failure made one and could
#: not give it back. Both burn a deployer job's wall clock and produce nothing, so
#: the duration of the action that failed is what "wasted" measures.
_FAILURE_STATE_ACTION = {
    "provision-failed": "provision",
    "provision-error": "provision",
    "start-failed": "start",
    "start-error": "start",
    "destroy-failed": "destroy",
    "destroy-error": "destroy",
    "stop-failed": "stop",
    "stop-error": "stop",
}


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def failed_attempt_seconds(status: Dict, action_name: str | None) -> float | None:
    """Wall clock of the failed attempt, in seconds, or None if unmeasurable.

    Prefers ``status.actions`` (Anarchy's own record) and falls back to
    ``status.towerJobs`` (the AAP job). In live data the two agree to within
    seconds; the fallback matters because ``removeFinishedActions`` retires
    ``actions`` after 12h while ``towerJobs`` outlives it, so the older the
    failure, the more likely only the fallback remains.

    Never raises and never guesses: a missing timestamp yields None, which the
    summarizer counts rather than treating as zero. A zero would silently
    deflate the average, and this number is multiplied by a cost.
    """
    if not action_name:
        return None
    for container in (status.get("actions") or {}, status.get("towerJobs") or {}):
        entry = container.get(action_name)
        if not entry:
            continue
        attempts = entry if isinstance(entry, list) else [entry]
        for attempt in reversed(attempts):
            if not isinstance(attempt, dict):
                continue
            started = _parse_time(attempt.get("startTimestamp"))
            completed = _parse_time(attempt.get("completeTimestamp"))
            if started and completed:
                seconds = (completed - started).total_seconds()
                if seconds >= 0:
                    return seconds
    return None


def collect_anarchysubject(data: Dict) -> CollectedEvidence:
    """Parse AnarchySubject CRD JSON into normalized evidence."""
    metadata = data.get("metadata", {})
    status = data.get("status", {})
    spec = data.get("spec", {})
    spec_vars = spec.get("vars", {})

    # State lives in different places across Anarchy versions
    state = (
        status.get("state")
        or spec_vars.get("current_state")
        or "unknown"
    )

    tower_jobs = status.get("towerJobs", {})
    provision_succeeded = _check_provision_succeeded(tower_jobs)
    destroy_succeeded = _check_destroy_succeeded(tower_jobs)

    run_status = status.get("runStatus", "")

    has_error = any(
        c.get("status") == "True" and "error" in c.get("type", "").lower()
        for c in status.get("conditions", [])
    )
    if not status.get("conditions") and run_status == "failed":
        has_error = True

    failure_action = _FAILURE_STATE_ACTION.get(state)
    attempt_seconds = failed_attempt_seconds(status, failure_action)

    return CollectedEvidence(
        resource_kind="AnarchySubject",
        resource_name=metadata.get("name", "unknown"),
        namespace=metadata.get("namespace", "unknown"),
        observed={
            "anarchysubject_exists": True,
            "provision_job_succeeded": provision_succeeded,
            "destroy_job_succeeded": destroy_succeeded,
            "state_is_started": state == "started",
            "current_state": state,
            "no_error_conditions": not has_error,
            # Identity, so a failure can be reproduced: a namespace suffix such
            # as zt-rhelbu is shared by an entire catalog.
            "catalog_item": _catalog_item(spec_vars),
            "guid": str(spec_vars.get("guid") or ""),
            "lab_source": _lab_source(spec_vars),
            # How much compute the failed attempt burned. None when the state is
            # not a failure or the timestamps are gone; the summarizer counts
            # those instead of scoring them as zero.
            "failed_action": failure_action or "",
            "failed_attempt_seconds": (
                round(attempt_seconds, 1) if attempt_seconds is not None else None
            ),
        },
    )


# The Provisioning page's question is "are provisions succeeding?" —
# destroy-*/stop-* failures are TEARDOWN failures (they provisioned fine,
# ran, and failed to clean up: reclamation signal). Found Nov 16: the old
# headline counted them as "provisions failed", answering the wrong
# question, and counted only *-failed states while the page footnote
# promised failed-OR-error. Now: failed = all failed/error states
# (matching the footnote), plus the provision/teardown split so the
# verdict can answer its own question.
_PROVISION_FAILURE_STATES = frozenset({
    "provision-failed", "provision-error", "start-failed", "start-error",
})
_TEARDOWN_FAILURE_STATES = frozenset({
    "destroy-failed", "destroy-error", "stop-failed", "stop-error",
})


def summarize_subjects(subjects: list) -> Dict:
    """Summarize all AnarchySubjects into aggregate provisioning data."""
    total = len(subjects)
    by_state: Dict[str, int] = {}
    failed = 0
    provision_failed = 0
    teardown_failed = 0
    started = 0
    failed_attempt_total = 0.0
    failed_with_timings = 0

    for s in subjects:
        ev = collect_anarchysubject(s)
        state = ev.observed.get("current_state", "unknown")
        by_state[state] = by_state.get(state, 0) + 1
        if "failed" in state or "error" in state:
            failed += 1
            if state in _PROVISION_FAILURE_STATES:
                provision_failed += 1
            elif state in _TEARDOWN_FAILURE_STATES:
                teardown_failed += 1
            seconds = ev.observed.get("failed_attempt_seconds")
            if seconds is not None:
                failed_attempt_total += float(seconds)
                failed_with_timings += 1
        if state == "started":
            started += 1

    # The mean, not the median: waste is the sum of attempt durations, so the tail
    # is the bill. This distribution is bimodal -- instant rejections plus a long
    # timeout cluster -- and a median hides exactly the expensive half.
    #
    # Reported together with `failed_with_timings`, because the mean over 2 of 28
    # failures and the mean over 28 of 28 are different claims and the API must be
    # able to tell a caller which one it is holding.
    avg_wasted_minutes = (
        round(failed_attempt_total / failed_with_timings / 60.0, 1)
        if failed_with_timings
        else None
    )

    return {
        "total_subjects": total,
        "started": started,
        "failed": failed,
        "provision_failed": provision_failed,
        "teardown_failed": teardown_failed,
        "by_state": by_state,
        "failure_rate": round(failed / max(total, 1) * 100, 1),
        "avg_wasted_minutes": avg_wasted_minutes,
        "failed_with_timings": failed_with_timings,
    }


def _check_provision_succeeded(tower_jobs: Dict) -> bool | None:
    """Respect explicit outcomes; termination alone cannot establish success.

    Mixed list histories have no guaranteed ordering, so remain unverified
    rather than picking an arbitrary successful attempt.
    """
    jobs = tower_jobs.get("provision", tower_jobs.get("start", {}))

    if not jobs:
        return False
    attempts = jobs if isinstance(jobs, list) else [jobs]
    outcomes = []
    for job in attempts:
        if not isinstance(job, dict):
            return None
        status = str(job.get("status", "")).strip().lower()
        if status == "successful":
            outcomes.append(True)
        elif status in {"failed", "error", "canceled", "cancelled"}:
            outcomes.append(False)
        else:
            return None
    if all(outcome is True for outcome in outcomes):
        return True
    if all(outcome is False for outcome in outcomes):
        return False
    return None


def _check_destroy_succeeded(tower_jobs: Dict) -> bool | None:
    """Destroy counterpart of _check_provision_succeeded.

    Same explicit-outcome contract: only successful/failed/error/canceled
    statuses count, running or malformed histories stay unverified (None),
    and mixed attempt histories remain unverified. Empty destroy history is
    an observed not-succeeded (False) — the destroy never ran or was never
    recorded. Meaningful only for subjects being destroyed; a subject never
    asked to destroy trivially has no destroy job.
    """
    jobs = tower_jobs.get("destroy", tower_jobs.get("stop", {}))

    if not jobs:
        return False
    attempts = jobs if isinstance(jobs, list) else [jobs]
    outcomes = []
    for job in attempts:
        if not isinstance(job, dict):
            return None
        status = str(job.get("status", "")).strip().lower()
        if status == "successful":
            outcomes.append(True)
        elif status in {"failed", "error", "canceled", "cancelled"}:
            outcomes.append(False)
        else:
            return None
    if all(outcome is True for outcome in outcomes):
        return True
    if all(outcome is False for outcome in outcomes):
        return False
    return None
