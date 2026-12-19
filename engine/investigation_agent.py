"""Read-only investigation agent — iterative tool-calling for AI analysis.

Uses LLM tool calling to investigate sandbox failures across the RHDP stack.
Every tool is strictly read-only. No mutations, no write verbs, no execution.

The agent loop:
  1. Gets initial evidence (failure class, namespace, cluster)
  2. Calls LLM with available tools
  3. LLM decides which tools to call
  4. Tools execute (read-only) and return results
  5. Results appended to conversation, LLM called again
  6. Repeats until LLM produces a final text answer or max iterations hit

Safety:
  - oc commands: allowlist of read-only verbs only (get, describe, logs, adm top)
  - All output through _redact_sensitive before agent sees it
  - Max 12 iterations (6 when usage optimisation is on), max 270s wall time
  - No oc create/delete/patch/apply/scale/edit
"""

from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import subprocess
import time
from typing import Any, Dict, List, Optional

from engine.oc_runner import (
    FILTER_BLOCKED_FLAGS,
    READ_ONLY_PIPE_COMMANDS,
    has_shell_metacharacters,
    run_pipeline,
    split_pipeline,
)

logger = logging.getLogger("stargate.agent")

# Read-only oc verbs — NEVER add write verbs here
_SAFE_VERBS = frozenset({"get", "describe", "logs", "adm", "api-resources", "whoami"})
_SAFE_ADM = frozenset({"top"})

MAX_ITERATIONS = 12
# The worker in api/app.py fails any investigation still `running` after five
# minutes and gives each batch 300 s before giving up on it, so a self-imposed
# budget above 300 s could never be reached: the row was already marked failed
# while the thread kept working. 270 s makes the agent the binding constraint and
# the sweeper a backstop. Observed completed runs top out at 212 s (p99 169 s),
# so this keeps real headroom rather than truncating work.
MAX_WALL_SECONDS = 270
MAX_OUTPUT_CHARS = 3000
FINAL_REPORT_REQUEST = (
    "Provide the required final analysis with these explicit markdown headings: "
    "Diagnosis, Root Cause, Remediation Strategy, Shadow Remediation, Owner, Verdict, "
    "and Confidence. Confidence must be an integer from 0 to 100. Do not omit any heading."
)


def _usage_optimization_enabled(job_id: str) -> bool:
    """Select a stable percentage of investigations for the usage canary."""
    percent = max(0, min(100, int(os.environ.get("STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT", "10"))))
    if percent == 0:
        return False
    identity = job_id or "unidentified-investigation"
    bucket = int(hashlib.sha256(identity.encode()).hexdigest()[:8], 16) % 100
    return bucket < percent


def _required_evidence_tools(failure_class: str) -> set:
    required = {"oc_read", "query_evaluations", "get_lab_identity", "get_resolution_history"}
    normalized = (failure_class or "").lower()
    if any(term in normalized for term in ("pvc", "volume", "storage", "claim_misbound", "datavolume")):
        required.add("get_storage_diagnosis")
    return required


def _evidence_sufficient(failure_class: str, tool_calls: List[Dict]) -> bool:
    """Require both breadth and the failure-class evidence checklist."""
    names = {call.get("tool") for call in tool_calls}
    return len(tool_calls) >= 5 and _required_evidence_tools(failure_class).issubset(names)

# Shared progress dict — the dashboard endpoint writes a reference here
# so the agent can update tool_calls in real-time for polling
_investigation_progress: Dict[str, Dict] = {}


# ---------------------------------------------------------------------------
# Tool definitions (OpenAI function-calling format)
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "oc_read",
            "description": "Run a read-only oc command against the target cluster. Only get, describe, logs, and adm top are allowed. Always include -n <namespace>. Output is automatically redacted for sensitive data.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The full oc command to run, e.g. 'oc get pods -n sandbox-xxx -o wide' or 'oc logs pod/showroom-xxx -c setup -n sandbox-xxx --tail=50'",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_evaluations",
            "description": "Query StarGate evaluation history for a namespace. Returns recent pass/fail evaluations with failure classes and messages.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace to query"},
                    "limit": {"type": "integer", "description": "Max results to return (default 10)"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_lab_identity",
            "description": "Look up lab identity from the guid in the namespace name. Returns lab display name, AgnosticV config path, AgnosticD governor, owner email, and GitHub URL for the lab config.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_github_file",
            "description": "Fetch a file from a GitHub repo (read-only). Use this to read AgnosticV config files (common.yaml) or AgnosticD role tasks to understand what the lab deploys.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "GitHub repo in owner/name format, e.g. 'rhpds/agnosticv'"},
                    "path": {"type": "string", "description": "File path within the repo, e.g. 'published/openshift-days-ops-track/prod.yaml'"},
                    "branch": {"type": "string", "description": "Branch name (default 'main')"},
                },
                "required": ["repo", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_resolution_history",
            "description": "Look up how previous failures on this namespace or catalog item resolved. Returns resolution type (self_resolved, human_remediated, namespace_recycled), TTR, and what action was taken.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace"},
                    "failure_class": {"type": "string", "description": "Optional: filter to a specific failure class"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pool_status",
            "description": "Check Poolboy resource pool capacity for a catalog item. Returns available slots, min available, ready count, and whether the pool is exhausted.",
            "parameters": {
                "type": "object",
                "properties": {
                    "catalog_item": {"type": "string", "description": "The catalog item slug, e.g. 'ocp4-cluster' or 'zt-ansiblebu'"},
                },
                "required": ["catalog_item"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_provisioning_status",
            "description": "Get overall RHDP provisioning status from Babylon — total subjects, started, failed, failure rate. Also returns stuck teardown and resource leak data.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_labagator_info",
            "description": "Look up lab details from Labagator — the lab catalog system. Returns lab title, ci_name, env_type, deploy mode, components, and session info.",
            "parameters": {
                "type": "object",
                "properties": {
                    "catalog_item": {"type": "string", "description": "The catalog item slug to search for"},
                },
                "required": ["catalog_item"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sandbox_placement",
            "description": "Look up Sandbox API placement for a sandbox namespace. Returns service UUID, owner, resource types, quota, and cloud selector.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_storage_diagnosis",
            "description": "Deep storage diagnostic for a namespace. Returns all PVCs with status, bound PVs, events related to storage (FailedMount, ProvisioningFailed, FailedAttachVolume), and available StorageClasses. Use this for claim_misbound, pvc_binding_failed, and volume_mount_failed investigations.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_reclamation_artifacts",
            "description": "Enumerate left-over artifacts for a tearing-down or reclaimed workload: namespace existence, PVs still bound to it (leaked capacity), sandbox placement state, and reclamation episodes — with concrete reclamation targets. Call this after query_lifecycle_outcomes shows a FAILED or STALLED destroy to find what the workload left behind.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_lifecycle_outcomes",
            "description": "Query provision/reclamation outcome episodes for a workload (provisioning-outcome/v1 and reclamation-outcome/v1): provisioning successes/failures, reclamation completions, failed or stuck teardowns, leaked resources. Call this BEFORE concluding a deleted namespace makes evidence stale — a FAILED destroy-complete episode is itself the finding, not staleness.",
            "parameters": {
                "type": "object",
                "properties": {
                    "namespace": {"type": "string", "description": "The sandbox namespace or lab code"},
                    "days": {"type": "integer", "description": "Lookback window in days (default 14, max 90)"},
                },
                "required": ["namespace"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_recent_changes",
            "description": "GitHub PRs merged in the platform repos and Jira tickets updated recently, optionally correlated to a lab's failure onset. RHDP has no formal change management — this is the change record. Per the Failed Item Triage workflow, ALWAYS check this before concluding a failure is novel: a merged AgnosticV PR or a resolved RHDPOPS/GPTEINFRA ticket in the 72h before onset is often the root cause (documented examples: agnosticv#28356 pin fix, RHDPOPS-24554 account bloat, GPTEINFRA-18139 image pull denied).",
            "parameters": {
                "type": "object",
                "properties": {
                    "lab_code": {"type": "string", "description": "Optional lab code — correlates changes to that lab's failure onset (path-matched PRs, tickets mentioning the lab)"},
                    "lookback_hours": {"type": "integer", "description": "PR lookback window in hours (default 72)"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_cluster_saturation",
            "description": "Cluster capacity saturation correlation: failure-rate spike vs the cluster's own baseline + diverse symptom classes + labs failing here while passing elsewhere. Diverse unrelated failures on ONE cluster usually mean saturation, not multiple bugs — 'chasing five different symptom tickets when the fix is the cluster was full' (validated against the Oct 13-14 2026 ocpv08 incident, RHDPOPS-24544). Check this when failures span multiple labs or unrelated components on the same cluster.",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_hours": {"type": "integer", "description": "Analysis window in hours (default 6, max 48)"},
                    "cluster": {"type": "string", "description": "Optional: focus on one cluster; omit for fleet-wide report"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "Search the documented operational knowledge base: 117-class failure taxonomy (with remediation guidance), RHDP Confluence RCA record (post-mortems, troubleshooting guides, incident write-ups), and the incident-window validation study. This is the documented corpus only; operator-reviewed diagnoses are a separate store and are not searched here. Use this when an error message or symptom matches a possibly-known root cause — documented examples include OVN MTU mismatch, operator channel drift, OLM snapshot staleness, account bloat, SSO 5xx crashes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Error text, symptom, or failure class to look up"},
                },
                "required": ["query"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Tool implementations (ALL read-only)
# ---------------------------------------------------------------------------

def _redact(text: str) -> str:
    """Import and apply the dashboard's redaction function."""
    if not text:
        return text or ""
    try:
        from api.routers.dashboard import _redact_sensitive
        return _redact_sensitive(text)
    except ImportError:
        text = re.sub(r'(password|secret|token|key)\s*[:=]\s*\S+', r'\1: [REDACTED]', text, flags=re.IGNORECASE)
        text = re.sub(r'-----BEGIN [A-Z ]+-----[\s\S]*?-----END [A-Z ]+-----', '[CERTIFICATE REDACTED]', text)
        return text


def _is_safe_oc(cmd: str) -> bool:
    """Validate that an oc command is strictly read-only.

    The command is proposed by the model and can be steered by anything in the
    cluster output it just read, so the string is tokenised and metacharacters
    are refused outright: `oc get pods; curl …` starts with an allowed verb and
    is not a read-only command.
    """
    if not cmd or has_shell_metacharacters(cmd):
        return False
    stages = split_pipeline(cmd)
    if not stages:
        return False
    parts = stages[0]
    if parts[0] != "oc" or len(parts) < 2:
        return False
    verb = parts[1]
    if verb not in _SAFE_VERBS:
        return False
    if verb == "adm" and (len(parts) < 3 or parts[2] not in _SAFE_ADM):
        return False
    for stage in stages[1:]:
        name = stage[0]
        if name not in READ_ONLY_PIPE_COMMANDS:
            return False
        for flag in FILTER_BLOCKED_FLAGS.get(name, ()):
            if flag in stage:
                return False
    return True


def tool_oc_read(command: str, cluster: str, kubeconfig_dir: str) -> str:
    """Execute a read-only oc command."""
    if not _is_safe_oc(command):
        return f"REFUSED: '{command}' is not a read-only command. Only oc get/describe/logs/adm top are allowed."

    kubeconfig = os.path.join(kubeconfig_dir, f"kubeconfig-{cluster}")
    if not os.path.exists(kubeconfig):
        kubeconfig = os.path.join(kubeconfig_dir, "kubeconfig-executor")
    if not os.path.exists(kubeconfig):
        return "ERROR: No kubeconfig available for this cluster"

    try:
        stdout, stderr, returncode = run_pipeline(
            split_pipeline(command), kubeconfig=kubeconfig, timeout=10
        )
        output = stdout.strip() if returncode == 0 else f"ERROR (exit {returncode}): {stderr.strip()}"
        output = _redact(output)
        if len(output) > MAX_OUTPUT_CHARS:
            output = output[:MAX_OUTPUT_CHARS] + "\n... (truncated)"
        return output or "(no output)"
    except subprocess.TimeoutExpired:
        return "ERROR: command timed out (10s limit)"
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_query_evaluations(namespace: str, limit: int = 10) -> str:
    """Query evaluation history from the database."""
    try:
        from db.database import get_session_factory
        from db.models import EvaluationRecord
        factory = get_session_factory()
        db = factory()
        try:
            evals = db.query(EvaluationRecord).filter(
                EvaluationRecord.lab_code == namespace,
            ).order_by(EvaluationRecord.id.desc()).limit(limit).all()

            if not evals:
                return f"No evaluations found for {namespace}"

            lines = [f"Last {len(evals)} evaluations for {namespace}:"]
            for e in evals:
                lines.append(f"  {e.evaluated_at}: {e.outcome} — {e.failure_class or 'none'} | {(e.message or '')[:100]}")
            return "\n".join(lines)
        finally:
            db.close()
    except Exception as e:
        return f"ERROR querying evaluations: {str(e)[:200]}"


def tool_list_reclamation_artifacts(namespace: str, cluster: str = "", kubeconfig_dir: str = "") -> str:
    """Enumerate left-over artifacts for a tearing-down or reclaimed workload.

    The reclamation counterpart of query_lifecycle_outcomes: after a FAILED or
    STALLED destroy, this lists what the workload left behind — namespace
    existence, PVs still bound to it (leaked capacity), sandbox placement
    state, and recorded reclamation episodes — plus the concrete reclamation
    targets an approver could act on.
    """
    import json as _json

    lines = [f"Reclamation artifacts for {namespace} (cluster: {cluster or 'default'}):"]

    # 1. Namespace existence — a lingering namespace after subject deletion
    ns_output = tool_oc_read(f"oc get namespace {namespace} -o name", cluster, kubeconfig_dir)
    ns_exists = namespace in ns_output and "not found" not in ns_output.lower() and "Error" not in ns_output
    lines.append(f"  namespace: {'EXISTS (teardown incomplete)' if ns_exists else 'gone (or never on this cluster)'}")

    # 2. PVs still bound to the namespace — leaked capacity
    leaked = []
    try:
        pv_output = tool_oc_read("oc get pv -o json", cluster, kubeconfig_dir)
        pvs = _json.loads(pv_output)
        for pv in pvs.get("items", []):
            claim = (pv.get("spec") or {}).get("claimRef") or {}
            if claim.get("namespace") == namespace:
                leaked.append({
                    "name": pv.get("metadata", {}).get("name", "?"),
                    "phase": pv.get("status", {}).get("phase", "?"),
                    "capacity": ((pv.get("spec") or {}).get("capacity") or {}).get("storage", "?"),
                })
    except Exception:
        pass
    if leaked:
        lines.append(f"  leaked PVs ({len(leaked)}):")
        for pv in leaked:
            lines.append(f"    {pv['name']} — {pv['phase']}, {pv['capacity']}")
    else:
        lines.append("  leaked PVs: none found")

    # 3. Sandbox placement — is the placement handle still held?
    try:
        placement = tool_get_sandbox_placement(namespace)
        lines.append(f"  sandbox placement: {placement[:200]}")
    except Exception as error:
        lines.append(f"  sandbox placement: unavailable ({str(error)[:80]})")

    # 4. Recorded reclamation episodes for context
    try:
        outcomes = tool_query_lifecycle_outcomes(namespace)
        summary_line = next(
            (line.strip() for line in outcomes.splitlines() if line.strip().startswith("Summary")),
            "no episode summary",
        )
        lines.append(f"  lifecycle episodes: {summary_line[:160]}")
    except Exception:
        lines.append("  lifecycle episodes: unavailable")

    # 5. Concrete reclamation targets for the approver
    targets = [f"reclaim pv {pv['name']}" for pv in leaked]
    if ns_exists:
        targets.append("final namespace cleanup")
    lines.append("  reclamation targets: " + ("; ".join(targets) if targets else "none — workload appears fully reclaimed"))
    return "\n".join(lines)


def tool_query_lifecycle_outcomes(namespace: str, days: int = 14) -> str:
    try:
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import or_
        from db.database import get_session_factory
        from db.models import EvaluationRecord, LabPlacement
        factory = get_session_factory()
        db = factory()
        try:
            window_days = min(max(int(days or 14), 1), 90)
            since = datetime.now(timezone.utc) - timedelta(days=window_days)

            # Teardown episodes are recorded under the Babylon workshop name
            # (LB2144, ZT-ANS-BU-LAB-DEVELOPER-CNV), not the sandbox
            # namespace. Querying by namespace alone returned "no outcome
            # recorded" for teardowns that were observed and recorded
            # (investigation 3380, 10 Dec 2026 — the namespace_missing
            # backlog's root cause). lab_placements holds the join.
            workshop_codes = [
                row[0]
                for row in db.query(LabPlacement.lab_code)
                .filter(LabPlacement.namespace == namespace)
                .distinct()
                .all()
            ]

            matchers = [
                EvaluationRecord.lab_code == namespace,
                EvaluationRecord.lab_code.contains(namespace),
            ] + [EvaluationRecord.lab_code == code for code in workshop_codes]

            episodes = db.query(EvaluationRecord).filter(
                EvaluationRecord.run_id.like("gap-%"),
                EvaluationRecord.evaluated_at > since,
                or_(*matchers),
            ).order_by(EvaluationRecord.evaluated_at.desc()).limit(15).all()

            if not episodes:
                return (
                    f"No lifecycle outcome episodes found for {namespace} in the last "
                    f"{window_days} days. No provision/reclamation outcome is recorded; "
                    "do not infer one."
                )

            lines = [f"Lifecycle outcome episodes for {namespace} (last {window_days} days):"]
            passes = fails = 0
            for e in episodes:
                mark = "PASS" if e.outcome == "pass" else "FAIL"
                if e.outcome == "pass":
                    passes += 1
                else:
                    fails += 1
                # A class-level workshop name (e.g. ZT-ANS-BU-LAB-DEVELOPER-CNV)
                # is shared by every sandbox of that catalog; episodes under it
                # may belong to sibling sandboxes. An exact namespace match, or
                # a per-instance workshop id, is precise.
                scope = (
                    "exact"
                    if e.lab_code == namespace
                    else ("instance" if e.lab_code.startswith("LB") else "class-level (may conflate sibling sandboxes)")
                )
                lines.append(
                    f"  {e.stage_id} | {mark} | {e.failure_class or 'reclaimed'} | "
                    f"under {e.lab_code} [{scope}] | "
                    f"{(e.message or '')[:160]} | {e.evaluated_at}"
                )
            lines.append(f"Summary: {len(episodes)} episodes — {passes} pass, {fails} fail")
            lines.append(
                "Interpretation: a PASS destroy-complete episode means the workload was "
                "reclaimed (teardown succeeded; its evidence is stale). A FAIL "
                "destroy-complete episode (destroy_failed, teardown_stuck, resource_leak_pv) "
                "means the teardown failed, stalled, or leaked resources — that is an "
                "active finding to investigate, not staleness. Episodes under a shared "
                "class-level workshop name cannot be attributed to this exact sandbox."
            )
            return "\n".join(lines)
        finally:
            db.close()
    except Exception as e:
        return f"ERROR querying lifecycle outcomes: {str(e)[:200]}"


def tool_get_lab_identity(namespace: str) -> str:
    """Look up lab identity from LabMapping."""
    try:
        m = re.match(r"^sandbox-([a-z0-9]+)-(.+)$", namespace)
        if not m:
            return f"Cannot extract guid from namespace {namespace}"
        guid = m.group(1)

        from db.database import get_session_factory
        from db.models import LabMapping
        factory = get_session_factory()
        db = factory()
        try:
            lm = db.query(LabMapping).filter(LabMapping.lab_code == f"guid:{guid}").first()
            if not lm:
                return f"No lab mapping found for guid {guid}. Catalog item slug from namespace: {m.group(2)}"

            lines = [
                f"Lab name: {lm.ci_name or 'unknown'}",
                f"Catalog item: {lm.ci_base or 'unknown'}",
                f"AgnosticD governor: {lm.ci_slug or 'unknown'}",
            ]
            if lm.agnosticv_path:
                lines.append(f"AgnosticV config: {lm.agnosticv_path}")
                lines.append(f"GitHub URL: https://github.com/rhpds/agnosticv/tree/main/{lm.agnosticv_path}")
            if lm.owner:
                lines.append(f"Owner: {lm.owner}")
            return "\n".join(lines)
        finally:
            db.close()
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_fetch_github_file(repo: str, path: str, branch: str = "main") -> str:
    """Fetch a file from GitHub (read-only)."""
    import urllib.request
    import ssl

    # Only allow known RHDP repos
    allowed_orgs = {"rhpds", "agnosticd", "redhat-cop"}
    org = repo.split("/")[0] if "/" in repo else ""
    if org not in allowed_orgs:
        return f"REFUSED: Only repos from {allowed_orgs} are allowed, got '{org}'"

    url = f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"
    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
            content = resp.read().decode("utf-8", errors="replace")
            content = _redact(content)
            if len(content) > MAX_OUTPUT_CHARS:
                content = content[:MAX_OUTPUT_CHARS] + "\n... (truncated)"
            return content or "(empty file)"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}: {path} not found in {repo}/{branch}"
    except Exception as e:
        return f"ERROR fetching {url}: {str(e)[:200]}"


def tool_get_resolution_history(namespace: str, failure_class: str = "") -> str:
    """Look up resolution history from the database."""
    try:
        from db.database import get_session_factory
        from db.models import ResolutionRecord
        factory = get_session_factory()
        db = factory()
        try:
            query = db.query(ResolutionRecord).filter(
                ResolutionRecord.lab_code == namespace,
            )
            if failure_class:
                query = query.filter(ResolutionRecord.failure_class == failure_class)
            records = query.order_by(ResolutionRecord.resolved_at.desc()).limit(5).all()

            if not records:
                return f"No resolution history for {namespace}" + (f" / {failure_class}" if failure_class else "")

            lines = [f"Resolution history ({len(records)} records):"]
            for r in records:
                ttr = f"{round(r.ttr_seconds/60, 1)}m" if r.ttr_seconds else "?"
                lines.append(f"  {r.failure_class}: {r.resolution_type} — {r.resolution_action or '?'} (TTR: {ttr})")
            return "\n".join(lines)
        finally:
            db.close()
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_get_pool_status(catalog_item: str) -> str:
    """Check pool capacity from Babylon cache."""
    try:
        from api.routers._shared import _load_latest_babylon
        babylon = _load_latest_babylon()
        if not babylon:
            return "No Babylon data available"

        all_pools = babylon.get("pools", {}).get("all_pools", [])
        matching = [p for p in all_pools if catalog_item.lower() in p.get("name", "").lower()]

        if not matching:
            prov = babylon.get("provisioning", {})
            return f"No pools matching '{catalog_item}'. Platform provisioning: {prov.get('total', 0)} subjects, {prov.get('started', 0)} started, {prov.get('failed', 0)} failed ({prov.get('failure_rate', 0)}%)"

        lines = []
        for p in matching[:5]:
            lines.append(f"Pool {p.get('name', '?')}: available={p.get('available', 0)}, min_available={p.get('min_available', 0)}, ready={p.get('ready', 0)}, total={p.get('total', 0)}")
        return "\n".join(lines)
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_get_provisioning_status() -> str:
    """Get overall provisioning status from Babylon cache."""
    try:
        from api.routers._shared import _load_latest_babylon
        babylon = _load_latest_babylon()
        if not babylon:
            return "No Babylon data available"

        prov = babylon.get("provisioning", {})
        stuck = babylon.get("stuck_teardowns", {})
        leaks = babylon.get("resource_leaks", {})

        lines = [
            f"Provisioning: {prov.get('total', 0)} subjects, {prov.get('started', 0)} started, {prov.get('failed', 0)} failed ({prov.get('failure_rate', 0)}%)",
            f"Stuck teardowns: {stuck.get('stuck_count', stuck.get('stuck', 0))} (threshold {stuck.get('threshold_hours', 2)}h)",
            f"Resource leaks: {leaks.get('orphaned_count', 0)} orphaned PVs ({leaks.get('orphaned_capacity_gi', 0)} Gi)",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_get_labagator_info(catalog_item: str) -> str:
    """Look up lab info from Labagator."""
    try:
        import urllib.request
        labagator_url = os.environ.get("STARGATE_LABAGATOR_URL", "")
        if not labagator_url:
            return "Labagator URL not configured"

        with urllib.request.urlopen(f"{labagator_url}/labs?limit=300", timeout=5) as resp:
            labs = json.loads(resp.read())

        matching = []
        for lab in (labs if isinstance(labs, list) else []):
            ci = lab.get("ci_name") or ""
            slug = ci.split(".", 1)[1] if "." in ci else ci
            if catalog_item.lower() in slug.lower():
                matching.append(lab)

        if not matching:
            return f"No Labagator entry for '{catalog_item}'"

        lines = []
        for lab in matching[:3]:
            lines.append(f"Title: {lab.get('title', '?')}")
            lines.append(f"  ci_name: {lab.get('ci_name', '?')}")
            lines.append(f"  env_type: {lab.get('env_type', '?')}")
            lines.append(f"  status: {lab.get('status', '?')}")
            lines.append(f"  deploy_mode: {lab.get('deploy_mode', '?')}")
            components = lab.get("components", [])
            if components:
                lines.append(f"  components: {len(components)}")
        return "\n".join(lines)
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_get_sandbox_placement(namespace: str) -> str:
    """Look up Sandbox API placement."""
    try:
        m = re.match(r"^sandbox-([a-z0-9]+)-", namespace)
        if not m:
            return f"Cannot extract guid from {namespace}"

        import subprocess as _sp
        # Get serviceUuid from namespace labels
        kubeconfig_dir = os.environ.get("STARGATE_EXECUTOR_KUBECONFIG", "")
        if kubeconfig_dir:
            kubeconfig_dir = os.path.dirname(kubeconfig_dir)

        # Try to find the serviceUuid from LabMapping
        from db.database import get_session_factory
        from db.models import LabMapping
        factory = get_session_factory()
        db = factory()
        try:
            lm = db.query(LabMapping).filter(LabMapping.lab_code == namespace).first()
            if lm:
                lines = [f"Owner: {lm.owner or 'unknown'}"]
                if lm.cloud:
                    lines.append(f"Cloud/comment: {lm.cloud}")
                return "\n".join(lines)

            guid_lm = db.query(LabMapping).filter(LabMapping.lab_code == f"guid:{m.group(1)}").first()
            if guid_lm:
                return f"Lab: {guid_lm.ci_name or '?'}, governor: {guid_lm.ci_slug or '?'}, path: {guid_lm.agnosticv_path or '?'}"

            return f"No Sandbox API data cached for {namespace}"
        finally:
            db.close()
    except Exception as e:
        return f"ERROR: {str(e)[:200]}"


def tool_get_storage_diagnosis(namespace: str, cluster: str = "", kubeconfig_dir: str = "") -> str:
    """Deep storage diagnostic — PVCs, PVs, events, StorageClasses."""
    sections = []
    def _oc(cmd: str) -> str:
        return tool_oc_read(f"oc {cmd}", cluster, kubeconfig_dir)

    sections.append("=== PVCs ===")
    sections.append(_oc(f"get pvc -n {namespace} -o wide"))

    pvc_out = _oc(f"get pvc -n {namespace} -o jsonpath='{{range .items[*]}}{{.metadata.name}} {{.status.phase}}{{\"\\n\"}}{{end}}'")
    for line in pvc_out.strip().split("\n"):
        parts = line.strip().split()
        if len(parts) >= 1 and parts[0]:
            pvc_name = parts[0]
            sections.append(f"\n=== describe pvc/{pvc_name} ===")
            sections.append(_oc(f"describe pvc/{pvc_name} -n {namespace}"))

    sections.append("\n=== Storage Events ===")
    sections.append(_oc(f"get events -n {namespace} --field-selector reason!=Scheduled,reason!=Pulling,reason!=Pulled,reason!=Created,reason!=Started --sort-by=.lastTimestamp"))

    sections.append("\n=== StorageClasses ===")
    sections.append(_oc("get storageclass"))

    result = "\n".join(sections)
    if len(result) > MAX_OUTPUT_CHARS * 2:
        result = result[:MAX_OUTPUT_CHARS * 2] + "\n... (truncated)"
    return result


# ---------------------------------------------------------------------------
# Tool dispatch
# ---------------------------------------------------------------------------

def _dispatch_tool(name: str, args: Dict, cluster: str, kubeconfig_dir: str) -> str:
    """Route a tool call to its implementation."""
    if name == "oc_read":
        return tool_oc_read(args.get("command", ""), cluster, kubeconfig_dir)
    elif name == "query_evaluations":
        return tool_query_evaluations(args.get("namespace", ""), args.get("limit", 10))
    elif name == "get_lab_identity":
        return tool_get_lab_identity(args.get("namespace", ""))
    elif name == "fetch_github_file":
        return tool_fetch_github_file(args.get("repo", ""), args.get("path", ""), args.get("branch", "main"))
    elif name == "get_resolution_history":
        return tool_get_resolution_history(args.get("namespace", ""), args.get("failure_class", ""))
    elif name == "get_pool_status":
        return tool_get_pool_status(args.get("catalog_item", ""))
    elif name == "get_provisioning_status":
        return tool_get_provisioning_status()
    elif name == "get_labagator_info":
        return tool_get_labagator_info(args.get("catalog_item", ""))
    elif name == "get_sandbox_placement":
        return tool_get_sandbox_placement(args.get("namespace", ""))
    elif name == "get_storage_diagnosis":
        return tool_get_storage_diagnosis(args.get("namespace", ""), cluster, kubeconfig_dir)
    elif name == "query_lifecycle_outcomes":
        return tool_query_lifecycle_outcomes(args.get("namespace", ""), args.get("days", 14))
    elif name == "query_recent_changes":
        return tool_query_recent_changes(args.get("lab_code", ""), args.get("lookback_hours", 72))
    elif name == "query_cluster_saturation":
        return tool_query_cluster_saturation(args.get("cluster", "") or cluster, args.get("window_hours", 6))
    elif name == "search_knowledge":
        return tool_search_knowledge(args.get("query", ""))
    elif name == "list_reclamation_artifacts":
        return tool_list_reclamation_artifacts(args.get("namespace", ""), cluster, kubeconfig_dir)
    else:
        return f"Unknown tool: {name}"


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------

AGENT_SYSTEM_PROMPT = """You are a senior Red Hat OpenShift SRE investigating a failure on the RHDP (Red Hat Demo Platform). You have read-only tools to investigate. Use them iteratively to build understanding before giving your final analysis.

Investigation strategy:
1. ALWAYS start with get_lab_identity to understand what lab this sandbox is running
2. Check pod status: oc get pods -n <namespace> -o wide
3. For crashlooping pods: oc logs <pod> -c <container> -n <namespace> --previous --tail=50
4. Use get_lab_identity result to find the AgnosticV config, then fetch_github_file to read it
5. Check resolution history to see if this is a known pattern
6. Check pool status if the issue might be capacity-related
7. Before concluding a failure is novel, call query_recent_changes with the lab code —
   a merged AgnosticV PR or resolved RHDPOPS/GPTEINFRA ticket in the 72h before onset
   is often the root cause (RHDP has no formal change management; this IS the change record)
8. If failures span multiple labs or unrelated components on ONE cluster, call
   query_cluster_saturation — diverse symptoms on one cluster usually mean capacity
   saturation, not multiple bugs
9. Before writing the diagnosis, call search_knowledge with the key error text —
   the team's documented RCA record (Confluence post-mortems, incident validation,
   taxonomy remediation guidance) may already name this root cause
10. For lifecycle tracing (namespace gone, no outcome recorded, "did provision ever start?"):
   query the HUB CLUSTERS where Babylon/Anarchy control plane runs:
   - ocp-us-east-1: the primary hub (babylon-anarchy-0 through 5, babylon-admin)
   - ocp-us-west-2: the events hub (babylon-anarchy-events, summit catalogs)
   Use oc_read with cluster="ocp-us-east-1" or "ocp-us-west-2" to query:
   - oc get anarchysubject -A | grep <guid> (did the subject ever exist? what state?)
   - oc get resourceclaim -A | grep <guid> (who requested it, what pool?)
   - oc get anarchyrun -A -l anarchy.gpte.redhat.com/subject=<subject-name>
   These clusters hold the AUTHORITATIVE lifecycle state — a missing namespace on a
   provisioning cluster does NOT mean the workload never existed

Failure-class playbooks (follow EVERY step — do not stop early):
- pods_crashlooping: Check which container is failing (init or main), get its logs, find the GIT_REPO_URL env var — that's where the fix goes
- quota_exceeded: Check oc get resourcequota -n <namespace>, identify which resource is exhausted, check if the lab config requests too much
- pvc_binding_failed / claim_misbound:
  1. oc get pvc -n <namespace> — find Pending/Lost PVCs
  2. oc describe pvc/<name> -n <namespace> — read events for scheduling/binding errors
  3. oc get events -n <namespace> --sort-by=.lastTimestamp — look for ProvisioningFailed, FailedAttachVolume, FailedMount
  4. oc get storageclass — check if the requested StorageClass exists and is default
  5. oc get pv | grep <pvc-name> — check if a PV was provisioned but stuck
  6. get_lab_identity + fetch_github_file — read the lab config to see what storage it requests
  7. get_resolution_history — check if this is a known self-resolving pattern
- scheduling_failed: Check oc get events for FailedScheduling, look at resource requests vs node capacity
- sync_failed: Check oc get events for ReconcileError, look at operator status
- readiness_probe_failed: Usually transient during provisioning — check namespace age and whether the pod eventually becomes ready
- image_pull_backoff: Check image name and pull secret configuration

IMPORTANT: You must use at least 5 tool calls before producing your final analysis. Shallow investigations (< 5 tool calls) miss root causes. If you think you have the answer early, verify it with additional tools before concluding.

Your final analysis MUST include:
1. **Diagnosis**: What is failing and why (quote specific error messages)
2. **Root Cause**: Name the specific component — container image, Ansible role, config file
3. **Remediation Strategy**: What should be done to fix this — one of:
   a. A link to the code that needs changing: "Fix in https://github.com/rhpds/agnosticv/tree/main/<path>"
   b. "Watch and wait — this self-resolves in X minutes based on history"
   c. "Escalate to platform team — cluster-level issue"
4. **Shadow Remediation** (what I would do if allowed):
   List the exact commands to fix this NOW, step by step. Include:
   - The specific oc/kubectl commands (patch, delete, scale, apply, etc.)
   - What each command does and why
   - The expected outcome after execution
   - Any risks or blast radius concerns
   Format each command as a code block so operators can copy-paste.
   If the fix requires a code change (not a cluster command), describe the exact file edit in the AgnosticV/AgnosticD repo.
   This section is for human review only — these commands are NOT executed automatically.
5. **Owner**: Who should fix this (from the lab identity owner field)
6. **Verdict**: Exactly one of these words:
   - TRANSIENT — this failure self-resolves during normal provisioning, no action needed
   - ACTIONABLE — this is a real bug that needs a human fix
   - UNKNOWN — insufficient evidence to determine
7. **Confidence**: A calibrated integer from 0 to 100 reflecting confidence in
   the diagnosis. Use a lower score when evidence is stale, incomplete, or only
   indirectly supports the conclusion.

Rules:
- Your investigation tools are read-only. The Shadow Remediation section documents what a human operator COULD run to fix the issue — these are never auto-executed.
- If the target namespace no longer exists, call query_lifecycle_outcomes before concluding anything. A PASS destroy-complete episode (reclaimed) means teardown succeeded and the evidence is stale — the verdict must be TRANSIENT.
- A FAIL destroy-complete episode (destroy_failed, teardown_stuck, resource_leak_pv) is itself the finding: the teardown failed, stalled, or leaked resources, so the investigation targets the failed reclamation and its residual resources — and the verdict is ACTIONABLE.
- A missing namespace is NOT evidence that teardown succeeded. With no lifecycle outcome recorded you cannot distinguish "the lab went home" from "the destroy job failed and the namespace is gone", and a vanished namespace is exactly what a failed destroy leaves behind (measured 2026-12-18: 61% of production destroy jobs failed). Do not answer TRANSIENT from absence alone. Answer UNKNOWN — what you did not observe is not what happened — unless you have positive evidence, and then cite it: a failed/error/canceled destroy job, an AnarchySubject in destroy-failed/destroy-error, a leaked PV, or a failure you observed live through a tool.
- Never infer an active cluster-wide fault, and never recommend destructive cluster/PVC/controller changes, without current corroborating evidence.
- NEVER echo passwords, tokens, or credentials — they are automatically redacted
- NEVER suggest oc commands for Babylon CRDs (resourceclaim, anarchysubject) — those don't exist on workload clusters
- ALWAYS include the AgnosticV config URL when available — that's where lab developers fix issues
- If the GIT_REPO_URL env var is visible in pod describe output, that's the lab's source repo — link to it"""


def run_investigation(
    namespace: str,
    cluster: str,
    failure_class: str,
    initial_evidence: str,
    kubeconfig_dir: str = "",
    model: str = "",
    db=None,
    job_id: str = "",
) -> Dict[str, Any]:
    from engine.adjudication import adjudicate, enabled
    started = time.monotonic()
    captured = [] if enabled() and db is not None and job_id and cluster.lower() != "ocpv06" else None
    result = _run_investigation(namespace, cluster, failure_class, initial_evidence,
                                kubeconfig_dir, model, db, job_id, evidence_sink=captured)
    if captured is not None and result.get("analysis") and not result.get("error"):
        try:
            result["adjudication"] = adjudicate(db, job_id, result["analysis"],
                                               _redact(initial_evidence), captured,
                                               wall_budget=max(0, 280 - (time.monotonic() - started)))
        except Exception:
            db.rollback()
            logger.warning("Adjudication unavailable; original investigation preserved")
            result["adjudication"] = {"status": "needs_human_review", "reason": "adjudication_unavailable"}
        review = result["adjudication"]
        summary = ["\n\n### Model adjudication — review only",
                   f"Status: {review['status']}. Human verification is still required."]
        validations = (review.get("models") or {}).get("review_validation") or []
        valid_slots = [n for n, entry in enumerate(validations, 1) if entry.get("valid")]
        for n, blind in enumerate(review.get("reviews") or []):
            slot = valid_slots[n] if n < len(valid_slots) else n + 1
            summary.append(f"Blind reviewer {slot}: {blind['verdict']} ({blind['confidence']}% model confidence).")
        for n, entry in enumerate(validations, 1):
            if not entry.get("valid"):
                summary.append(f"Blind reviewer {n} ({entry['model']}): validation failed ({entry.get('error', 'unknown')}).")
        judge = review.get("judge") or {}
        if judge:
            summary.append(f"Judge: {judge['decision']}. {judge['rationale']}")
        elif review.get("reason"):
            summary.append(f"Reason: {review['reason']}.")
        summary.append("No remediation was executed. Model agreement is not verified accuracy.")
        result["analysis"] += "\n".join(summary)
        # The adjudication digest covers the frozen evidence plus the analysis,
        # so it is a real evidence hash; pass it through for the stored row.
        if isinstance(review, dict) and review.get("evidence_hash"):
            result["evidence_hash"] = review["evidence_hash"]
    return result


def _spent(result: Optional[Dict[str, Any]]) -> float:
    """Cost of one LLM call, as reported by the API layer.

    Returns 0.0 when the provider did not report usage (or pricing is
    unavailable), so a partial total is never mistaken for a complete one —
    the caller stores whatever it accumulated and the field stays NULL only
    when nothing at all was priced.
    """
    return (((result or {}).get("usage") or {}).get("cost_estimate") or 0.0)


# A final report shorter than this, and lacking both a root cause and a
# verdict, is a non-answer: the model narrating that it needs more evidence
# rather than producing the report the system prompt asked for. Production
# held 17 of 189 investigations (9%) like this — 98 to 391 characters of
# "I need more data before I can write a complete analysis" — all stored as
# `status='complete'`, because the finalisation retry fired only on empty
# text and a non-answer is not empty. Real reports average ~5.8k characters
# and the shortest substantive one is above 1.5k, so the floor is conservative.
INCOMPLETE_ANALYSIS_FLOOR = 600


def analysis_is_incomplete(text: str) -> bool:
    """True when the final text is a non-answer rather than an investigation report.

    A short report still counts as complete if it explicitly states both a root
    cause and a verdict — length alone is not the contract, the report is.
    """
    stripped = (text or "").strip()
    if len(stripped) >= INCOMPLETE_ANALYSIS_FLOOR:
        return False
    lowered = stripped.lower()
    return not ("root cause" in lowered and "verdict" in lowered)


def _retry_final_report(
    initial_evidence: str,
    messages: List[Dict],
    use_model: str,
    final_max_tokens: int,
    db,
) -> tuple:
    """Re-ask for the final report against a compact, text-only transcript.

    Two backends behaviours need this: some return `finish_reason=tool_calls`
    with no text after a tool-heavy conversation even when no tools are
    offered, and some return a one-line narration instead of the report. Both
    are retried here, over the collected tool output, without the tool loop.

    Returns (text, cost, error).
    """
    from api.llm import call_llm

    full_tool_results = [
        message.get("content", "")
        for message in messages
        if message.get("role") == "tool" and message.get("content")
    ]
    evidence_summary = "\n\n--- Tool result ---\n".join(full_tool_results)
    # Keep the retry within common model context windows while preserving
    # substantially more evidence than the UI-oriented result previews.
    evidence_summary = evidence_summary[-60000:]
    retry = call_llm(
        endpoint="agent-investigation-final-retry",
        messages=[
            {"role": "system", "content": AGENT_SYSTEM_PROMPT},
            {"role": "user", "content": (
                f"Produce the final investigation report now. Do not call tools.\n\n"
                f"Initial evidence:\n{initial_evidence}\n\n"
                f"Collected tool evidence:\n{evidence_summary}"
            )},
        ],
        model=use_model,
        max_tokens=final_max_tokens,
        temperature=0.2,
        timeout=90,
        db=db,
    )
    text = retry.get("content") or ""
    error = None if retry.get("success") else retry.get("error")
    return text, _spent(retry), error


def _finalize_report(
    final_text: str,
    initial_evidence: str,
    messages: List[Dict],
    use_model: str,
    final_max_tokens: int,
    db,
    error: Optional[str] = None,
) -> tuple:
    """Apply the incomplete-report contract to one finalisation answer.

    Returns ``(text, retry_cost, error)``. A short narration ("Let me gather
    more evidence before concluding…") is re-asked once over the collected tool
    output; if the retry is also a non-answer the run is stored as an error, not
    as a complete diagnosis.

    Every finalisation path must go through here. The usage canary used to
    accept any non-empty text as the report and assert ``evidence_sufficient``,
    so 135 of its 160 stored rows (84%) were ~346 characters of progress
    narration with no verdict — and the adjudicator was then paid to review
    them as if a diagnosis had been made.
    """
    if not analysis_is_incomplete(final_text):
        return final_text, 0.0, error
    text, retry_cost, retry_error = _retry_final_report(
        initial_evidence, messages, use_model, final_max_tokens, db,
    )
    if analysis_is_incomplete(text) and not retry_error:
        retry_error = "LLM returned an incomplete final analysis"
    return text, retry_cost, retry_error


def _price_usage(usage: Dict[str, Any], model: str = "") -> Optional[float]:
    """Attach the local price estimate to a provider usage dict, and return it.

    The provider reports tokens but not money, so every consumer that wants a
    cost has to price it. Doing that here — once, on the dict that is returned
    to the agent — keeps the value stored on the metric row and the value the
    agent accumulates identical. Before, the metric was priced inside a
    `finally` and the agent's copy was not, so `_spent()` read a missing key,
    `total_cost` stayed 0.0 and `investigations.cost_estimate` was NULL on
    every tool-calling round, which is where the bulk of agent spend happens.

    Pricing goes through `api.llm.estimate_cost` so it uses the same per-model
    rate as the metric row. Both used to apply a flat $0.003/$0.006 per 1K
    regardless of model, which under-reported the agent's Sonnet output tokens
    by several times.
    """
    from api.llm import estimate_cost

    cost = estimate_cost(model, usage.get("prompt_tokens"), usage.get("completion_tokens"))
    if cost is not None:
        usage["cost_estimate"] = cost
    return cost


def _run_investigation(
    namespace: str,
    cluster: str,
    failure_class: str,
    initial_evidence: str,
    kubeconfig_dir: str = "",
    model: str = "",
    db=None,
    job_id: str = "",
    evidence_sink=None,
) -> Dict[str, Any]:
    """Run the investigation agent loop.

    Returns {"analysis": str, "tool_calls": list, "iterations": int, "error": str|None}
    """
    from api.llm import call_llm, LLM_MODEL, LLM_URL

    if not LLM_URL:
        return {"analysis": "", "tool_calls": [], "iterations": 0, "error": "LLM not configured"}

    if not kubeconfig_dir:
        kubeconfig_dir = str(os.path.dirname(os.path.dirname(__file__))) + "/secrets"

    use_model = model or os.environ.get("STARGATE_AGENT_MODEL", LLM_MODEL)
    usage_optimized = _usage_optimization_enabled(job_id)
    max_iterations = 6 if usage_optimized else MAX_ITERATIONS
    selection_max_tokens = 1600 if usage_optimized else 2400
    final_max_tokens = 3000 if usage_optimized else 4000

    messages: List[Dict] = [
        {"role": "system", "content": AGENT_SYSTEM_PROMPT},
        {"role": "user", "content": f"Investigate this failure:\n\nNamespace: {namespace}\nCluster: {cluster}\nFailure class: {failure_class}\n\n{initial_evidence}"},
    ]

    all_tool_calls = []
    total_cost = 0.0
    start_time = time.time()

    for iteration in range(max_iterations):
        if time.time() - start_time > MAX_WALL_SECONDS:
            logger.warning("Agent hit wall time limit (%ds)", MAX_WALL_SECONDS)
            break

        # Call LLM with tools
        result = _call_llm_with_tools(
            messages=messages,
            tools=TOOLS,
            model=use_model,
            max_tokens=selection_max_tokens,
            temperature=0.2,
            timeout=60,
            db=db,
        )
        total_cost += _spent(result)

        if not result.get("success"):
            # Retry once before falling back
            logger.info("Tool call failed (%s), retrying...", result.get("error", "")[:100])
            time.sleep(2)
            result = _call_llm_with_tools(
                messages=messages, tools=TOOLS, model=use_model,
                max_tokens=selection_max_tokens, temperature=0.2, timeout=45,
                db=db,
            )
            total_cost += _spent(result)
        if not result.get("success"):
            logger.info("Tool calling failed after retry, falling back to single-shot with %s", use_model)
            fallback = call_llm(
                endpoint="agent-investigation",
                messages=messages,
                model=use_model,
                max_tokens=final_max_tokens,
                temperature=0.2,
                timeout=45,
                db=db,
            )
            total_cost += _spent(fallback)
            final_text, retry_cost, final_error = _finalize_report(
                fallback.get("content") or "", initial_evidence, messages,
                use_model, final_max_tokens, db,
                error=None if fallback.get("success") else fallback.get("error"),
            )
            total_cost += retry_cost
            return {
                "analysis": _redact(final_text),
                "tool_calls": all_tool_calls,
                "iterations": iteration + 1,
                "error": final_error,
                "fallback": True,
                "usage_optimized": usage_optimized,
                "evidence_sufficient": _evidence_sufficient(failure_class, all_tool_calls),
                "cost_estimate": total_cost or None,
            }

        response_message = result.get("message", {})
        tool_calls_in_response = response_message.get("tool_calls", [])

        if not tool_calls_in_response:
            # No tool calls — LLM produced final answer
            final_text = response_message.get("content") or ""
            finalization_retry = analysis_is_incomplete(final_text)
            # A short narration ("I need more data…") is not a report. Ask
            # again over the evidence collected so far; if that is also a
            # non-answer the row is stored with an error instead of being
            # counted as a complete diagnosis.
            final_text, retry_cost, final_error = _finalize_report(
                final_text, initial_evidence, messages, use_model, final_max_tokens, db,
            )
            total_cost += retry_cost
            return {
                "analysis": _redact(final_text),
                "tool_calls": all_tool_calls,
                "iterations": iteration + 1,
                "error": final_error,
                "fallback": finalization_retry,
                "usage_optimized": usage_optimized,
                "evidence_sufficient": _evidence_sufficient(failure_class, all_tool_calls),
                "cost_estimate": total_cost or None,
            }

        # Process tool calls
        messages.append(response_message)

        for tc in tool_calls_in_response:
            fn_name = tc.get("function", {}).get("name", "")
            fn_args_raw = tc.get("function", {}).get("arguments", "{}")
            tc_id = tc.get("id", "")

            try:
                fn_args = json.loads(fn_args_raw) if isinstance(fn_args_raw, str) else fn_args_raw
            except json.JSONDecodeError:
                fn_args = {}

            logger.info("Agent tool call: %s(%s)", fn_name, json.dumps(fn_args)[:100])

            tool_result = _dispatch_tool(fn_name, fn_args, cluster, kubeconfig_dir)
            if evidence_sink is not None:
                evidence_sink.append(_redact(tool_result))
            tc_entry = {
                "tool": fn_name,
                "args": fn_args,
                "result_preview": tool_result[:200],
                "iteration": iteration,
            }
            all_tool_calls.append(tc_entry)

            # Update progress file for cross-pod polling
            if job_id:
                try:
                    from api.routers.dashboard import _save_investigation
                    _save_investigation(job_id, {"status": "running", "tool_calls": list(all_tool_calls), "analysis": None, "error": None})
                except Exception:
                    pass

            context_result = tool_result
            if usage_optimized and len(context_result) > 1500:
                context_result = context_result[:1500] + "\n... (context compacted)"
            messages.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": context_result,
            })

        if usage_optimized and _evidence_sufficient(failure_class, all_tool_calls):
            messages.append({"role": "user", "content": FINAL_REPORT_REQUEST})
            final = call_llm(
                endpoint="agent-investigation-final-canary",
                messages=messages,
                model=use_model,
                max_tokens=final_max_tokens,
                temperature=0.2,
                timeout=90,
                db=db,
            )
            final_text = final.get("content") or ""
            total_cost += _spent(final)
            finalization_retry = analysis_is_incomplete(final_text)
            final_text, retry_cost, final_error = _finalize_report(
                final_text, initial_evidence, messages, use_model, final_max_tokens, db,
                error=None if final.get("success") else final.get("error"),
            )
            total_cost += retry_cost
            return {
                "analysis": _redact(final_text),
                "tool_calls": all_tool_calls,
                "iterations": iteration + 1,
                "error": final_error,
                "fallback": finalization_retry,
                "usage_optimized": True,
                "evidence_sufficient": _evidence_sufficient(failure_class, all_tool_calls),
                "cost_estimate": total_cost or None,
            }

    # Max iterations reached — ask for final summary
    messages.append({"role": "user", "content": "You've used all your investigation steps. " + FINAL_REPORT_REQUEST})
    final = call_llm(
        endpoint="agent-investigation-final",
        messages=messages,
        model=use_model,
        max_tokens=final_max_tokens,
        temperature=0.2,
        timeout=90,
        db=db,
    )
    final_text = final.get("content") or ""
    total_cost += _spent(final)
    finalization_retry = analysis_is_incomplete(final_text)
    # Covers both the backend that answers the final call with
    # finish_reason=tool_calls and no text, and the one that answers with a
    # one-line narration instead of the report. Retry over a compact,
    # text-only transcript.
    final_text, retry_cost, final_error = _finalize_report(
        final_text, initial_evidence, messages, use_model, final_max_tokens, db,
        error=None if final.get("success") else final.get("error"),
    )
    total_cost += retry_cost
    return {
        "analysis": _redact(final_text),
        "tool_calls": all_tool_calls,
        "iterations": max_iterations,
        "error": final_error,
        "fallback": finalization_retry,
        "usage_optimized": usage_optimized,
        "evidence_sufficient": _evidence_sufficient(failure_class, all_tool_calls),
        "cost_estimate": total_cost or None,
    }


# ---------------------------------------------------------------------------
# LLM call with tools support
# ---------------------------------------------------------------------------

def _call_llm_with_tools(
    messages: List[Dict],
    tools: List[Dict],
    model: str = "",
    max_tokens: int = 2400,
    temperature: float = 0.2,
    timeout: int = 30,
    db=None,
) -> Dict:
    """Call LLM with tool definitions. Returns the full message object including tool_calls.

    Tool-loop calls are metered like every other LLM call (endpoint
    agent-investigation-tools): they were previously invisible to the
    cost/latency instrumentation despite being the bulk of agent spend.
    """
    import ssl
    import time as _time
    import urllib.request as urllib_req

    from api.llm import LLM_URL, LLM_API_KEY, LLM_MODEL, SSL_VERIFY

    use_model = model or LLM_MODEL

    payload = {
        "model": use_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "tools": tools,
        "tool_choice": "auto",
    }

    body = json.dumps(payload).encode()

    ssl_ctx = ssl.create_default_context()
    if not SSL_VERIFY:
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

    req = urllib_req.Request(
        LLM_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {LLM_API_KEY}",
        },
    )

    started = _time.time()
    success = False
    usage = {}
    error_message = None
    choices: list = []
    try:
        resp = urllib_req.urlopen(req, timeout=timeout, context=ssl_ctx)
        data = json.loads(resp.read())
        choices = data.get("choices", [{}])
        message = choices[0].get("message", {}) if choices else {}
        usage = data.get("usage", {}) or {}
        _price_usage(usage, use_model)
        success = True
        return {"success": True, "message": message, "usage": usage}
    except Exception as e:
        error_message = str(e)[:500]
        logger.warning("LLM tool call failed: %s", str(e)[:200])
        return {"success": False, "error": str(e)[:200], "message": {}, "usage": usage}
    finally:
        latency_ms = int((_time.time() - started) * 1000)
        if db is not None:
            try:
                from datetime import datetime, timezone
                from db.models import LLMMetric
                prompt_tokens = usage.get("prompt_tokens")
                completion_tokens = usage.get("completion_tokens")
                cost_estimate = usage.get("cost_estimate")
                metric = LLMMetric(
                    endpoint="agent-investigation-tools",
                    model=use_model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=usage.get("total_tokens"),
                    cost_estimate=cost_estimate,
                    latency_ms=latency_ms,
                    success=success,
                    finish_reason=(choices[0].get("finish_reason") if choices and success else None),
                    error_type=None if success else "tool_call_error",
                    error_message=error_message,
                    called_at=datetime.now(timezone.utc),
                )
                db.add(metric)
                db.commit()
            except Exception as metric_error:
                logger.debug("Failed to persist tool-call metric: %s", metric_error)


def tool_query_recent_changes(lab_code: str = "", lookback_hours: int = 72) -> str:
    """Recent GitHub PRs and Jira tickets, optionally correlated to a lab's onset."""
    try:
        from engine.github_changes import correlate_changes_for_lab, list_recent_changes
        from engine.jira_changes import correlate_issues_for_lab, list_recent_incidents

        if lab_code:
            from db.database import get_session_factory
            factory = get_session_factory()
            db = factory()
            try:
                prs = correlate_changes_for_lab(db, lab_code, lookback_hours=lookback_hours)
                issues = correlate_issues_for_lab(
                    db, lab_code, lookback_hours=max(lookback_hours * 2, 168)
                )
            finally:
                db.close()
            lines = [f"Change correlation for {lab_code} (failure onset: {prs.get('onset') or 'not determined'}):"]
            lines.append(f"  PRs merged in {lookback_hours}h before onset: {prs['prs_merged_in_window']} "
                         f"({prs['lab_specific_changes']} lab-path match, {prs['fleet_wide_changes']} fleet-wide)")
            for pr in prs.get("changes", [])[:10]:
                match = ", ".join(pr.get("matching_files", [])[:3]) or pr.get("correlation", "")
                lines.append(f"    {pr['repo']}#{pr['number']} [{pr.get('correlation')}] {pr['title'][:65]} "
                             f"(merged {pr['merged_at'][:16]} by {pr['author']}) {match[:80]}")
            if not prs.get("changes"):
                lines.append(f"    {prs.get('note', 'no matching PRs')}")
            if issues.get("issues"):
                lines.append(f"  Jira issues mentioning this lab ({len(issues['issues'])}):")
                for i in issues["issues"][:10]:
                    align = "; ".join(i.get("alignment", [])) or "no temporal alignment"
                    lines.append(f"    {i['key']} [{i['status']}] {i['summary'][:60]} — {align}")
            else:
                lines.append(f"    Jira: {issues.get('note', 'no matching tickets')}")
            return "\n".join(lines)

        prs = list_recent_changes(hours=lookback_hours)
        incidents = list_recent_incidents(hours=max(lookback_hours, 168))
        lines = [f"Recent changes (PRs last {lookback_hours}h, tickets last 7d):"]
        for pr in prs.get("merged_prs", [])[:12]:
            lines.append(f"    {pr['repo']}#{pr['number']} {pr['title'][:70]} (merged {pr['merged_at'][:16]})")
        for i in incidents.get("issues", [])[:12]:
            lines.append(f"    {i['key']} [{i['status']}] {i['summary'][:65]}")
        if not prs.get("merged_prs"):
            lines.append("    GitHub: no merged PRs in window (or API unavailable)")
        if not incidents.get("issues"):
            lines.append("    Jira: no updated tickets (or credentials not configured)")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — tool must never crash the agent loop
        return f"change query failed: {e}"


def tool_query_cluster_saturation(cluster: str = "", window_hours: int = 6) -> str:
    """Saturation correlation for one cluster or the whole fleet."""
    try:
        from engine.cluster_saturation import detect_cluster_saturation
        from db.database import get_session_factory
        factory = get_session_factory()
        db = factory()
        try:
            report = detect_cluster_saturation(db, window_hours=min(max(int(window_hours or 6), 1), 48))
        finally:
            db.close()

        lines = [f"Cluster saturation report (last {report['window']['hours']}h vs "
                 f"{report['baseline_days']}d baseline, {report['clusters_analyzed']} clusters):"]
        if not report["saturated_clusters"]:
            lines.append("  No clusters show the saturation signature.")
        for c in report["saturated_clusters"]:
            entry = next(x for x in report["clusters"] if x["cluster"] == c)
            rs, sd, ld = entry["signals"]["rate_spike"], entry["signals"]["symptom_diversity"], entry["signals"]["lab_differential"]
            lines.append(f"  {c}: {entry['severity']} (confidence {entry['confidence']})")
            lines.append(f"    failure rate {rs['window_rate']:.1%} vs {rs['baseline_rate']:.1%} baseline "
                         f"({rs['rate_multiplier_observed']}x via {rs['path']})")
            lines.append(f"    {sd['distinct_failure_classes']} distinct failure classes; "
                         + ", ".join(f"{t['class']} ({t['count']})" for t in sd["top_classes"][:4]))
            lines.append(f"    {ld['divergent_lab_count']} labs failing here while passing elsewhere")
            lines.append(f"    {entry.get('interpretation', '')[:220]}")
        lines.append("  If saturated: check node memory/NotReady, disable the cluster in the catalog, "
                     "let the queue drain. Do NOT chase individual symptom failures.")
        if cluster:
            focused = [c for c in report["clusters"] if c["cluster"] == cluster]
            if focused:
                c = focused[0]
                rs = c["signals"]["rate_spike"]
                lines.append(f"  Focused — {cluster}: severity={c['severity']} saturated={c['saturated']} "
                             f"rate={rs['window_rate']:.1%} vs {rs['baseline_rate']:.1%} baseline, "
                             f"diversity={c['signals']['symptom_diversity']['distinct_failure_classes']} classes, "
                             f"differential={c['signals']['lab_differential']['divergent_lab_count']} labs")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001
        return f"saturation query failed: {e}"


_knowledge_cache: list = []


def tool_search_knowledge(query: str) -> str:
    """Retrieve documented root causes and guidance from the knowledge corpus."""
    try:
        from engine.stargate_qa import _knowledge_corpus, _retrieve

        global _knowledge_cache
        if not _knowledge_cache:
            _knowledge_cache = _knowledge_corpus()

        hits = _retrieve(query, _knowledge_cache, k=4)
        if not hits:
            return f"No documented knowledge matches '{query[:80]}'."
        lines = [f"Knowledge base results for '{query[:60]}':"]
        for h in hits:
            source = h.get("source", "?")
            text = (h.get("text") or "").strip()
            lines.append(f"  [{source[:70]}]")
            lines.append(f"    {text[:450]}")
        lines.append("  Sources prefixed 'taxonomy:' are failure classes with remediation guidance; "
                     "'confluence/' are the team's documented RCA; 'incident-validation' is the "
                     "retrospective validation study.")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001
        return f"knowledge search failed: {e}"
