"""StarGate MCP server — read-only platform intelligence for any agent.

Exposes the platform's query surfaces as MCP tools over Streamable HTTP at
/mcp (stateless, so any replica can serve any request):

- query_lifecycle_outcomes / list_reclamation_artifacts: provisioning and
  reclamation outcome episodes and left-over artifacts
- get_causal_chain: the smoking-gun assembly (symptom -> evidence ->
  diagnosis -> action -> remediation -> verification eval)
- query_evaluations: evaluation history per workload
- get_failure_classes: the classification taxonomy (wire format)
- get_proof_matrix: proof-lab state (gates, proven counts)
- get_recent_episodes: recent lifecycle episodes
- get_known_issues: fleet-level rollup — investigations sharing one
  root cause, bucketed platform / platform_self / lab_family

Read-only: no remediation, no execution, no mutation. Authentication is the
platform API key (X-API-Key), enforced by the app middleware on /mcp paths.
"""

from __future__ import annotations

import os

import json
from datetime import datetime, timezone
from typing import Optional

from mcp.server.mcpserver import MCPServer

mcp = MCPServer(
    name="stargate",
    title="StarGate Platform Intelligence",
    description=(
        "Read-only lifecycle, classification, investigation, and proof-lab "
        "intelligence for the Red Hat Demo Platform. Query provisioning and "
        "reclamation outcomes, causal chains, the failure taxonomy, and the "
        "proof lab. No remediation authority."
    ),
)


def _db():
    from db.database import get_session_factory
    return get_session_factory()()


@mcp.tool()
def ask(question: str) -> str:
    """Ask any question about the platform in natural language: lab health,
    failures, provisioning and reclamation outcomes, the failure taxonomy,
    remediation guidance, the proof lab. Answers are grounded in live
    platform data and the knowledge corpus, with cited sources; says when
    it does not know. Example: 'did sandbox-abc123 get reclaimed and did
    anything leak?' or 'what does teardown_stuck mean and how is it fixed?'
    """
    from engine.stargate_qa import ask_stargate
    return ask_stargate(question)


def _proof_matrix_summary() -> str:
    """Shared helper: one-line proof-lab summary for QA context."""
    import os
    state_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "scan-history", "proof-matrix.json"
    )
    try:
        with open(state_path) as handle:
            data = json.load(handle)
        summary = data.get("summary") or {}
        return f"Proof lab: {summary.get('total', '?')} classes, {summary.get('proven', 0)} proven ({summary.get('proven_remediation', 0)} remediation, {summary.get('proven_detection', 0)} detection), {summary.get('failed', 0)} failed."
    except Exception:
        return "Proof lab summary unavailable."


@mcp.tool()
def query_lifecycle_outcomes(namespace: str, days: int = 14) -> str:
    """Provision/reclamation outcome episodes for a workload.

    Returns the lifecycle episodes recorded for the namespace's lab:
    provisioning successes/failures, reclamation completions, failed or
    stuck teardowns, leaked resources — with interpretation guidance.
    A PASS destroy-complete episode means reclaimed; a FAIL one is the
    finding.
    """
    from engine.investigation_agent import tool_query_lifecycle_outcomes
    return tool_query_lifecycle_outcomes(namespace, days)


@mcp.tool()
def list_reclamation_artifacts(namespace: str, cluster: str = "") -> str:
    """Left-over artifacts for a tearing-down or reclaimed workload.

    Namespace existence, PVs still bound to it (leaked capacity), sandbox
    placement state, reclamation episodes, and concrete reclamation targets.
    Read-only oc queries against the workload cluster.
    """
    from engine.investigation_agent import tool_list_reclamation_artifacts
    return tool_list_reclamation_artifacts(namespace, cluster)


@mcp.tool()
def get_causal_chain(investigation_id: Optional[int] = None, namespace: Optional[str] = None) -> str:
    """The causal chain for an investigation: symptom eval -> collected
    evidence -> diagnosis -> adjudication -> action -> remediation ->
    verification eval. chain_complete only when the verification eval
    passed; missing_legs reports what is not yet proven. Provide
    investigation_id or namespace (latest for the namespace).
    """
    from db.repository import build_causal_chain
    if investigation_id is None and not namespace:
        return "ERROR: provide investigation_id or namespace"
    db = _db()
    try:
        chain = build_causal_chain(db, investigation_id=investigation_id, namespace=namespace)
        return bounded_json(chain, limit=20000)
    finally:
        db.close()


@mcp.tool()
def query_evaluations(namespace: str, limit: int = 10) -> str:
    """Recent evaluation history for a workload (outcome, failure class,
    message, timestamp)."""
    from engine.investigation_agent import tool_query_evaluations
    return tool_query_evaluations(namespace, limit)


def bounded_json(value, limit: int = 20000) -> str:
    """Serialise without ever cutting the payload mid-token.

    A sliced JSON string is worse than a smaller answer: clients cannot parse
    it. Shrink long strings and lists, and say that we did.
    """
    text = json.dumps(value, default=str)
    if len(text) <= limit:
        return text

    def shrink(item, depth=0):
        if isinstance(item, str):
            return item if len(item) <= 600 else item[:600] + "…"
        if isinstance(item, list):
            return [shrink(entry, depth + 1) for entry in item[:10]]
        if isinstance(item, dict):
            return {key: shrink(entry, depth + 1) for key, entry in item.items()}
        return item

    return json.dumps(
        {**shrink(value), "truncated": True,
         "note": f"payload exceeded {limit} bytes; long fields shortened, lists capped"},
        default=str,
    )


@mcp.tool()
def get_showroom_context(run_id: str = "", namespace: str = "") -> str:
    """Showroom URL, HTTP status, ready endpoint count and catalog item for a
    run — or the latest run in a namespace. Use this after query_evaluations
    reports showroom_not_ready: it is the reproduction context (the sandbox
    itself may already be deleted; evidence is kept for the retention window).
    """
    from db.models import EvaluationRecord

    db = _db()
    try:
        if not run_id and namespace:
            ev = (
                db.query(EvaluationRecord)
                .filter(EvaluationRecord.lab_code == namespace)
                .order_by(EvaluationRecord.id.desc())
                .first()
            )
            run_id = ev.run_id if ev else ""
        if not run_id:
            return "ERROR: provide run_id or namespace with recorded evaluations"

        from db.repository import get_run_showroom_context
        context = get_run_showroom_context(db, run_id)
        if context is None:
            return json.dumps({"run_id": run_id, "found": False,
                               "reason": "no evidence stored for this run"})
        return json.dumps({"namespace": namespace or None, **context}, default=str)
    finally:
        db.close()


@mcp.tool()
def get_failure_precision(hours: int = 24) -> str:
    """How much of each failure class is noise: volume, labs affected, and the
    share of labs that also passed the same stage in the window (self-resolved).

    A class that mostly self-resolves is flapping or measuring the wrong thing.
    Use before trusting a headline failure count, or when deciding which class
    to fix first.
    """
    db = _db()
    try:
        from db.repository import failure_precision
        return json.dumps(failure_precision(db, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_session_coverage(hours_back: int = 6, hours_ahead: int = 6) -> str:
    """Planned seats vs reality for sessions in the window: for each scheduled
    session, how many sandboxes were provisioned, how many are ready, failing
    or unknown, and how many seats never appeared.

    Shape 1 only (one sandbox per attendee). Multi-user labs show as one
    namespace, not N seats — that needs RUM or app-level telemetry.
    """
    from api.routers.capacity import _lab_code_resolution
    from collectors.labagator.collect_labagator import collect_sessions
    from engine.session_coverage import coverage

    db = _db()
    try:
        sessions = collect_sessions() or []
        catalog_by_code = _lab_code_resolution()
        return json.dumps(
            coverage(db, sessions, catalog_by_code,
                     hours_back=hours_back, hours_ahead=hours_ahead),
            default=str,
        )
    finally:
        db.close()


@mcp.tool()
def get_lab_story(lab: str, hours: int = 168) -> str:
    """One lab's whole loop as a single object: signal and state, latest
    classification (stage, class, failing criterion), the causal chain with
    per-leg truth and missing legs, the pending action (or absence), and the
    confirmed knowledge (or absence). Built for an end-to-end walkthrough."""
    db = _db()
    try:
        from db.repository import lab_story
        return json.dumps(lab_story(db, lab, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_live_labs(window_hours: int = 2, limit: int = 200) -> str:
    """What is running right now: every lab the scanner saw in the window, its
    state (ready / failing / unknown — ready includes labs that passed every
    required criterion but tripped an optional one, flagged `degraded` with the
    warning stages), current failure class, owner, catalog item, cluster,
    family, age and idle time — plus fleet totals."""
    db = _db()
    try:
        from db.repository import live_labs
        return json.dumps(
            live_labs(db, window_hours=window_hours, limit=limit), default=str
        )
    finally:
        db.close()


@mcp.tool()
def get_lab_session(namespace: str, hours: int = 168) -> str:
    """One lab's life from stored data: owner and catalog item, first/last
    seen, duration, runs, readiness and time-to-ready, flapping, failure
    classes, evidence present, and teardown state.

    This is the environment timeline, not user behaviour — the showroom has no
    RUM yet, so "what the attendee did" is explicitly out of scope.
    """
    db = _db()
    try:
        from db.repository import lab_session
        return json.dumps(lab_session(db, namespace, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_mcp_usage(hours: int = 168) -> str:
    """Who has been using this MCP surface and which tools: calls per key
    (with labels when configured), per tool, per method, and per day. Built
    from the durable audit record, not container logs (which rotate in hours)."""
    db = _db()
    try:
        from db.repository import mcp_usage
        return json.dumps(mcp_usage(db, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_fleet_divergence(hours: int = 24, min_sample: int = 5) -> str:
    """Lab families passing on one cluster while failing on another in the same
    window — the cleanest platform-vs-lab signal we can produce."""
    db = _db()
    try:
        from db.repository import fleet_divergence
        return json.dumps(
            fleet_divergence(db, hours=hours, min_sample=min_sample), default=str
        )
    finally:
        db.close()


@mcp.tool()
def get_recovery_time(hours: int = 24) -> str:
    """First fail → next pass per failure class: median, p90, max, and how many
    labs never recovered. Zero for 'never recovered' is not reported as fast."""
    db = _db()
    try:
        from db.repository import recovery_time
        return json.dumps(recovery_time(db, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_evidence_completeness(hours: int = 24) -> str:
    """Of the runs failing each class, how many carry the evidence needed to
    diagnose it. A failure you cannot diagnose costs an investigation and
    returns nothing."""
    db = _db()
    try:
        from db.repository import evidence_completeness
        return json.dumps(evidence_completeness(db, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_failure_owners(hours: int = 24) -> str:
    """Which owner/team is behind the failing labs, grouped from namespace
    annotations, with lab counts, failure counts and top classes. Labs without
    an annotation are reported as (unattributed), not dropped."""
    db = _db()
    try:
        from db.repository import failure_owners
        return json.dumps(failure_owners(db, hours=hours), default=str)
    finally:
        db.close()


@mcp.tool()
def get_failure_classes() -> str:
    """The failure-classification taxonomy (wire format): every class with
    its patterns, severity, source catalog, and category."""
    from engine.failure_class_loader import get_all_classes
    from contracts.failure_class_schema import normalize_raw_class
    classes = [normalize_raw_class(c) for c in get_all_classes()]
    # Compact serialization; never truncate mid-JSON.
    return json.dumps(classes, default=str, separators=(",", ":"))


def _readonly_caller() -> bool:
    """True when the key on this request is scoped read-only.

    The key comes from the request context (set by the /mcp middleware after
    validating X-API-Key), never from a process global — under concurrency a
    read-only caller used to be judged by whichever key arrived last (P0.2).
    """
    from api.caller_context import current_mcp_caller_key
    from api.routers._shared import _is_readonly_api_key
    return _is_readonly_api_key(current_mcp_caller_key())


@mcp.tool()
def review_diagnosis(investigation_id: int, approved: bool, notes: str = "") -> str:
    """Review a diagnosis: record your agreement or disagreement. This is an
    opinion only — it does NOT execute anything, touch any cluster, or
    trigger remediation. Approved diagnoses with a root cause and
    remediation suggestion are published to the knowledge base, attributed
    to you, keyed "{catalog_item}:{failure_class}" rather than on the
    ephemeral sandbox name. Approving the same failure class again bumps the
    entry's version and retires the previous one. Rejected diagnoses are
    marked for re-examination.

    Retrieval is gated separately (STARGATE_GATE_KNOWLEDGE_RETRIEVAL): in
    production the gate is on, so later investigations record matching
    entries on knowledge_match; the agent prompt does not read that yet, so
    publishing is a record for operators as well as a future input.

    Provide the investigation_id (from query_evaluations, get_causal_chain,
    or ask), whether you approve (true/false), and optional notes explaining
    your reasoning.
    """
    if _readonly_caller():
        return "ERROR: this is a read-only API key — review requires a write key."

    from engine.review_service import perform_review, reviewer_id_from_key

    db = _db()
    try:
        parts = perform_review(
            db, investigation_id, approved, notes, reviewer_id_from_key(None))
        return "\n".join(parts)
    except Exception as error:
        return f"ERROR reviewing diagnosis: {str(error)[:200]}"


@mcp.tool()
def comment_action(action_id: int, comment: str) -> str:
    """Add a comment to a pending remediation action. Your comment is
    visible to whoever reviews or approves the action in the dashboard.
    This does NOT approve, reject, or execute anything — it's context
    for the human approver.

    Provide the action_id (from get_causal_chain or ask) and your comment.
    """
    if _readonly_caller():
        return "ERROR: this is a read-only API key — commenting requires a write key."
    from datetime import datetime, timezone
    from db.database import get_session_factory
    from db.models import PendingAction

    if not comment or not comment.strip():
        return "ERROR: comment cannot be empty"

    db = _db()
    try:
        action = db.query(PendingAction).filter(PendingAction.id == action_id).first()
        if not action:
            return f"ERROR: action {action_id} not found"

        params = dict(action.parameters or {})
        comments = params.get("reviewer_comments", [])
        comments.append({
            "comment": comment.strip()[:500],
            "at": datetime.now(timezone.utc).isoformat(),
            "via": "mcp",
        })
        params["reviewer_comments"] = comments
        action.parameters = params
        db.commit()

        return (
            f"Comment added to action {action_id} ({action.action_type} → {action.target}). "
            f"The approver will see it when reviewing this action. "
            f"This does NOT approve or execute anything."
        )
    except Exception as error:
        db.rollback()
        return f"ERROR adding comment: {str(error)[:200]}"


_PROOF_FIELDS = (
    "status", "proof_type", "cycles_completed", "cycles_failed",
    "consecutive_passes", "gate", "last_run",
)


def compact_proof_matrix(data: dict) -> dict:
    """Project the 1.4 MB proof matrix down to what answers 'what is proven?'.

    The per-class history and cycle_results are 95% of the file; slicing the
    raw JSON at 30 KB returned invalid JSON and hid the gate. Keep the verdicts
    and count them.
    """
    from collections import Counter

    classes = data.get("failure_classes") or {}
    compact = {
        name: {key: value[key] for key in _PROOF_FIELDS if key in value}
        for name, value in classes.items()
    }
    return {
        "type": data.get("type"),
        "namespace": data.get("namespace"),
        "cluster": data.get("cluster"),
        "updated_at": data.get("updated_at"),
        "summary": {
            "classes": len(compact),
            "by_gate": dict(Counter(v.get("gate", "unknown") for v in compact.values())),
            "by_status": dict(Counter(v.get("status", "unknown") for v in compact.values())),
            "remediation_proven": sum(1 for v in compact.values() if v.get("gate") == "full_auto"),
            "detection_proven": sum(1 for v in compact.values() if v.get("gate") == "investigation_proven"),
        },
        "failure_classes": compact,
    }


@mcp.tool()
def get_proof_matrix() -> str:
    """Proof-lab verdicts: per failure class — status, cycles, consecutive
    passes and gate (full_auto = remediation-proven, investigation_proven =
    detection-proven), plus counts. History is omitted to keep valid JSON."""
    import os

    state_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "scan-history", "proof-matrix.json"
    )
    try:
        with open(state_path) as handle:
            return json.dumps(compact_proof_matrix(json.load(handle)), default=str)
    except FileNotFoundError:
        return json.dumps({"error": "no proof matrix recorded yet"})
    except Exception as error:
        return f"ERROR reading proof matrix: {str(error)[:200]}"


@mcp.tool()
def get_recent_episodes(hours: int = 24, stage: Optional[str] = None) -> str:
    """Recent lifecycle episodes (gap-% run_ids): provisioning and
    reclamation outcomes with stage, outcome, failure class, and message.
    Optionally filter by stage (provisioning, destroy-complete,
    cluster-health)."""
    from datetime import datetime, timedelta, timezone
    from db.models import EvaluationRecord
    db = _db()
    try:
        since = datetime.now(timezone.utc) - timedelta(hours=min(max(hours, 1), 168))
        query = db.query(EvaluationRecord).filter(
            EvaluationRecord.run_id.like("gap-%"),
            EvaluationRecord.evaluated_at > since,
        )
        if stage:
            query = query.filter(EvaluationRecord.stage_id == stage)
        rows = query.order_by(EvaluationRecord.evaluated_at.desc()).limit(50).all()
        if not rows:
            return f"No lifecycle episodes in the last {hours}h" + (f" for stage {stage}" if stage else "")
        lines = [f"Recent lifecycle episodes (last {hours}h{', stage ' + stage if stage else ''}):"]
        for row in rows:
            lines.append(
                f"  {row.stage_id} | {row.outcome} | {row.failure_class or 'reclaimed'} | "
                f"{(row.message or '')[:120]} | {row.evaluated_at}"
            )
        return "\n".join(lines)
    finally:
        db.close()


@mcp.tool()
def get_cluster_saturation(window_hours: int = 6) -> str:
    """Cluster capacity saturation status: which clusters show the
    saturation signature (failure-rate spike vs own baseline + diverse
    symptom classes + labs failing here while passing elsewhere).
    Returns per-cluster signals, severity, confidence, top failure
    classes, divergent labs, and the remediation guidance."""
    from engine.cluster_saturation import detect_cluster_saturation
    db = _db()
    try:
        report = detect_cluster_saturation(db, window_hours=min(max(window_hours, 1), 72))
        lines = [
            f"Cluster saturation report (window: last {report['window']['hours']}h, "
            f"baseline: {report['baseline_days']}d, clusters analyzed: {report['clusters_analyzed']}):"
        ]
        if not report["saturated_clusters"]:
            lines.append("  No clusters currently show the saturation signature.")
        for c in report["saturated_clusters"]:
            entry = next(x for x in report["clusters"] if x["cluster"] == c)
            rs = entry["signals"]["rate_spike"]
            sd = entry["signals"]["symptom_diversity"]
            ld = entry["signals"]["lab_differential"]
            lines.append(f"  {c}: {entry['severity']} (confidence {entry['confidence']})")
            lines.append(
                f"    failure rate {rs['window_rate']:.1%} vs {rs['baseline_rate']:.1%} baseline "
                f"({rs['rate_multiplier_observed']}x, {rs['window_fails']} fails)"
            )
            lines.append(
                f"    {sd['distinct_failure_classes']} distinct failure classes; top: "
                + ", ".join(f"{t['class']} ({t['count']})" for t in sd["top_classes"][:5])
            )
            lines.append(
                f"    {ld['divergent_lab_count']} labs failing here while passing elsewhere: "
                + ", ".join(d["lab"] for d in ld["divergent_labs"][:5])
            )
            lines.append(f"    {entry.get('interpretation', '')}")
        lines.append(
            "  Remediation for saturated clusters: check node memory and NotReady status; "
            "if confirmed, disable the cluster in the catalog and let the queue drain. "
            "Do not chase individual symptom failures — they share one cause."
        )
        return "\n".join(lines)
    finally:
        db.close()


@mcp.tool()
def get_known_issues(window_hours: int = 24, bucket: str = "") -> str:
    """Fleet-level known-issue rollup: completed investigations that share
    one root cause, grouped into issues bucketed by who owns the fix —
    platform (infra-side: router, node, cluster, capacity), platform_self
    (StarGate's own evaluator/rubric at fault), or lab_family (a shared
    chart/config bug spanning labs). Says "one bug affecting N workloads"
    instead of N separate diagnoses. Per issue: signature, scope
    (investigations, namespaces, cluster), root-cause and remediation
    excerpts, and a representative investigation id — call
    get_causal_chain on it for the full evidence chain."""
    from engine.known_issues import detect_known_issues

    window_hours = min(max(window_hours, 1), 168)
    bucket = (bucket or "").strip()
    valid_buckets = ("platform", "platform_self", "lab_family", "unknown")
    if bucket and bucket not in valid_buckets:
        return (
            "ERROR: bucket must be one of "
            + ", ".join(valid_buckets) + " (or empty for all)"
        )

    db = _db()
    try:
        report = detect_known_issues(db, window_hours=window_hours)
        issues = [
            i for i in (report.get("issues") or [])
            if not bucket or i.get("bucket") == bucket
        ]

        if not issues:
            scope = f" in bucket {bucket}" if bucket else ""
            return (
                f"No known issues in the last {window_hours}h{scope} — no failure "
                f"class spans 3+ namespaces with a shared root cause."
            )

        summary = report.get("summary") or {}
        if bucket:
            covered_inv = sum(i.get("investigation_count", 0) for i in issues)
            covered_ns = sum(i.get("namespace_count", 0) for i in issues)
        else:
            covered_inv = summary.get("investigations_covered", 0)
            covered_ns = summary.get("namespaces_covered", 0)

        def _ts(value):
            text = str(value or "?")
            return text[:-6] + "Z" if text.endswith("+00:00") else text

        def _count(value, noun):
            return f"{value} {noun}" + ("" if value == 1 else "s")

        lines = [
            f"Known issues (last {report.get('window_hours', window_hours)}h"
            + (f", bucket {bucket}" if bucket else "")
            + f"): {_count(len(issues), 'issue')} covering "
            + f"{_count(covered_inv, 'investigation')} across "
            + f"{_count(covered_ns, 'namespace')}"
        ]
        if not bucket:
            parts = [f"{summary.get(b, 0)} {b}" for b in valid_buckets if summary.get(b, 0)]
            if parts:
                lines.append("  Buckets: " + ", ".join(parts))

        for issue in issues:
            lines.append("")
            lines.append(f"  [{issue.get('bucket')}] {issue.get('title')}")
            lines.append(f"    signature: {issue.get('signature')}")
            scope_line = (
                f"{_count(issue.get('investigation_count', 0), 'investigation')} across "
                f"{_count(issue.get('namespace_count', 0), 'namespace')}"
            )
            if issue.get("cluster"):
                scope_line += f" on {issue['cluster']}"
            lines.append(
                f"    {scope_line}, first seen {_ts(issue.get('first_seen'))}, "
                f"last seen {_ts(issue.get('last_seen'))}"
            )
            namespaces = issue.get("namespaces") or []
            if namespaces:
                shown = ", ".join(
                    f"{n.get('namespace')} ({n.get('investigations', 1)})"
                    for n in namespaces[:8]
                )
                more = len(namespaces) - 8
                suffix = f" +{more} more" if more > 0 else ""
                lines.append(f"    namespaces (investigations): {shown}{suffix}")
            refs = [
                r for r in (issue.get("artifact_refs") or [])
                if r and r not in str(issue.get("signature") or "")
            ]
            if refs:
                lines.append(f"    artifacts: {', '.join(refs)}")
            if issue.get("top_root_cause_excerpt"):
                lines.append(f"    root cause: {issue['top_root_cause_excerpt']}")
            if issue.get("remediation_excerpt"):
                lines.append(f"    remediation: {issue['remediation_excerpt']}")
            rep = issue.get("representative_investigation_id")
            if rep:
                lines.append(
                    f"    representative investigation: #{rep} "
                    f"(get_causal_chain(investigation_id={rep}) for the full chain)"
                )

        lines.append("")
        lines.append(
            "  Guidance: platform_self issues are StarGate bugs — file them in "
            "the stargate repo. platform issues are infra-side — check the named "
            "component on the named cluster. lab_family issues are chart/config "
            "bugs — one fix eliminates the whole class. Use "
            "get_causal_chain(investigation_id=...) for any issue's full "
            "evidence chain."
        )
        return "\n".join(lines)
    finally:
        db.close()


@mcp.tool()
def get_recent_changes(lab_code: Optional[str] = None, lookback_hours: int = 72) -> str:
    """Changes that could explain current or recent failures: GitHub PRs
    merged in the platform repos (agnosticv, agnosticd) and recently
    updated Jira tickets (RHDPOPS, GPTEINFRA). With lab_code, correlates
    against that lab's failure onset: PRs touching its AgnosticV files and
    tickets mentioning it, with resolved-in-window (the fix) annotated.
    RHDP has no formal change management — this IS the change record."""
    from engine.github_changes import list_recent_changes, correlate_changes_for_lab
    from engine.jira_changes import list_recent_incidents, correlate_issues_for_lab

    if lab_code:
        db = _db()
        try:
            prs = correlate_changes_for_lab(db, lab_code, lookback_hours=lookback_hours)
            issues = correlate_issues_for_lab(db, lab_code, lookback_hours=max(lookback_hours * 2, 168))
        finally:
            db.close()
        lines = [f"Change correlation for {lab_code} (onset: {prs.get('onset', 'unknown')}):"]
        if prs.get("changes"):
            lines.append(f"  GitHub PRs in window ({prs['prs_merged_in_window']} merged, {prs['lab_specific_changes']} lab-path match, {prs['fleet_wide_changes']} fleet-wide):")
            for pr in prs["changes"][:10]:
                lines.append(f"    [{pr['correlation']}] {pr['repo']}#{pr['number']} — {pr['title'][:70]} (merged {pr['merged_at'][:16]}, {pr['author']})")
        else:
            lines.append(f"  GitHub: {prs.get('note', 'no matches')}")
        if issues.get("issues"):
            lines.append(f"  Jira issues mentioning this lab ({len(issues['issues'])}):")
            for i in issues["issues"][:10]:
                align = "; ".join(i.get("alignment", [])) or "no temporal alignment"
                lines.append(f"    {i['key']} [{i['status']}] {i['summary'][:60]} — {align}")
        else:
            lines.append(f"  Jira: {issues.get('note', 'no matches')}")
        return "\n".join(lines)

    prs = list_recent_changes(hours=lookback_hours)
    incidents = list_recent_incidents(hours=max(lookback_hours, 168))
    lines = [f"Recent changes (last {lookback_hours}h PRs, 7d tickets):"]
    lines.append(f"  GitHub ({prs['count']} merged PRs):")
    for pr in prs["merged_prs"][:15]:
        lines.append(f"    {pr['repo']}#{pr['number']} — {pr['title'][:70]} (merged {pr['merged_at'][:16]}, {pr['author']})")
    lines.append(f"  Jira ({incidents['count']} recently updated):")
    for i in incidents["issues"][:15]:
        lines.append(f"    {i['key']} [{i['status']}] {i['summary'][:65]}")
    if not incidents.get("issues") and incidents.get("count", 0) == 0:
        lines.append("    (Jira credentials not configured or search failed — set STARGATE_JIRA_EMAIL/STARGATE_JIRA_TOKEN)")
    return "\n".join(lines)


@mcp.tool()
def list_investigations(review_state: str = "unreviewed", lab_code: str = "", limit: int = 15) -> str:
    """The investigation queue: completed diagnoses awaiting triage. Each
    row carries id, lab/namespace, failure class, trigger, verdict and a
    diagnosis excerpt — enough to decide what to review. Filter by
    review_state (unreviewed/reviewed/rejected/suppressed/archived), optionally
    by lab_code. Archived rows are older than the review window and are not
    pending decisions. Follow up with get_causal_chain(investigation_id=...)
    for the full evidence chain, or review_diagnosis(id, approved) to publish
    knowledge / reject a false positive."""
    from db.repository import list_investigations

    limit = min(max(limit, 1), 50)
    review_state = (review_state or "").strip() or "unreviewed"
    db = _db()
    try:
        records = list_investigations(
            db, lab_code=(lab_code or None), status=None,
            review_state=review_state if review_state != "all" else None,
            limit=limit,
        )
        if not records:
            scope = f" for {lab_code}" if lab_code else ""
            state = "all states" if review_state == "all" else review_state
            return f"No {state} investigations{scope}."
        lines = [f"Investigations ({review_state}), newest first:"]
        for r in records:
            verdict = ""
            td = r.trust_dimensions if isinstance(r.trust_dimensions, dict) else {}
            if td.get("verdict"):
                verdict = f", verdict {td['verdict']}"
            excerpt = (r.root_cause or r.analysis or "").strip()
            excerpt = excerpt[:160] + ("..." if len(excerpt) > 160 else "")
            lines.append(
                f"  #{r.id} {r.lab_code} ({r.cluster or '?'}) "
                f"{r.failure_class or 'unclassified'} via {r.trigger_type or '?'}"
                f"{verdict} — {r.created_at.strftime('%Y-%m-%d %H:%M') if r.created_at else '?'}"
            )
            if excerpt:
                lines.append(f"    {excerpt}")
        lines.append(
            "  Next: get_causal_chain(investigation_id=N) for evidence, "
            "review_diagnosis(N, approved=True/False) to triage."
        )
        return "\n".join(lines)
    finally:
        db.close()


@mcp.tool()
def list_pending_actions(status: str = "pending", limit: int = 15) -> str:
    """The human-approval queue for proposed remediation actions: action
    type, target namespace, confidence, proposer, age. Deepfield-sourced
    actions are excluded (internal product, removed Nov 16 — scores
    proven non-predictive). Follow up with comment_action(action_id,
    comment) to annotate; approval itself stays in the web UI."""
    from db.models import PendingAction

    limit = min(max(limit, 1), 50)
    status = (status or "").strip() or "pending"
    db = _db()
    try:
        query = db.query(PendingAction).filter(
            PendingAction.status == status,
            PendingAction.target != "stargate-test",
            PendingAction.proposed_by != "deepfield",
        ).order_by(PendingAction.id.desc())
        rows = query.limit(limit).all()
        if not rows:
            return f"No {status} actions in the approval queue."
        lines = [f"Pending actions ({status}), newest first:"]
        for p in rows:
            conf = f" conf {p.confidence:.2f}" if p.confidence is not None else ""
            age = ""
            if p.proposed_at:
                proposed = p.proposed_at
                if proposed.tzinfo is None:  # sqlite rows can be naive
                    proposed = proposed.replace(tzinfo=timezone.utc)
                hours = (datetime.now(timezone.utc) - proposed).total_seconds() / 3600
                age = f", {hours:.0f}h old" if hours >= 1 else ", just now"
            lines.append(
                f"  #{p.id} {p.action_type} on {p.target} "
                f"(by {p.proposed_by or 'stargate'}{conf}{age})"
            )
        lines.append(
            "  Approval/rejection happens in the web UI (Investigations → "
            "Pending actions); comment_action(id, comment) annotates here."
        )
        return "\n".join(lines)
    finally:
        db.close()


@mcp.tool()
def get_provisioning_summary() -> str:
    """Provisioning pipeline health: the AnarchySubject fleet grouped by
    lifecycle state — total, started, failed, failure rate, the full
    state histogram, and the labs with the most failed subjects. Answers
    'are provisions succeeding and what is failing' fleet-wide."""
    from api.routers._shared import _load_latest_babylon

    babylon = _load_latest_babylon()
    prov = babylon.get("provisioning", {})
    mapping = babylon.get("instance_mapping", babylon.get("summit_mapping", {}))

    total = prov.get("total", 0)
    started = prov.get("started", 0)
    failed = prov.get("failed", 0)
    rate = prov.get("failure_rate", 0)
    by_state = prov.get("by_state", {})

    lines = [
        f"Provisioning pipeline: {total} subjects — {started} started, "
        f"{failed} failed ({rate}% failure rate)."
    ]
    if by_state:
        notable = {
            k: v for k, v in sorted(by_state.items(), key=lambda kv: -kv[1])
            if ("failed" in k or "error" in k or "pending" in k or "provisioning" in k)
        }
        if notable:
            state_line = ", ".join(f"{k} {v}" for k, v in notable.items())
            lines.append(f"  Notable states: {state_line}")

    affected = []
    for lab, insts in mapping.items():
        bad = sum(
            1 for i in insts
            if "failed" in (i.get("state") or "") or "error" in (i.get("state") or "")
        )
        if bad:
            affected.append((bad, lab, len(insts)))
    affected.sort(reverse=True)
    if affected:
        lines.append(f"  Labs with failed/error subjects ({len(affected)}):")
        for bad, lab, tot in affected[:8]:
            lines.append(f"    {lab}: {bad} of {tot} failed")
        if len(affected) > 8:
            lines.append(f"    + {len(affected) - 8} more labs")
    if not total:
        lines.append("  No snapshot data — the Babylon worker may not have run yet.")
    return "\n".join(lines)


@mcp.tool()
def get_capacity_forecast(hours: int = 24) -> str:
    """Advisory capacity forecast (capacity-forecast/v1): projected per-hour
    resource demand — VM slots and AI cores/GiB — from the upcoming session
    schedule and catalog resource profiles. Coverage is tri-state: labs
    without parsed resource profiles contribute unquantified demand, so
    projected demand is a lower bound. Risk follows the contract rubric and
    is green only for fully-observed demand under observed supply with no
    fallback sessions; partial evidence is amber and a projected deficit is
    red."""
    from api.routers import capacity as capacity_router
    from contracts.capacity_forecast import build_capacity_forecast
    from engine.capacity_projector import project_resource_demand

    hours = min(max(hours, 1), 72)
    sessions = capacity_router._upcoming_sessions(hours)
    profiles = capacity_router._resource_profiles()
    supply = capacity_router.fleet_supply_vm_slots(window_hours=48)
    projection = project_resource_demand(sessions, profiles, hours=hours)
    forecast = build_capacity_forecast(
        projection,
        supply_vm_slots=(supply or {}).get("vm_slots"),
        window_hours=hours,
    )

    coverage = forecast.get("coverage", {})
    lines = [
        f"Capacity forecast (advisory, {forecast['contract']}), next {hours}h:",
        f"Risk: {forecast['risk'].value}",
    ]

    if not sessions:
        lines.append("No sessions scheduled in the window (demand unobserved).")
    else:
        lines.append(
            "Sessions: %d scheduled, %d with resource profiles, %d fallback"
            % (coverage.get("sessions_total", 0),
               coverage.get("sessions_with_profiles", 0),
               coverage.get("sessions_fallback", 0))
        )
        if coverage.get("sessions_fallback"):
            lines.append(
                "Demand is a LOWER BOUND: %d session(s) belong to labs without "
                "parsed resource profiles." % coverage.get("sessions_fallback"))

    peak = forecast.get("peak_hour")
    if peak and peak.get("vm_slots") is not None:
        parts = [f"Peak demand: {peak['hour']} — {peak['vm_slots']} VM slots"]
        if peak.get("ai_cores") is not None:
            parts.append(f"{peak['ai_cores']} AI cores")
        if peak.get("ai_memory_gib") is not None:
            parts.append(f"{peak['ai_memory_gib']} GiB AI memory")
        lines.append(", ".join(parts) + " (observed)")

    demanding = [h for h in forecast.get("hourly", []) if h.get("vm_slots")]
    if demanding:
        lines.append("Hours with observed demand:")
        for h in demanding[:12]:
            lines.append("  %s — %s VM slots (%d session(s))"
                         % (h["hour"], h["vm_slots"], h["sessions"]))

    if supply is not None:
        lines.append(
            "Supply: %s VM slots (observed peak density, %sh window) — deficits "
            "against it are early warnings, not hard walls."
            % (supply["vm_slots"], supply["window_hours"]))
    else:
        lines.append(
            "Supply evidence is not yet wired: hours resolve INDETERMINATE and "
            "risk cannot be green. Treat demand as a floor, not a ceiling.")
    return "\n".join(lines)


@mcp.tool()
def get_event_forecast(days: int = 90) -> str:
    """Event-grouped capacity demand (Summit/RH1-scale): per upcoming
    event, per day — session count, cohort bound (one rotating group of
    people), summed bound (separate audiences per session), and peak
    concurrent attendance from real session start/end times. Demand is
    BOUNDED, not pointed: which bound is real depends on rotation
    semantics the schedule does not record. Compare against the fleet's
    demonstrated supply via get_capacity_forecast."""
    from collectors.labagator.collect_labagator import collect_sessions, collect_events
    from engine.event_demand import project_event_demand

    days = min(max(days, 7), 365)
    sessions = collect_sessions() or []
    events = collect_events() or []
    names = {str(e.get("id")): str(e.get("name") or "event %s" % e.get("id"))
             for e in events}
    result = project_event_demand(sessions, days=days)

    lines = ["Event-grouped demand (next %dd):" % days]
    ranked = sorted(
        result["events"].items(),
        key=lambda kv: max((d.get("peak_concurrent") or 0)
                           for d in kv[1]["days"].values()) if kv[1]["days"] else 0,
        reverse=True)
    for eid, ev in ranked[:8]:
        name = names.get(eid, "event %s" % eid)
        lines.append("%s:" % name)
        for d in sorted(ev["days"]):
            day = ev["days"][d]
            lines.append(
                "  %s | %d sessions | cohort bound %d | summed %d | peak concurrent %d"
                % (d, day["sessions"], day["cohort_bound"],
                   day["summed_bound"], day["peak_concurrent"]))
    if not ranked:
        lines.append("No scheduled events in the window.")
    lines.append(
        "Bounds, not points: cohort = one rotating audience; summed = separate "
        "audiences. Apply the workshop profile multiplier (2-4 VMs per "
        "environment) and compare with the fleet supply (get_capacity_forecast).")
    return "\n".join(lines)
