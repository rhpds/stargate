"""Observe the (namespace, lab code) pair for each live AnarchySubject.

Read-only, like the rest of the Babylon collectors: no writes to the cluster,
and nothing from `provision_data` is read (it holds lab credentials).

Why this exists: the evaluator keys a lab by namespace, every reclamation
record keys it by lab code, and the AnarchySubject is the only place the two
appear together. Measured 2026-12-09 on the control plane the worker reads
(ocp-us-east-1): 451 subjects carried both, and those lab codes account for
8,800 of 24,638 reclamation records (36%). Persisting the pair is what lets
`db.repository.reclamation_state_for` resolve one to the other after the
subject itself is deleted.

Code extraction is "longest match wins", not "first match". A ZT subject name
carries both the short alias and the full code:

    zt-rhelbu.zt-rhel-bu-lab-developer-cnv.event-22lmc

`findall` returns `zt-rhelbu` first and `zt-rhel-bu-lab-developer-cnv` second;
reclamation rows use the full form, so taking the first match silently drops
every ZT lab — which is the largest reclamation population in the table.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Dict, Iterable, List, Optional, Tuple

#: The lab-code shapes AAP job names use, which is also what
#: `record_reclamation_resolution` stores. Kept in step with
#: `collectors.aap.collect_aap._LAB_CODE_PATTERN`; that one is anchored on the
#: job-name separator, this one searches a subject name.
_LAB_CODE = re.compile(r"(lb\d{4}[a-z]?|zt-[a-z-]+|launchpad-[a-z-]+)", re.IGNORECASE)

#: Where the target lab namespace lives in AnarchySubject vars. The documented
#: key is `sandbox_openshift_namespace`; `namespace` is the older/job-vars form
#: and is only used when it is not itself a control-plane namespace.
_NAMESPACE_KEYS = ("sandbox_openshift_namespace", "namespace")

#: A subject's own namespace is `babylon-anarchy-<n>`. If a var ever holds one
#: of those, it is not the lab namespace and must not be recorded as one.
_CONTROL_PLANE_PREFIXES = ("babylon-anarchy-", "anarchy-")


def lab_code_from_subject_name(name: str) -> Optional[str]:
    """The lab code encoded in an AnarchySubject name, if any.

    Longest match wins: `zt-rhelbu.zt-rhel-bu-lab-developer-cnv.event-22lmc`
    must yield the full `ZT-RHEL-BU-LAB-DEVELOPER-CNV`, because that is the
    string reclamation rows are keyed by.
    """
    matches = _LAB_CODE.findall(name or "")
    if not matches:
        return None
    return max(matches, key=len).upper()


def _lab_namespace(subject: dict) -> str:
    spec_vars = ((subject.get("spec") or {}).get("vars") or {})
    job_vars = spec_vars.get("job_vars") or {}
    for key in _NAMESPACE_KEYS:
        value = job_vars.get(key)
        if not value or not isinstance(value, str):
            continue
        if value.startswith(_CONTROL_PLANE_PREFIXES):
            continue
        return value
    return ""


def placement_pairs(subjects: Iterable[dict]) -> List[Tuple[str, str]]:
    """Distinct (namespace, lab code) pairs observed in the subject list.

    A subject with no namespace or no recognizable lab code is skipped: the
    namespace is the key this table is read by, and a guessed code would let a
    reclaim excuse the wrong lab. Sorted so the output is stable in tests and
    logs.
    """
    pairs = set()
    for subject in subjects:
        namespace = _lab_namespace(subject)
        if not namespace:
            continue
        code = lab_code_from_subject_name((subject.get("metadata") or {}).get("name", ""))
        if not code:
            continue
        pairs.add((namespace, code))
    return sorted(pairs)


def collect_placements(kubeconfig: str = "", timeout: int = 90) -> Dict:
    """Read AnarchySubjects and return the observed placement pairs.

    Mirrors `collectors.cleanup.collect_stuck_teardowns`: the `-A` query over
    the whole control plane is slow (thousands of subjects), so the timeout is
    generous and the caller is a background loop that nothing blocks on.

    Returns a dict rather than raising, so one unreachable control plane logs a
    warning and leaves the last known pairs in place instead of clearing them.
    """
    env = {**os.environ}
    if kubeconfig:
        env["KUBECONFIG"] = kubeconfig
    try:
        result = subprocess.run(
            ["oc", "get", "anarchysubjects", "-A", "-o", "json"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc), "pairs": [], "subjects_scanned": 0}
    if result.returncode != 0:
        return {
            "error": (result.stderr or "oc get anarchysubjects failed").strip()[:300],
            "pairs": [],
            "subjects_scanned": 0,
        }
    try:
        items = json.loads(result.stdout or "{}").get("items") or []
    except ValueError as exc:
        return {"error": f"unparseable anarchysubjects JSON: {exc}", "pairs": [], "subjects_scanned": 0}

    pairs = placement_pairs(items)
    return {
        "pairs": pairs,
        "subjects_scanned": len(items),
        "with_namespace": sum(1 for s in items if _lab_namespace(s)),
        "pairs_observed": len(pairs),
    }
