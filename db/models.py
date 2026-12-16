"""SQLAlchemy ORM models for StarGate persistence.

Future-proof columns for evidence bundles (Stage 3), event bus (Stage 4),
HITL feedback (Stage 5), and remediation tracking (Stage 5) are included
as nullable columns from the start to avoid schema migrations later.
"""

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    text,
    Boolean,
    ForeignKey,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSON
from sqlalchemy.orm import validates

from db.cluster_identity import sanitize_cluster_name
from db.database import Base


class RunRecord(Base):
    __tablename__ = "runs"
    __table_args__ = (
        # The tier-3 freshness probe (api/tier3_freshness.py, #177) runs every
        # 60 s:
        #   SELECT namespace, cluster_name, max(started_at) FROM runs
        #    WHERE namespace IN (<every live namespace>)
        #    GROUP BY namespace, cluster_name
        # No time cutoff — retention (STARGATE_RUN_RETENTION_DAYS) bounds the
        # table instead. Without this index the planner seq-scans the whole
        # table twice: measured 2026-11-23 at 608k rows / 323 MB, 1,501 ms,
        # 54.5k buffers, growing linearly with the table forever. With it: 64
        # ms, one index-only scan. (namespace, started_at) in this order,
        # because the query probes one namespace at a time and only needs
        # started_at ordered within it; max() then reads the last entry of
        # each range.
        #
        # The cluster_name added in Dec 2026 is not in this index, so those
        # probes fetch the heap for it: measured 2026-12-11 at 1.2M rows /
        # 1,682 live namespaces, 0.31 s / 43k buffers for the namespace-only
        # form against 0.70 s / 130k for the paired one. Acceptable for a
        # background refresh; a (namespace, cluster_name, started_at) index
        # would make it index-only again, but that is a concurrent build on
        # the live table, not a comment change.
        Index('idx_runs_namespace_started_at', 'namespace', 'started_at'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(255), unique=True, nullable=False, index=True)
    demo_id = Column(String(255), nullable=False)
    namespace = Column(String(255), nullable=False)
    requested_by = Column(String(255), nullable=False)
    status = Column(String(50), nullable=False, default="pending")
    rubric_version = Column(String(50), nullable=False)
    git_sha = Column(String(64), nullable=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    # Stage 3: bundle context
    lab_code = Column(String(255), nullable=True, index=True)
    cluster_name = Column(String(255), nullable=True, index=True)

    # Stage 4: event tracking
    trigger_source = Column(String(255), nullable=True)


class StageRecord(Base):
    __tablename__ = "stages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(255), nullable=False, index=True)
    stage_id = Column(String(255), nullable=False)
    status = Column(String(50), nullable=False, default="pending")
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    duration_seconds = Column(Float, nullable=True)
    result_outcome = Column(String(50), nullable=True)
    result_failure_class = Column(String(255), nullable=True, index=True)
    result_message = Column(Text, nullable=True)


class EvidenceRecord(Base):
    __tablename__ = "evidence"

    id = Column(Integer, primary_key=True, autoincrement=True)
    evidence_id = Column(String(255), unique=True, nullable=False, index=True)
    run_id = Column(String(255), nullable=False, index=True)
    stage_id = Column(String(255), nullable=False, index=True)
    type = Column(String(255), nullable=False)
    source = Column(String(255), nullable=False)
    resource = Column(JSON, nullable=True)
    observed = Column(JSON, nullable=False, default=dict)
    result = Column(String(50), nullable=False)
    timestamp = Column(DateTime(timezone=True), nullable=False)
    raw_ref = Column(Text, nullable=True)


class EvaluationRecord(Base):
    """Persisted evaluation results — one per stage per run."""
    __tablename__ = "evaluations"
    __table_args__ = (
        Index('idx_eval_lab_stage', 'lab_code', 'stage_id'),
        Index('idx_eval_lab_cluster', 'lab_code', 'cluster_name'),
        Index('idx_eval_cluster_outcome', 'cluster_name', 'outcome'),
        Index('idx_eval_evaluated_at', 'evaluated_at'),
        Index('idx_eval_lab_first_seen', 'lab_code', 'evaluated_at'),
        Index('idx_eval_lab_failure_latest', 'lab_code', 'failure_class', 'id'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(255), nullable=False, index=True)
    stage_id = Column(String(255), nullable=False, index=True)
    outcome = Column(String(50), nullable=False)
    failure_class = Column(String(255), nullable=True, index=True)
    sub_class = Column(String(255), nullable=True, index=True)
    #: Non-NULL only when the row describes a lifecycle event rather than lab
    #: health — currently `reclaimed`. A row with a tag is a `pass` that was
    #: previously a teardown failure (`namespace_missing`), and it must be
    #: excluded from any "readiness improved" count. Not a value in `sub_class`:
    #: that column is a facet of `failure_class`, and a passing row carrying one
    #: makes the reader guess which axis they are looking at.
    lifecycle_state = Column(String(50), nullable=True)
    message = Column(Text, nullable=True)
    criteria_results = Column(JSON, nullable=True)
    evaluated_at = Column(DateTime(timezone=True), nullable=False)

    # Stage 3: bundle context
    lab_code = Column(String(255), nullable=True, index=True)
    cluster_name = Column(String(255), nullable=True, index=True)
    source_event_id = Column(Integer, ForeignKey("source_events.id"), nullable=True, index=True)

    @validates("cluster_name")
    def _sanitize_cluster_name(self, key: str, value):
        """Refuse values that cannot be a cluster or scope name.

        The column holds scopes as well as clusters — dependency hosts, LLM
        gateways, management clusters — so this does not police *which* name
        it is. It drops unrendered template syntax, which was arriving from
        the AAP export and made one lab look like a cluster. See
        `db/cluster_identity.py`.
        """
        return sanitize_cluster_name(value)


    # Stage 5: HITL feedback
    human_confirmed = Column(Boolean, nullable=True)
    human_corrected_class = Column(String(255), nullable=True)
    human_notes = Column(Text, nullable=True)


class EventLog(Base):
    """Persistent event log — survives API restarts."""
    __tablename__ = "event_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(String(255), unique=True, nullable=False, index=True)
    event_type = Column(String(100), nullable=False, index=True)
    timestamp = Column(DateTime(timezone=True), nullable=False)
    run_id = Column(String(255), nullable=True)
    stage_id = Column(String(255), nullable=True, index=True)
    lab_code = Column(String(255), nullable=True, index=True)
    cluster_name = Column(String(255), nullable=True, index=True)
    outcome = Column(String(50), nullable=True)
    failure_class = Column(String(255), nullable=True, index=True)
    message = Column(Text, nullable=True)
    priority = Column(Float, nullable=False, default=0.0)
    systemic = Column(Boolean, nullable=False, default=False)
    filtered = Column(Boolean, nullable=False, default=False)
    blast_radius = Column(JSON, nullable=True)
    metadata_json = Column(JSON, nullable=True)


class ProposedClassification(Base):
    """LLM-proposed failure classifications awaiting human review."""
    __tablename__ = "proposed_classifications"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(255), nullable=False)
    stage_id = Column(String(255), nullable=False)
    original_message = Column(Text, nullable=True)
    proposed_class = Column(String(255), nullable=False)
    proposed_conditions = Column(JSON, nullable=True)
    confidence = Column(Float, nullable=True)
    llm_model = Column(String(255), nullable=True)
    proposed_at = Column(DateTime(timezone=True), nullable=False)
    reviewed = Column(Boolean, nullable=False, default=False)
    approved = Column(Boolean, nullable=True)
    reviewed_by = Column(String(255), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    llm_metric_id = Column(Integer, nullable=True)
    quality_outcome = Column(String(10), nullable=True)
    quality_passed = Column(Boolean, nullable=True)
    quality_details = Column(JSON, nullable=True)


class AuditLog(Base):
    """Audit trail for all actions — ready for future write operations."""
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    action_type = Column(String(100), nullable=False, index=True)
    target = Column(String(255), nullable=False)
    parameters = Column(JSON, nullable=True)
    proposed_by = Column(String(255), nullable=True)
    approved_by = Column(String(255), nullable=True)
    status = Column(String(50), nullable=False, default="proposed")
    executed_at = Column(DateTime(timezone=True), nullable=True)
    result = Column(Text, nullable=True)
    rollback_available = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False)


class Receipt(Base):
    """Persisted test/phase gate receipts — proof of validation."""
    __tablename__ = "receipts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    receipt_type = Column(String(100), nullable=False, index=True)
    phase = Column(String(100), nullable=True, index=True)
    data = Column(JSON, nullable=False)
    passed = Column(Boolean, nullable=False)
    generated_at = Column(DateTime(timezone=True), nullable=False)


class PendingAction(Base):
    __tablename__ = "pending_actions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    action_type = Column(String(100), nullable=False, index=True)
    target = Column(String(255), nullable=False)
    parameters = Column(JSON, nullable=True)
    confidence = Column(Float, nullable=False)
    proposed_by = Column(String(100), nullable=True, default="stargate")
    source_event_id = Column(String(255), nullable=True)
    status = Column(String(50), nullable=False, default="pending")
    proposed_at = Column(DateTime(timezone=True), nullable=False)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by = Column(String(255), nullable=True)


class ScanSnapshot(Base):
    """Persisted scan data — survives pod restarts."""
    __tablename__ = "scan_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scan_type = Column(String(50), nullable=False, index=True)
    data = Column(JSON, nullable=False)
    scanned_at = Column(DateTime(timezone=True), nullable=False, index=True)


class ConstraintViolationRecord(Base):
    __tablename__ = "constraint_violations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lab_code = Column(String(255), nullable=False, index=True)
    violation_type = Column(String(255), nullable=False, index=True)
    expected = Column(Text, nullable=True)
    actual = Column(Text, nullable=True)
    severity = Column(String(50), nullable=False)
    detail = Column(Text, nullable=True)
    correlated_stage = Column(String(255), nullable=True)
    correlated_failure_class = Column(String(255), nullable=True)
    detected_at = Column(DateTime(timezone=True), nullable=False)


class LLMFeedback(Base):
    __tablename__ = "llm_feedback"

    id = Column(Integer, primary_key=True, autoincrement=True)
    llm_metric_id = Column(Integer, nullable=True, index=True)
    endpoint = Column(String(100), nullable=False)
    helpful = Column(Boolean, nullable=False)
    notes = Column(Text, nullable=True)
    submitted_by = Column(String(255), nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=False)


class LLMMetric(Base):
    __tablename__ = "llm_metrics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    endpoint = Column(String(100), nullable=False, index=True)
    model = Column(String(255), nullable=False)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    total_tokens = Column(Integer, nullable=True)
    cost_estimate = Column(Float, nullable=True)
    latency_ms = Column(Integer, nullable=False)
    success = Column(Boolean, nullable=False)
    finish_reason = Column(String(50), nullable=True)
    error_type = Column(String(100), nullable=True)
    error_message = Column(Text, nullable=True)
    prompt_hash = Column(String(64), nullable=True, index=True)
    response_preview = Column(Text, nullable=True)
    lab_code = Column(String(255), nullable=True, index=True)
    cluster_name = Column(String(255), nullable=True)
    failure_class = Column(String(255), nullable=True)
    confidence = Column(Float, nullable=True)
    adjusted_confidence = Column(Float, nullable=True)
    prompt_version = Column(String(50), nullable=True)
    called_at = Column(DateTime(timezone=True), nullable=False, index=True)


class MVClusterSummary(Base):
    __tablename__ = "mv_cluster_summary"

    id = Column(Integer, primary_key=True, autoincrement=True)
    cluster_name = Column(String(255), unique=True, nullable=False, index=True)
    total_evaluations = Column(Integer, nullable=False, default=0)
    passed = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    warned = Column(Integer, nullable=False, default=0)
    health_rate = Column(Float, nullable=False, default=0.0)
    failure_classes = Column(JSON, nullable=True)
    labs_seen = Column(Integer, nullable=False, default=0)
    labs_failing = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class MVPipelineStage(Base):
    __tablename__ = "mv_pipeline_stages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    stage_id = Column(String(255), unique=True, nullable=False, index=True)
    pass_count = Column(Integer, nullable=False, default=0)
    fail_count = Column(Integer, nullable=False, default=0)
    warn_count = Column(Integer, nullable=False, default=0)
    total = Column(Integer, nullable=False, default=0)
    health_rate = Column(Float, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class MVLabEvalSummary(Base):
    __tablename__ = "mv_lab_eval_summary"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lab_code = Column(String(255), nullable=False, index=True)
    cluster_name = Column(String(255), nullable=True, index=True)
    total_evals = Column(Integer, nullable=False, default=0)
    passed = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    warned = Column(Integer, nullable=False, default=0)
    top_failure_class = Column(String(255), nullable=True)
    health_rate = Column(Float, nullable=False, default=0.0)
    last_evaluated_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class LabIdentity(Base):
    """Every workload identity the evaluations ledger has ever recorded.

    The lab detail page resolves a slug to the names its evaluations are stored
    under (`_evaluation_lab_codes`). Asking `evaluations` for that is a
    substring match with no usable index, so it scans every row — 9.4M of them,
    12-22 s per request, measured 2026-12-14. This table holds the same
    answer and is refreshed incrementally by `db.summary_refresh`.

    Ephemeral `sandbox-*` / `guid:*` codes are not stored; see the migration
    for why.
    """
    __tablename__ = "lab_identities"

    lab_code = Column(String(255), primary_key=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class MVEvaluationTrends(Base):
    """Hourly evaluation trend buckets for /dashboard/trends."""
    __tablename__ = "mv_evaluation_trends"

    id = Column(Integer, primary_key=True, autoincrement=True)
    bucket = Column(DateTime(timezone=True), nullable=False, index=True)
    cluster_name = Column(String(255), nullable=True, index=True)
    outcome = Column(String(50), nullable=False)
    failure_class = Column(String(255), nullable=True)
    count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class MVMttrByClass(Base):
    """Mean time to recovery by failure class for /dashboard/mttr."""
    __tablename__ = "mv_mttr_by_class"

    id = Column(Integer, primary_key=True, autoincrement=True)
    failure_class = Column(String(255), nullable=False, unique=True, index=True)
    incident_count = Column(Integer, nullable=False, default=0)
    avg_mttr_seconds = Column(Float, nullable=True)
    p50_seconds = Column(Float, nullable=True)
    p95_seconds = Column(Float, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class MVOverviewSnapshot(Base):
    """Pre-computed overview failure summary for /dashboard/overview."""
    __tablename__ = "mv_overview_snapshot"

    id = Column(Integer, primary_key=True, autoincrement=True)
    total_failures = Column(Integer, nullable=False, default=0)
    top_failure_class = Column(String(255), nullable=True)
    failure_classes = Column(JSON, nullable=True)
    systemic_count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class RemediationRecord(Base):
    """Tracks remediation applications and outcomes for effectiveness measurement."""
    __tablename__ = "remediations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(255), nullable=False, index=True)
    stage_id = Column(String(255), nullable=False)
    failure_class = Column(String(255), nullable=False, index=True)
    remediation_id = Column(String(255), nullable=False, index=True)
    action_taken = Column(Text, nullable=True)
    resolved = Column(Boolean, nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    verification_eval_id = Column(Integer, nullable=True)
    applied_at = Column(DateTime(timezone=True), nullable=True)
    applied_by = Column(String(255), nullable=True)
    notes = Column(Text, nullable=True)


class LabMapping(Base):
    """Canonical lab identity mapping across all data sources."""
    __tablename__ = "lab_mappings"

    lab_code = Column(String(50), primary_key=True)
    ci_name = Column(String(255), nullable=True)
    ci_base = Column(String(100), nullable=True, index=True)
    ci_slug = Column(String(255), nullable=True)
    namespace_pattern = Column(String(100), nullable=True)
    pool_pattern = Column(String(100), nullable=True)
    agnosticv_path = Column(String(255), nullable=True)
    cloud = Column(String(50), nullable=True)
    clusters = Column(JSON, nullable=True)
    owner = Column(String(255), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class PoolSnapshot(Base):
    """Time-series pool handle snapshots for velocity tracking."""
    __tablename__ = "pool_snapshots"
    __table_args__ = (
        Index('idx_pool_snap_name_time', 'pool_name', 'captured_at'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    pool_name = Column(String(255), nullable=False, index=True)
    available = Column(Integer, nullable=False)
    ready = Column(Integer, nullable=False)
    min_required = Column(Integer, nullable=False)
    total_handles = Column(Integer, nullable=False)
    captured_at = Column(DateTime(timezone=True), nullable=False, index=True)


class AAPJobMetric(Base):
    """Time-series AAP provisioning SLI tracking."""
    __tablename__ = "aap_job_metrics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    captured_at = Column(DateTime(timezone=True), nullable=False, index=True)
    total_jobs = Column(Integer, nullable=False, default=0)
    successful = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    running = Column(Integer, nullable=False, default=0)
    success_rate = Column(Float, nullable=True)
    provision_sli = Column(Float, nullable=True)
    sli_met = Column(Boolean, nullable=True)
    top_error = Column(String(500), nullable=True)
    by_cluster = Column(JSON, nullable=True)
    by_lab = Column(JSON, nullable=True)


class ProvisioningSnapshot(Base):
    """Time-series provisioning state (AnarchySubject totals)."""
    __tablename__ = "provisioning_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    captured_at = Column(DateTime(timezone=True), nullable=False, index=True)
    total = Column(Integer, nullable=False, default=0)
    started = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    failure_rate = Column(Float, nullable=True)
    by_state = Column(JSON, nullable=True)
    summit_total = Column(Integer, nullable=True)
    summit_started = Column(Integer, nullable=True)
    summit_failed = Column(Integer, nullable=True)


class SandboxAPIMetric(Base):
    """Time-series sandbox API health and queue metrics."""
    __tablename__ = "sandbox_api_metrics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    captured_at = Column(DateTime(timezone=True), nullable=False, index=True)
    api_healthy = Column(Boolean, nullable=True)
    replicas_desired = Column(Integer, nullable=True)
    replicas_ready = Column(Integer, nullable=True)
    queue_depth = Column(Integer, nullable=True)
    total_sandboxes = Column(Integer, nullable=True)
    active = Column(Integer, nullable=True)
    failing = Column(Integer, nullable=True)
    crashloop = Column(Integer, nullable=True)
    by_cluster = Column(JSON, nullable=True)


class ResolutionRecord(Base):
    """Tracks how and when a failure was resolved — ties together the failing
    evaluation, resolution cause, confirming pass evaluation, and any
    remediation action that preceded the recovery."""
    __tablename__ = "resolution_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lab_code = Column(String(255), nullable=False, index=True)
    cluster = Column(String(100), nullable=True, index=True)
    failure_class = Column(String(255), nullable=False, index=True)
    failing_eval_id = Column(Integer, nullable=True)
    resolved_eval_id = Column(Integer, nullable=True)
    remediation_id = Column(Integer, nullable=True)
    resolution_type = Column(String(50), nullable=False, index=True)
    resolved_by = Column(String(255), nullable=True)
    resolution_action = Column(Text, nullable=True)
    detected_at = Column(DateTime(timezone=True), nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=False)
    ttr_seconds = Column(Float, nullable=True)
    audit_evidence = Column(JSON, nullable=True)


class LabPlacement(Base):
    """An observed (namespace, lab code) pair for one lab placement.

    The evaluator identifies a lab by its namespace
    (``sandbox-8mpgx-ocp4-cluster``), while reclamation evidence written by an
    AAP destroy job is keyed by the lab code taken from the job name
    (``LB2144``, ``ZT-RHEL-BU-LAB-DEVELOPER-CNV``). No other table carried
    both, so a reclaimed lab could not be matched to its own absence —
    measured 2026-12-09: 0 of 4,785 `namespace_missing` rows reclassified.

    The pair is observable on the AnarchySubject while the lab is alive
    (``job_vars.sandbox_openshift_namespace`` plus the code in the subject
    name) and is destroyed with the subject, so it has to be recorded
    continuously rather than looked up at teardown time. `last_seen_at` makes
    a stale row distinguishable from a live placement; `first_seen_at` bounds
    which reclamations can explain this namespace, so an old reclaim of the
    same lab code does not excuse a newer placement.
    """
    __tablename__ = "lab_placements"

    namespace = Column(String(255), primary_key=True)
    lab_code = Column(String(100), nullable=False, index=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, index=True)


class LabRemediationConfig(Base):
    """Per-lab auto-remediation settings for gradual rollout."""
    __tablename__ = "lab_remediation_config"

    lab_code = Column(String(50), primary_key=True)
    execution_mode = Column(String(30), nullable=False, default="recommend_only")
    max_actions_per_hour = Column(Integer, nullable=False, default=5)
    enabled_by = Column(String(255), nullable=True)
    enabled_at = Column(DateTime(timezone=True), nullable=True)
    notes = Column(Text, nullable=True)


class InvestigationRecord(Base):
    """Persists agent investigation results — replaces transient file storage."""
    __tablename__ = "investigations"
    __table_args__ = (
        Index("idx_inv_lab_fc", "lab_code", "failure_class"),
        Index("idx_inv_status", "status"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(255), unique=True, nullable=False, index=True)
    lab_code = Column(String(255), nullable=False, index=True)
    cluster = Column(String(100), nullable=True, index=True)
    namespace = Column(String(255), nullable=True)
    failure_class = Column(String(255), nullable=True, index=True)
    trigger_type = Column(String(50), nullable=False, default="manual")
    status = Column(String(50), nullable=False, default="queued")
    triggering_eval_id = Column(Integer, nullable=True)
    analysis = Column(Text, nullable=True)
    tool_calls = Column(JSON, nullable=True)
    iterations = Column(Integer, nullable=True)
    model_used = Column(String(255), nullable=True)
    cost_estimate = Column(Float, nullable=True)
    root_cause = Column(String(500), nullable=True)
    remediation_suggestion = Column(Text, nullable=True)
    codebase_link = Column(String(500), nullable=True)
    trust_dimensions = Column(JSON, nullable=True)
    resolved_by_id = Column(Integer, nullable=True)
    error = Column(Text, nullable=True)
    fallback = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    diagnosis_version = Column(Integer, nullable=False, default=1)
    evidence_hash = Column(String(64), nullable=True, index=True)
    review_state = Column(String(30), nullable=False, default="unreviewed")
    reviewed_by = Column(String(255), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    knowledge_match = Column(JSON, nullable=True)
    # Recurrence tracking: deduped trigger attempts attach here instead of
    # spawning a duplicate investigation for a failure we already diagnosed.
    recurrence_count = Column(Integer, nullable=False, default=0)
    last_recurrence_at = Column(DateTime(timezone=True), nullable=True)
    recurrence_log = Column(JSON, nullable=True)  # [{"eval_id", "at", "note"}] capped at 50


class AdjudicationRecord(Base):
    """Model-only review ledger; never changes human review or execution state."""
    __tablename__ = "adjudications"
    __table_args__ = (
        UniqueConstraint("investigation_id", "diagnosis_version", "evidence_hash", name="uq_adjudication_evidence"),
        Index("idx_adjudication_created", "created_at"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    investigation_id = Column(Integer, ForeignKey("investigations.id"), nullable=False)
    diagnosis_version = Column(Integer, nullable=False)
    evidence_hash = Column(String(64), nullable=False)
    status = Column(String(40), nullable=False)
    models = Column(JSON, nullable=False)
    reviews = Column(JSON, nullable=True)
    judge = Column(JSON, nullable=True)
    reason = Column(String(255), nullable=True)
    total_tokens = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class KnownIssue(Base):
    """Fleet-level rollup of investigations that share one root cause.

    An 'issue' is what the platform should show when ten investigations of
    ten namespaces all trace to one Helm chart bug or one unstable router.
    Buckets: platform (infra-side), platform_self (StarGate's own evaluator
    or rubric at fault), lab_family (chart/config artifact shared by labs).
    Upserted by the known-issues detector, keyed on a stable signature.
    """
    __tablename__ = "known_issues"
    __table_args__ = (
        Index("idx_known_issue_status", "status"),
        Index("idx_known_issue_bucket", "bucket"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    signature = Column(String(255), unique=True, nullable=False, index=True)
    bucket = Column(String(30), nullable=False, default="unknown")
    title = Column(String(500), nullable=False)
    failure_class = Column(String(255), nullable=True)
    cluster = Column(String(100), nullable=True)
    artifact_refs = Column(JSON, nullable=True)          # top extracted refs, capped
    namespace_count = Column(Integer, nullable=False, default=0)
    investigation_count = Column(Integer, nullable=False, default=0)
    investigation_ids = Column(JSON, nullable=True)      # capped list, newest first
    representative_investigation_id = Column(Integer, nullable=True)
    top_root_cause_excerpt = Column(Text, nullable=True)
    remediation_excerpt = Column(Text, nullable=True)
    first_seen = Column(DateTime(timezone=True), nullable=True)
    last_seen = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(30), nullable=False, default="open")  # open|mitigated|closed
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)


class SourceEvent(Base):
    """Durable, idempotent external failure event used by investigations."""
    __tablename__ = "source_events"
    __table_args__ = (
        UniqueConstraint("source_system", "source_instance", "source_event_id", name="uq_source_event_identity"),
        Index("idx_source_event_state_seen", "state", "last_seen_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_system = Column(String(50), nullable=False)
    source_instance = Column(String(255), nullable=False)
    source_event_id = Column(String(255), nullable=False)
    evidence_hash = Column(String(64), nullable=False, index=True)
    outcome = Column(String(30), nullable=False, default="fail", index=True)
    state = Column(String(30), nullable=False, default="new", index=True)
    job_id = Column(String(255), nullable=True, index=True)
    controller_url = Column(String(500), nullable=True)
    job_url = Column(String(500), nullable=True)
    task = Column(Text, nullable=True)
    play = Column(Text, nullable=True)
    role = Column(Text, nullable=True)
    guid = Column(String(255), nullable=True, index=True)
    catalog_item = Column(String(255), nullable=True, index=True)
    stage = Column(String(100), nullable=True)
    action = Column(String(100), nullable=True)
    provider = Column(String(100), nullable=True)
    cluster = Column(String(100), nullable=True, index=True)
    failure_class = Column(String(255), nullable=True, index=True)
    normalized_error = Column(Text, nullable=False)
    raw_evidence = Column(JSON, nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    claim_expires_at = Column(DateTime(timezone=True), nullable=True)
    diagnosed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)


class InvestigationSourceEvent(Base):
    __tablename__ = "investigation_source_events"
    __table_args__ = (UniqueConstraint("investigation_id", "source_event_id", name="uq_inv_source_event"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    investigation_id = Column(Integer, ForeignKey("investigations.id"), nullable=False, index=True)
    source_event_id = Column(Integer, ForeignKey("source_events.id"), nullable=False, index=True)
    evidence_hash = Column(String(64), nullable=False)
    diagnosis_version = Column(Integer, nullable=False, default=1)
    claimed_at = Column(DateTime(timezone=True), nullable=False)
    diagnosed_at = Column(DateTime(timezone=True), nullable=True)
    released_at = Column(DateTime(timezone=True), nullable=True)
    release_reason = Column(String(255), nullable=True)


class NotificationDelivery(Base):
    __tablename__ = "notification_deliveries"
    __table_args__ = (UniqueConstraint("channel", "dedup_key", name="uq_notification_channel_key"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    channel = Column(String(50), nullable=False)
    dedup_key = Column(String(255), nullable=False)
    payload_hash = Column(String(64), nullable=False)
    investigation_id = Column(Integer, ForeignKey("investigations.id"), nullable=True, index=True)
    diagnosis_version = Column(Integer, nullable=False, default=1)
    status = Column(String(30), nullable=False, default="pending", index=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    external_message_id = Column(String(255), nullable=True)
    last_error = Column(Text, nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)


class ExternalTicket(Base):
    __tablename__ = "external_tickets"
    __table_args__ = (
        Index("uq_active_ticket_signature", "system", "dedup_signature", unique=True,
              postgresql_where=text("active = true"), sqlite_where=text("active = 1")),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    system = Column(String(30), nullable=False, default="jira")
    dedup_signature = Column(String(255), nullable=False, index=True)
    active = Column(Boolean, nullable=False, default=True)
    ticket_key = Column(String(100), nullable=True, index=True)
    ticket_url = Column(String(500), nullable=True)
    status = Column(String(50), nullable=False, default="draft", index=True)
    investigation_id = Column(Integer, ForeignKey("investigations.id"), nullable=True)
    diagnosis_version = Column(Integer, nullable=False, default=1)
    source_event_ids = Column(JSON, nullable=False, default=list)
    draft_payload = Column(JSON, nullable=False)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class KnowledgeEntry(Base):
    __tablename__ = "knowledge_entries"
    __table_args__ = (UniqueConstraint("signature", "version", name="uq_knowledge_signature_version"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    signature = Column(String(255), nullable=False, index=True)
    version = Column(Integer, nullable=False, default=1)
    active = Column(Boolean, nullable=False, default=True, index=True)
    root_cause = Column(Text, nullable=False)
    remediation = Column(Text, nullable=False)
    metadata_json = Column(JSON, nullable=True)
    provenance = Column(JSON, nullable=False)
    confidence = Column(Float, nullable=True)
    investigation_id = Column(Integer, ForeignKey("investigations.id"), nullable=False)
    reviewed_by = Column(String(255), nullable=False)
    reviewed_at = Column(DateTime(timezone=True), nullable=False)
    retired_at = Column(DateTime(timezone=True), nullable=True)
    acceptance_count = Column(Integer, nullable=False, default=0)
    rejection_count = Column(Integer, nullable=False, default=0)


class TrendSignal(Base):
    __tablename__ = "trend_signals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_key = Column(String(255), unique=True, nullable=False, index=True)
    signal_type = Column(String(100), nullable=False, index=True)
    catalog_item = Column(String(255), nullable=True, index=True)
    failure_class = Column(String(255), nullable=True, index=True)
    current_rate = Column(Float, nullable=True)
    baseline_rate = Column(Float, nullable=True)
    failure_count = Column(Integer, nullable=False)
    evidence = Column(JSON, nullable=False)
    status = Column(String(30), nullable=False, default="open", index=True)
    detected_at = Column(DateTime(timezone=True), nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)


class CapacityForecastRecord(Base):
    """One persisted capacity-forecast/v1 cycle — the authority gate's
    evidence base (A-track). Supply unobserved is NULL, never zero;
    accuracy measurement compares these records against realized session
    outcomes as they accumulate."""

    __tablename__ = "capacity_forecasts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    generated_at = Column(DateTime(timezone=True), nullable=False, index=True)
    window_hours = Column(Integer, nullable=False)
    risk = Column(String(20), nullable=False)
    authority = Column(String(20), nullable=False, default="advisory")
    supply_vm_slots = Column(Float, nullable=True)  # unobserved = NULL
    supply_basis = Column(String(50), nullable=True)
    sessions_total = Column(Integer, nullable=False, default=0)
    sessions_with_profiles = Column(Integer, nullable=False, default=0)
    sessions_fallback = Column(Integer, nullable=False, default=0)
    peak_hour = Column(JSON, nullable=True)
    hourly = Column(JSON, nullable=True)


class RotationSnapshot(Base):
    """One provider's rotation state on one day.

    Two sources write here and they never overwrite each other:
    - `collectors/rotation_sync.py` owns the ticket counters (Jira).
    - `POST /integration/rotation-snapshot` owns the verified-live counters
      (the admin-run audit — StarGate's cluster-reader SA cannot read Secrets).

    The unique key is (day, provider) so both writers are idempotent and the
    trend is one row per provider per day.
    """

    __tablename__ = "rotation_snapshots"
    __table_args__ = (
        UniqueConstraint("snapshot_date", "provider", name="uq_rotation_snapshot_day_provider"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_date = Column(Date, nullable=False, index=True)
    provider = Column(String(80), nullable=False)
    tickets = Column(Integer, nullable=False, default=0)
    closed = Column(Integer, nullable=False, default=0)
    in_progress = Column(Integer, nullable=False, default=0)
    new = Column(Integer, nullable=False, default=0)
    unassigned = Column(Integer, nullable=False, default=0)
    verified_live = Column(Integer, nullable=False, default=0)
    live_locations = Column(Integer, nullable=False, default=0)
    untracked_live = Column(Integer, nullable=False, default=0)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    synced_at = Column(DateTime(timezone=True), nullable=True)


class RotationTicket(Base):
    """One Jira child ticket from the Turkey Vulture epic.

    The rotation page shows counts; a provider row opens into these. Written by
    `collectors/rotation_sync.py` on the same pull that writes the counters, so
    the drill-down never queries Jira and cannot disagree with the table.
    Pruned on every sync: the epic is the universe.
    """

    __tablename__ = "rotation_tickets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    issue_key = Column(String(40), nullable=False, unique=True, index=True)
    provider = Column(String(80), nullable=False, index=True)
    summary = Column(Text, nullable=False)
    status = Column(String(40), nullable=False)
    assignee = Column(String(120), nullable=True)
    synced_at = Column(DateTime(timezone=True), nullable=True)


class RotationCredential(Base):
    """One live credential value on one audit day — hash id, never the value.

    Aggregates cannot answer "is this ticket's credential still live?". These
    rows carry the sha256[:16] id, where it lives, how many copies, and whether
    a ticket covers it. The audit produces them; StarGate only stores and joins.
    """

    __tablename__ = "rotation_credentials"
    __table_args__ = (
        UniqueConstraint("snapshot_date", "credential_id", name="uq_rotation_credential_day_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_date = Column(Date, nullable=False, index=True)
    credential_id = Column(String(32), nullable=False, index=True)
    provider = Column(String(80), nullable=False, index=True)
    credential = Column(String(200), nullable=False)
    live_copies = Column(Integer, nullable=False, default=0)
    clusters = Column(String(500), nullable=True)
    example_location = Column(String(300), nullable=True)
    coverage = Column(String(30), nullable=True)
    jira_keys = Column(String(200), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)


class PrecisionDigest(Base):
    """A stored weekly precision narrative — the RAG-safe half of the numbers.

    Tables belong behind tools; a digest is a document that can be cited. One
    row per period; the latest is added to the `ask` corpus.
    """

    __tablename__ = "precision_digests"

    id = Column(Integer, primary_key=True, autoincrement=True)
    period = Column(String(20), nullable=False, unique=True)
    markdown = Column(Text, nullable=False)
    generated_at = Column(DateTime(timezone=True), nullable=False, index=True)


class MCPCall(Base):
    """One audited MCP request — who called what, when.

    Logs rotate in hours, so "which tools are people actually using" was
    unanswerable. This is the durable record: key id (hash prefix), method,
    tool. Never the question text or the key itself.
    """

    __tablename__ = "mcp_calls"

    id = Column(Integer, primary_key=True, autoincrement=True)
    called_at = Column(DateTime(timezone=True), nullable=False, index=True)
    key_id = Column(String(16), nullable=False, index=True)
    method = Column(String(40), nullable=False)
    tool = Column(String(80), nullable=True, index=True)
    path = Column(String(80), nullable=True)
