"""Observe the (namespace, lab code) pair for each live AnarchySubject.

Read-only, like the rest of the Babylon collectors: no writes to the cluster,
and nothing from `provision_data` is read (it holds lab credentials). That last
part is enforced by the query, not by discipline: the collector asks the API
server for three fields via a go-template instead of pulling the objects.

Measured on production 2026-12-09, three runs each, output written to disk:

| Query | Wall clock | Response |
|---|---|---|
| `-o json` | 57.9–63.4 s | 93.5 MB |
| `-o go-template=…` | 66.8–72.9 s | 209 KB |

The projection is **not faster** — it is a few seconds slower, because the API
server renders text for 2,879 objects. It is 446× smaller, and that is the
point twice over: the full response carries every lab credential in the
cluster through this process to read a namespace, and holding it in memory
OOM-killed the worker's 2 Gi container (exit 137, restarted 20:04:38 on
2026-12-09) during a probe. A three-minute loop cannot afford either.

It is also the slowest single call in that loop: ~70 s of the 180 s interval
either way, and `collect_provision_summary` lists the same subjects a second
time (as table output) a few steps earlier. One fetch feeding both consumers
would be the right follow-up; it is not this change, which has to keep the two
collectors independent to stay reviewable.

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


def _clean_namespace(value) -> str:
    """A job var's value if it names a lab namespace, else ``""``.

    go-template renders a missing key as the literal ``<no value>``, which is
    truthy and would otherwise be stored as a namespace — and a placement whose
    namespace is ``<no value>`` can never match an evaluation, so it would be a
    row that silently can never fire.
    """
    if not value or not isinstance(value, str):
        return ""
    if value == "<no value>" or value.startswith(_CONTROL_PLANE_PREFIXES):
        return ""
    return value


def _lab_namespace(subject: dict) -> str:
    spec_vars = ((subject.get("spec") or {}).get("vars") or {})
    job_vars = spec_vars.get("job_vars") or {}
    for key in _NAMESPACE_KEYS:
        namespace = _clean_namespace(job_vars.get(key))
        if namespace:
            return namespace
    return ""


def placement_pairs_from_rows(rows: Iterable[Tuple[str, str, str]]) -> List[Tuple[str, str]]:
    """Distinct (namespace, lab code) pairs from `oc`'s three-column output.

    Columns are subject name, `sandbox_openshift_namespace`, `namespace`. Same
    rules as `placement_pairs`: no namespace or no recognizable code means the
    subject is skipped, because a guessed code would let a reclaim excuse the
    wrong lab. Sorted so the output is stable in tests and logs.
    """
    pairs = set()
    for name, sandbox_ns, legacy_ns in rows:
        namespace = _clean_namespace(sandbox_ns) or _clean_namespace(legacy_ns)
        if not namespace:
            continue
        code = lab_code_from_subject_name(name)
        if not code:
            continue
        pairs.add((namespace, code))
    return sorted(pairs)


def placement_pairs(subjects: Iterable[dict]) -> List[Tuple[str, str]]:
    """Distinct (namespace, lab code) pairs observed in a list of subjects.

    The dict form of `placement_pairs_from_rows`, kept because it is how the
    pair is described everywhere else — the two identifiers live inside one
    object, and `_lab_namespace` reads that shape.
    """
    rows = (
        (
            (subject.get("metadata") or {}).get("name", ""),
            _lab_namespace(subject),
            "",
        )
        for subject in subjects
    )
    return placement_pairs_from_rows(rows)


#: The query the collector runs. Three fields per subject, tab separated; the
#: API server does the projection so the response never contains
#: `spec.vars.provision_data` (lab credentials). A missing map key renders as
#: `<no value>`, which `_clean_namespace` discards.
_QUERY_TEMPLATE = (
    '{{range .items}}{{.metadata.name}}{{"\\t"}}'
    '{{index .spec.vars.job_vars "sandbox_openshift_namespace"}}{{"\\t"}}'
    '{{index .spec.vars.job_vars "namespace"}}{{"\\n"}}{{end}}'
)

_QUERY_ARGS = ["get", "anarchysubjects", "-A", "-o", "go-template=" + _QUERY_TEMPLATE]


def _rows_from_output(text: str) -> List[Tuple[str, str, str]]:
    rows = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        # A row is name + two namespace candidates. Anything else is a shape we
        # did not ask for; skipping it costs one placement, and inventing a
        # namespace costs correctness.
        if len(parts) != 3:
            continue
        rows.append((parts[0], parts[1], parts[2]))
    return rows


def collect_placements(kubeconfig: str = "", timeout: int = 90) -> Dict:
    """Read AnarchySubjects and return the observed placement pairs.

    Mirrors `collectors.cleanup.collect_stuck_teardowns`: the `-A` query over
    the whole control plane is slow (thousands of subjects, ~70 s measured), so
    the timeout is generous and the caller is a background loop that nothing
    blocks on.

    Returns a dict rather than raising, so one unreachable control plane logs a
    warning and leaves the last known pairs in place instead of clearing them.
    """
    env = {**os.environ}
    if kubeconfig:
        env["KUBECONFIG"] = kubeconfig
    try:
        result = subprocess.run(
            ["oc", *_QUERY_ARGS],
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

    rows = _rows_from_output(result.stdout)
    pairs = placement_pairs_from_rows(rows)
    return {
        "pairs": pairs,
        "subjects_scanned": len(rows),
        "with_namespace": sum(
            1 for _, sandbox_ns, legacy_ns in rows
            if _clean_namespace(sandbox_ns) or _clean_namespace(legacy_ns)
        ),
        "pairs_observed": len(pairs),
    }
