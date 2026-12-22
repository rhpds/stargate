"""Core CRUD/query endpoints — runs, stages, evidence, evaluation, labs, clusters, events, constraints."""

import hashlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db.database import get_db
from db import repository
from engine.models import (
    Evidence,
    EvidenceResource,
    Run,
    RunStatus,
    Stage,
    StageOutcome,
    StageResult,
    StageStatus,
)
from engine.rubric_evaluator import evaluate_rubric

from api.schemas import (
    CompleteRunRequest,
    CreateRunRequest,
    SubmitEvidenceRequest,
    SubmitEvidenceBatchRequest,
    EvaluateRequest,
    EvaluateResponse,
)
from api.routers._shared import (
    _event_bus,
    _load_latest_babylon,
    _load_agnosticv_constraints,
    _load_rubric_for_stage,
    limiter,
    require_admin,
    RUBRIC_DIR,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def build_run_id(demo_id: str, namespace: str, now: datetime) -> str:
    """Build a run id that cannot collide across namespaces.

    The id used to be ``{demo_id}-{timestamp}``. A tier-3 batch evaluates many
    namespaces of the same family, and every namespace in a family shares one
    ``demo_id`` (``sandbox-47sld-ocp4-cluster`` and ``sandbox-z9cxn-ocp4-cluster``
    are both ``ocp4-cluster``). Two of them collected in the same second
    therefore produced the *same* run id: the second one hit the 409 below and
    its whole evaluation was thrown away. Measured on the live store: 21
    same-second collisions among same-``demo_id`` runs in six hours, and one
    dropped namespace was logged as "evaluated but not persisted: HTTP 409".

    The namespace suffix keeps a deliberate property: the same namespace retried
    within the same second still produces the same id, so the idempotent retry
    path (a slow first attempt that already committed) keeps working. Only
    *different* namespaces are separated.
    """
    stamp = now.strftime("%Y%m%d-%H%M%S")
    digest = hashlib.sha1(namespace.encode("utf-8")).hexdigest()[:6]
    return f"{demo_id}-{stamp}-{digest}"


@router.post("/runs", status_code=201)
def create_run(req: CreateRunRequest, db: Session = Depends(get_db), _auth=Depends(require_admin)):
    run_id = req.run_id or build_run_id(
        req.demo_id, req.namespace, datetime.now(timezone.utc)
    )
    run = Run(
        run_id=run_id,
        demo_id=req.demo_id,
        namespace=req.namespace,
        requested_by=req.requested_by,
        status=RunStatus.PENDING,
        rubric_version=req.rubric_version,
        git_sha=req.git_sha,
    )
    existing = repository.get_run(db, run_id)
    if existing:
        raise HTTPException(status_code=409, detail=f"Run {run_id} already exists")

    # Store lab_code and cluster_name on the DB record
    from db.models import RunRecord
    try:
        result = repository.create_run(db, run)
    except IntegrityError:
        # Lost a race: a concurrent POST (e.g. a scanner retry whose first
        # attempt was slow to respond but did commit) inserted this run_id
        # between our existence check and the INSERT. Idempotent success —
        # the run exists, the caller proceeds to stages. Without this, the
        # race 500s and the whole scan cycle's evidence is dropped (4/hour
        # observed in production, Nov 11 2026).
        db.rollback()
        existing = repository.get_run(db, run_id)
        if existing is not None:
            return existing
        raise
    if req.lab_code or req.cluster_name:
        record = db.query(RunRecord).filter(RunRecord.run_id == run_id).first()
        if record:
            if req.lab_code:
                record.lab_code = req.lab_code
            if req.cluster_name:
                record.cluster_name = req.cluster_name
            db.commit()
    return result


@router.get("/runs/{run_id}")
def get_run(run_id: str, db: Session = Depends(get_db)):
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return run


@router.get("/runs")
def list_runs(limit: int = Query(default=100, le=500), offset: int = 0, db: Session = Depends(get_db)):
    return repository.list_runs(db, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

@router.post("/runs/{run_id}/stages/{stage_id}/start", status_code=201)
def start_stage(run_id: str, stage_id: str, db: Session = Depends(get_db), _auth=Depends(require_admin)):
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    existing = repository.get_stage(db, run_id, stage_id)
    if existing:
        raise HTTPException(status_code=409, detail=f"Stage {stage_id} already exists")
    if run.status == RunStatus.PENDING:
        repository.update_run_status(db, run_id, RunStatus.RUNNING)
    stage = Stage(
        run_id=run_id,
        stage_id=stage_id,
        status=StageStatus.RUNNING,
        started_at=datetime.now(timezone.utc),
    )
    return repository.create_stage(db, stage)


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------

def _evidence_from_request(run_id: str, stage_id: str, req: SubmitEvidenceRequest,
                           default_timestamp: datetime) -> Evidence:
    """Turn one request item into a domain ``Evidence``.

    Server-generated IDs use the full 32-hex uuid4 space. The original 8-hex
    prefix (4.3B space) collided once the evidence table passed ~70M rows
    (Nov 2026: 70.5M rows, 27GB): every insert had a ~1.6% birthday-collision
    chance, producing ~10 dropped-evidence 500s per minute fleet-wide (56k
    UniqueViolations in 4 days of postgres logs).
    """
    ts = datetime.fromisoformat(req.timestamp) if req.timestamp else default_timestamp
    resource = EvidenceResource(**req.resource) if req.resource else None
    return Evidence(
        evidence_id=req.evidence_id or f"ev-{uuid4().hex}",
        run_id=run_id,
        stage_id=stage_id,
        type=req.type,
        source=req.source,
        resource=resource,
        observed=req.observed,
        result=StageOutcome(req.result),
        timestamp=ts,
        raw_ref=req.raw_ref,
    )


@router.post("/runs/{run_id}/stages/{stage_id}/evidence", status_code=201)
def submit_evidence(run_id: str, stage_id: str, req: SubmitEvidenceRequest,
                    db: Session = Depends(get_db), _auth=Depends(require_admin)):
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    stage = repository.get_stage(db, run_id, stage_id)
    if not stage:
        raise HTTPException(status_code=404, detail=f"Stage {stage_id} not found")

    evidence = _evidence_from_request(run_id, stage_id, req, datetime.now(timezone.utc))
    # Collision-resilient insert: a client-supplied duplicate is a 409; a
    # server-generated collision (legacy 8-hex rows, or cosmic bad luck)
    # redraws instead of dropping the evidence with a 500.
    for _ in range(3):
        try:
            return repository.create_evidence(db, evidence)
        except IntegrityError:
            db.rollback()
            if req.evidence_id:
                raise HTTPException(status_code=409, detail=f"Evidence {req.evidence_id} already exists")
            evidence.evidence_id = f"ev-{uuid4().hex}"
    raise HTTPException(status_code=500, detail="Could not generate a unique evidence id")


@router.post("/runs/{run_id}/stages/{stage_id}/evidence/batch", status_code=201)
def submit_evidence_batch(run_id: str, stage_id: str, req: SubmitEvidenceBatchRequest,
                          db: Session = Depends(get_db), _auth=Depends(require_admin)):
    """Insert a stage's evidence in one request and one commit.

    The rows are identical to what ``submit_evidence`` accepts one at a time;
    only the transport changes. A batch that hits a duplicate id falls back to
    per-row inserts so one collision cannot cost the whole stage — rows are
    reported, never dropped silently.
    """
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    stage = repository.get_stage(db, run_id, stage_id)
    if not stage:
        raise HTTPException(status_code=404, detail=f"Stage {stage_id} not found")

    now = datetime.now(timezone.utc)
    evidence = [_evidence_from_request(run_id, stage_id, item, now) for item in req.items]

    try:
        ids = repository.create_evidence_batch(db, evidence)
        return {"created": len(ids), "evidence_ids": ids, "failed": []}
    except IntegrityError:
        db.rollback()

    created: List[str] = []
    failed: List[Dict] = []
    for index, item in enumerate(evidence):
        try:
            repository.create_evidence(db, item)
            created.append(item.evidence_id)
        except IntegrityError:
            db.rollback()
            failed.append({
                "index": index,
                "evidence_id": item.evidence_id,
                "detail": f"Evidence {item.evidence_id} already exists",
            })
    return {"created": len(created), "evidence_ids": created, "failed": failed}


# ---------------------------------------------------------------------------
# Evaluate
# ---------------------------------------------------------------------------

@router.post("/runs/{run_id}/stages/{stage_id}/evaluate", response_model=EvaluateResponse)
def evaluate_stage(run_id: str, stage_id: str, req: EvaluateRequest,
                   db: Session = Depends(get_db), _auth=Depends(require_admin)):
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    stage = repository.get_stage(db, run_id, stage_id)
    if not stage:
        raise HTTPException(status_code=404, detail=f"Stage {stage_id} not found")

    rubric = _load_rubric_for_stage(stage_id)
    if not rubric:
        raise HTTPException(status_code=404, detail=f"No rubric found for stage {stage_id}")

    if req.evidence is not None:
        evidence_data = req.evidence
    else:
        evidence_records = repository.list_evidence_for_stage(db, run_id, stage_id)
        evidence_data = {}
        for ev in evidence_records:
            evidence_data.update(ev.observed)

    result = evaluate_rubric(rubric, evidence_data)

    # Get lab_code and cluster_name from the run's DB record
    from db.models import RunRecord
    run_record = db.query(RunRecord).filter(RunRecord.run_id == run_id).first()
    lab_code = run_record.lab_code if run_record else None
    cluster_name = run_record.cluster_name if run_record else None

    # Teardown is not failure (E1, decision D1). Before anything downstream
    # reads `result` — stage status, the bus event, the stored row — an
    # absence explained by a recorded reclamation becomes a tagged pass. Doing
    # it here rather than in `create_evaluation` is what keeps the three
    # consistent: the stage would otherwise be FAILED and the event
    # `evaluation.failed` while the row says pass.
    #
    # Guarded by `explains_absence` so the two lifecycle queries only run for
    # the observation they can change: this endpoint takes ~2.3 evaluations a
    # second, and a lookup on every one of them to answer a question that only
    # applies to `namespace_missing` would be a scan per stage.
    lifecycle_state = None
    if lab_code:
        from engine import lifecycle
        if lifecycle.explains_absence(result):
            result, lifecycle_state = lifecycle.apply(
                result,
                repository.reclamation_state_for(db, lab_code=lab_code),
            )
        if lifecycle_state is None and result.outcome == StageOutcome.FAIL:
            # Idle-stop is evidence-local, not a DB lookup: the annotation is
            # in this request's evidence, so the guard is a dict read.
            result, lifecycle_state = lifecycle.apply_idle_stop(result, evidence_data)

    stage_status = StageStatus.PASSED
    if result.outcome == StageOutcome.FAIL:
        stage_status = StageStatus.FAILED
    elif result.outcome == StageOutcome.WARN:
        stage_status = StageStatus.WARNED
    elif result.outcome == StageOutcome.INDETERMINATE:
        stage_status = StageStatus.INDETERMINATE

    stage_result = StageResult(
        outcome=result.outcome,
        failure_class=result.failure_class,
        message=result.message,
    )
    repository.update_stage(db, run_id, stage_id, status=stage_status, result=stage_result)

    criteria = [
        {"name": c.name, "required": c.required, "passed": c.passed,
         "present": c.present}
        for c in result.criteria_results
    ]

    # lab_code and cluster_name were read above, before the lifecycle
    # reconciliation needed them.
    repository.create_evaluation(
        db, run_id, stage_id,
        outcome=result.outcome.value,
        failure_class=result.failure_class,
        message=result.message,
        criteria_results=criteria,
        lab_code=lab_code,
        cluster_name=cluster_name,
        lifecycle_state=lifecycle_state,
    )

    # Emit event
    from events.models import Event as StarGateEvent
    event_type = {
        "pass": "evaluation.passed",
        "warn": "evaluation.warned",
        "fail": "evaluation.failed",
        "indeterminate": "evaluation.indeterminate",
    }.get(result.outcome.value, "evaluation.failed")

    if result.outcome.value == "fail" and not result.failure_class:
        event_type = "failure.unclassified"

    _event_bus.emit(StarGateEvent(
        event_type=event_type,
        run_id=run_id,
        stage_id=stage_id,
        lab_code=lab_code,
        cluster_name=cluster_name,
        outcome=result.outcome.value,
        failure_class=result.failure_class,
        message=result.message,
    ))

    return {
        "stage_id": result.stage_id,
        "outcome": result.outcome.value,
        "failure_class": result.failure_class,
        "message": result.message,
        "criteria": criteria,
    }


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@router.post("/runs/{run_id}/complete")
def complete_run(run_id: str, req: CompleteRunRequest,
                 db: Session = Depends(get_db), _auth=Depends(require_admin)):
    """Close a run and stamp `completed_at`.

    Without this the CLI-created runs never left `running`: 541,317 of 551,765
    production runs were open, which silently broke MTTR, duration and
    last-passing-run queries.
    """
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    if req.status not in ("completed", "failed"):
        raise HTTPException(status_code=400, detail="status must be completed or failed")

    repository.update_run_status(
        db, run_id, RunStatus(req.status),
        completed_at=datetime.now(timezone.utc),
    )
    return {"run_id": run_id, "status": req.status}


@router.get("/runs/{run_id}/report")
def get_run_report(run_id: str, db: Session = Depends(get_db)):
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    stages = repository.list_stages(db, run_id)
    stage_reports = []
    passed = failed = warned = pending_count = indeterminate = 0

    for s in stages:
        evidence_list = repository.list_evidence_for_stage(db, run_id, s.stage_id)
        outcome = s.result.outcome.value if s.result else None
        stage_reports.append({
            "stage_id": s.stage_id,
            "status": s.status.value,
            "outcome": outcome,
            "failure_class": s.result.failure_class if s.result else None,
            "message": s.result.message if s.result else None,
            "duration_seconds": s.duration_seconds,
            "evidence_count": len(evidence_list),
        })
        if s.status == StageStatus.PASSED:
            passed += 1
        elif s.status == StageStatus.FAILED:
            failed += 1
        elif s.status == StageStatus.WARNED:
            warned += 1
        elif s.status == StageStatus.INDETERMINATE:
            indeterminate += 1
        else:
            pending_count += 1

    return {
        "run_id": run.run_id,
        "demo_id": run.demo_id,
        "namespace": run.namespace,
        "status": run.status.value,
        "rubric_version": run.rubric_version,
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "stages": stage_reports,
        "passed": passed,
        "failed": failed,
        "warned": warned,
        "pending": pending_count,
        "indeterminate": indeterminate,
    }


@router.get("/runs/{run_id}/showroom")
def get_run_showroom(run_id: str, db: Session = Depends(get_db)):
    """The showroom context for a run, from stored evidence.

    A failed sandbox is deleted, but the Route and ShowroomHealth evidence are
    retained for the run-retention window. This is the URL, status, ready
    endpoint count and catalog item needed to reproduce the failure.
    """
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    context = repository.get_run_showroom_context(db, run_id)
    if context is None:
        raise HTTPException(status_code=404, detail=f"No evidence for run {run_id}")
    return {"namespace": run.namespace, **context}


# ---------------------------------------------------------------------------
# Bundle (Stage 3 -- with history)
# ---------------------------------------------------------------------------

@router.get("/runs/{run_id}/bundle")
def get_bundle(run_id: str, db: Session = Depends(get_db)):
    run = repository.get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")

    stages = repository.list_stages(db, run_id)

    # Current evaluation
    current_stages = []
    lab_code = None
    cluster_name = None

    for s in stages:
        stage_data = {
            "stage_id": s.stage_id,
            "outcome": s.result.outcome.value if s.result else None,
            "failure_class": s.result.failure_class if s.result else None,
            "message": s.result.message if s.result else None,
        }
        current_stages.append(stage_data)

    # Try to find lab_code and cluster_name from evaluations
    evals = repository.list_evaluations(db, limit=5)
    for ev in evals:
        if ev.run_id == run_id:
            lab_code = ev.lab_code
            cluster_name = ev.cluster_name
            break

    # History: past evaluations for the same lab
    history = []
    if lab_code:
        history = repository.get_evaluation_history(
            db, lab_code=lab_code, cluster_name=cluster_name, limit=20
        )

    # Failure class frequency
    failure_frequency = {}
    if lab_code:
        failure_frequency = repository.get_failure_class_frequency(
            db, lab_code=lab_code, cluster_name=cluster_name
        )

    # Last passing run
    last_pass = None
    if lab_code:
        last_pass = repository.get_last_passing_run(db, lab_code=lab_code)

    # Cluster context
    cluster_summary = None
    if cluster_name:
        cluster_summary = repository.get_cluster_failure_summary(db, cluster_name=cluster_name)

    # AgnosticV constraints
    agnosticv_constraints = _load_agnosticv_constraints(lab_code)

    return {
        "run_id": run.run_id,
        "lab_code": lab_code,
        "cluster_name": cluster_name,
        "current": {"stages": current_stages},
        "history": history,
        "failure_frequency": failure_frequency,
        "last_passing_run": last_pass,
        "cluster_summary": cluster_summary,
        "constraints": agnosticv_constraints,
    }


# ---------------------------------------------------------------------------
# History & Aggregation (labs / clusters)
# ---------------------------------------------------------------------------

@router.get("/labs/{lab_code}/history")
def get_lab_history(
    lab_code: str,
    cluster: Optional[str] = None,
    stage: Optional[str] = None,
    limit: int = 20,
    db: Session = Depends(get_db),
):
    """Get evaluation history for a lab."""
    return repository.get_evaluation_history(
        db, lab_code=lab_code, cluster_name=cluster, stage_id=stage, limit=limit
    )


@router.get("/labs/session-coverage")
def get_session_coverage(hours_back: int = 6, hours_ahead: int = 6,
                         db: Session = Depends(get_db)):
    """Planned seats vs provisioned/healthy labs for sessions in the window."""
    from api.routers.capacity import _lab_code_resolution
    from collectors.labagator.collect_labagator import collect_sessions
    from engine.session_coverage import coverage

    return coverage(
        db, collect_sessions() or [], _lab_code_resolution(),
        hours_back=hours_back, hours_ahead=hours_ahead,
    )


@router.get("/labs/live")
def get_live_labs(window_hours: int = 2, limit: int = 500,
                  db: Session = Depends(get_db)):
    """Current state of every lab seen in the window."""
    return repository.live_labs(db, window_hours=window_hours, limit=limit)


@router.get("/labs/{lab_code}/story")
def get_lab_story(lab_code: str, hours: int = 168, db: Session = Depends(get_db)):
    """One lab's whole loop: signal, classification, decision, action, learning."""
    return repository.lab_story(db, lab_code, hours=hours)


@router.get("/labs/{lab_code}/session")
def get_lab_session(lab_code: str, hours: int = 168, db: Session = Depends(get_db)):
    """One lab's timeline assembled from stored evidence and evaluations."""
    return repository.lab_session(db, lab_code, hours=hours)


@router.get("/labs/{lab_code}/failures")
def get_lab_failures(
    lab_code: str,
    cluster: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Get failure class frequency for a lab."""
    return repository.get_failure_class_frequency(db, lab_code=lab_code, cluster_name=cluster)


@router.get("/clusters/{cluster_name}/summary")
def get_cluster_summary(cluster_name: str, db: Session = Depends(get_db)):
    """Get aggregated failure data for a cluster."""
    return repository.get_cluster_failure_summary(db, cluster_name=cluster_name)


@router.get("/clusters/{cluster_name}/failures")
def get_cluster_failures(cluster_name: str, db: Session = Depends(get_db)):
    """Get failure class frequency for a cluster."""
    return repository.get_failure_class_frequency(db, cluster_name=cluster_name)


@router.get("/clusters/{cluster_name}/namespaces")
def get_cluster_namespaces(cluster_name: str, db: Session = Depends(get_db)):
    """Get per-namespace stats for a cluster."""
    from api.routers.dashboard import _is_ecosystem_ns
    namespaces = repository.get_namespaces_for_cluster(db, cluster_name=cluster_name)
    for ns in namespaces:
        ns["is_ecosystem"] = _is_ecosystem_ns(ns["namespace"])
    return {"cluster": cluster_name, "namespaces": namespaces}


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@router.get("/events")
def get_events(
    event_type: Optional[str] = None,
    cluster: Optional[str] = None,
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """Query events -- combines in-memory (current session) with persisted DB (survives restarts)."""
    from db.models import EventLog

    # Try DB first for durable history
    query = db.query(EventLog).filter(EventLog.filtered == False)
    if event_type:
        query = query.filter(EventLog.event_type == event_type)
    if cluster:
        query = query.filter(EventLog.cluster_name == cluster)
    db_events = query.order_by(EventLog.id.desc()).limit(limit).all()

    if db_events:
        return [
            {
                "event_id": e.event_id,
                "event_type": e.event_type,
                "timestamp": e.timestamp.isoformat() if e.timestamp else None,
                "run_id": e.run_id,
                "stage_id": e.stage_id,
                "lab_code": e.lab_code,
                "cluster_name": e.cluster_name,
                "outcome": e.outcome,
                "failure_class": e.failure_class,
                "message": e.message,
                "priority": e.priority,
                "metadata": e.metadata_json or {},
                "filtered": e.filtered,
                "correlated": False,
                "systemic": e.systemic,
                "deduplicated": False,
                "blast_radius": e.blast_radius,
            }
            for e in db_events
        ]

    # Fallback to in-memory
    events = _event_bus.get_recent(event_type=event_type, limit=limit)
    if cluster:
        events = [e for e in events if e.get("cluster_name") == cluster]
    return events


@router.get("/events/summary")
def get_events_summary(db: Session = Depends(get_db)):
    """Summary of event activity -- from DB for durability."""
    from db.models import EventLog
    from sqlalchemy import func

    total = db.query(func.count(EventLog.id)).scalar() or 0
    filtered = db.query(func.count(EventLog.id)).filter(EventLog.filtered == True).scalar() or 0
    systemic = db.query(func.count(EventLog.id)).filter(EventLog.systemic == True).scalar() or 0
    escalated = 0  # Would need metadata_json query

    by_type: Dict = {}
    type_counts = db.query(EventLog.event_type, func.count(EventLog.id)).group_by(EventLog.event_type).all()
    for event_type, count in type_counts:
        by_type[event_type] = count

    # Fall back to in-memory if DB empty
    if total == 0:
        history = _event_bus.history
        total = len(history)
        filtered = sum(1 for e in history if e.filtered)
        for e in history:
            by_type[e.event_type] = by_type.get(e.event_type, 0) + 1
        systemic = sum(1 for e in history if e.systemic)
        escalated = sum(1 for e in history if e.metadata.get("escalate"))

    return {
        "total_events": total,
        "filtered": filtered,
        "delivered": total - filtered,
        "systemic": systemic,
        "escalated": escalated,
        "by_type": by_type,
        "filter_rate": round(filtered / max(total, 1) * 100, 1),
    }


@router.post("/events/consumers")
def register_consumer(body: Dict, _auth=Depends(require_admin)):
    """Register a webhook consumer."""
    url = body.get("url")
    event_types = body.get("event_types")
    if not url:
        raise HTTPException(status_code=422, detail="url is required")
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=422, detail="url must use http or https")
    import socket
    import ipaddress
    hostname = parsed.hostname or ""
    blocked_names = (".svc", "kubernetes.default", "metadata.google", "localhost")
    if any(b in hostname for b in blocked_names):
        raise HTTPException(status_code=422, detail="url targets a blocked internal address")
    try:
        addrs = socket.getaddrinfo(hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
        for _fam, _type, _proto, _canon, sockaddr in addrs:
            ip = ipaddress.ip_address(sockaddr[0])
            if ip.is_private or ip.is_reserved or ip.is_loopback or ip.is_link_local:
                raise HTTPException(status_code=422, detail="url resolves to a blocked private/reserved address")
    except socket.gaierror:
        raise HTTPException(status_code=422, detail="url hostname cannot be resolved")
    from events.consumers import WebhookConsumer
    consumer = WebhookConsumer(url=url, event_types=event_types)
    _event_bus.register_consumer(consumer)
    return {"registered": True, "url": url, "event_types": event_types}


# ---------------------------------------------------------------------------
# Constraints
# ---------------------------------------------------------------------------

@router.get("/constraints/{lab_id}")
def get_lab_constraints(lab_id: str):
    """Get AgnosticV constraints for a lab."""
    constraints = _load_agnosticv_constraints(lab_id)
    if not constraints:
        raise HTTPException(status_code=404, detail=f"No constraints found for {lab_id}")
    return constraints


_LAB_MAPPINGS_TTL = float(os.environ.get("STARGATE_LAB_MAPPINGS_TTL", "60"))
_lab_mappings_cache: Dict[str, object] = {"ts": 0.0, "data": None}


def _lab_mapping_payload(rows) -> List[Dict]:
    """Collapse LabMapping rows into one entry per namespace pattern.

    ``lab_mappings`` accumulates a row per namespace that has ever existed, and
    every row of a family carries the *same* wildcard pattern with its own
    namespace as lab_code. 133,346 rows therefore describe 13 distinct
    patterns; shipping all of them meant a 16.7 MB response and ~2.9 s of ORM
    object construction per call. ``guid:`` rows are Babylon placement
    identities (101,121 of the table) and are not usable as a lab code.

    The returned ``lab_code`` is the lexicographically smallest one for the
    pattern — kept only so existing readers see a stable string. It is NOT a
    lab identity: because the pattern is a wildcard, that row belongs to some
    arbitrary namespace in the family. The scanner identifies labs by
    namespace.
    """
    seen: Dict[str, Dict] = {}
    for lab_code, pattern, ci_base, clusters in rows:
        lab_code = lab_code or ""
        pattern = pattern or ""
        if not pattern or not lab_code or lab_code.startswith("guid:"):
            continue
        current = seen.get(pattern)
        if current is None or lab_code < current["lab_code"]:
            seen[pattern] = {
                "lab_code": lab_code,
                "namespace_pattern": pattern,
                "ci_base": ci_base,
                "clusters": clusters,
            }
    return [seen[k] for k in sorted(seen)]


@router.get("/labs/mappings")
def get_lab_mappings():
    """Namespace patterns from LabMapping, deduped and cached.

    Deliberately a plain ``def``: the query and the JSON encode are blocking,
    and as an ``async def`` this handler ran them on the event loop. With a
    multi-megabyte payload that stalled every other request in the process,
    including ``/health`` — which is what pushed the pod past its 3 s readiness
    probe and made the Service flap.
    """
    now = time.monotonic()
    cached = _lab_mappings_cache["data"]
    if cached is not None and now - float(_lab_mappings_cache["ts"]) < _LAB_MAPPINGS_TTL:
        return {"mappings": cached}

    from db.database import get_db
    from db.models import LabMapping

    db = next(get_db())
    try:
        rows = (
            db.query(
                LabMapping.lab_code,
                LabMapping.namespace_pattern,
                LabMapping.ci_base,
                LabMapping.clusters,
            )
            .filter(LabMapping.namespace_pattern.isnot(None))
            .filter(~LabMapping.lab_code.like("guid:%"))
            .all()
        )
    finally:
        db.close()

    payload = _lab_mapping_payload(rows)
    _lab_mappings_cache["data"] = payload
    _lab_mappings_cache["ts"] = time.monotonic()
    return {"mappings": payload}


@router.put("/labs/mappings")
async def upsert_lab_mapping(req: dict, _auth=Depends(require_admin)):
    """Upsert a lab mapping — scanner calls this to persist lab name resolution."""
    from db.database import get_db
    from db.models import LabMapping
    from datetime import datetime, timezone
    db = next(get_db())
    try:
        lab_code = req.get("lab_code", "")
        if not lab_code:
            return {"error": "lab_code required"}
        existing = db.query(LabMapping).filter(LabMapping.lab_code == lab_code).first()
        if existing:
            if req.get("ci_name"):
                existing.ci_name = req["ci_name"]
            if req.get("ci_base"):
                existing.ci_base = req["ci_base"]
            if req.get("ci_slug"):
                existing.ci_slug = req["ci_slug"]
            if req.get("namespace_pattern"):
                existing.namespace_pattern = req["namespace_pattern"]
            if req.get("clusters"):
                existing.clusters = req["clusters"]
            if req.get("owner"):
                existing.owner = req["owner"]
            if req.get("cloud"):
                existing.cloud = req["cloud"]
            existing.updated_at = datetime.now(timezone.utc)
        else:
            db.add(LabMapping(
                lab_code=lab_code,
                ci_name=req.get("ci_name"),
                ci_base=req.get("ci_base"),
                ci_slug=req.get("ci_slug"),
                namespace_pattern=req.get("namespace_pattern"),
                clusters=req.get("clusters"),
                owner=req.get("owner"),
                cloud=req.get("cloud"),
                updated_at=datetime.now(timezone.utc),
            ))
        db.commit()
        return {"status": "ok", "lab_code": lab_code}
    finally:
        db.close()


@router.put("/labs/guid-mapping")
async def upsert_guid_mapping(req: dict, _auth=Depends(require_admin)):
    """Store a guid → catalog item mapping from ResourceClaims."""
    from db.database import get_db
    from db.models import LabMapping
    from datetime import datetime, timezone
    db = next(get_db())
    try:
        guid = req.get("lab_code", "")
        if not guid:
            return {"error": "lab_code (guid) required"}
        key = f"guid:{guid}"
        existing = db.query(LabMapping).filter(LabMapping.lab_code == key).first()
        if existing:
            if req.get("ci_name"):
                existing.ci_name = req["ci_name"]
            if req.get("ci_base"):
                existing.ci_base = req["ci_base"]
            if req.get("ci_slug"):
                existing.ci_slug = req["ci_slug"]
            if req.get("agnosticv_path"):
                existing.agnosticv_path = req["agnosticv_path"]
            existing.updated_at = datetime.now(timezone.utc)
        else:
            db.add(LabMapping(
                lab_code=key,
                ci_name=req.get("ci_name"),
                ci_base=req.get("ci_base"),
                ci_slug=req.get("ci_slug"),
                agnosticv_path=req.get("agnosticv_path"),
                namespace_pattern=f"sandbox-{guid}-*",
                updated_at=datetime.now(timezone.utc),
            ))
        db.commit()
        return {"status": "ok", "guid": guid}
    finally:
        db.close()


@router.put("/labs/guid-mapping-batch")
async def upsert_guid_mapping_batch(req: dict, _auth=Depends(require_admin)):
    """Batch upsert guid → lab mappings from Babylon worker."""
    from db.database import get_db
    from db.models import LabMapping
    from datetime import datetime, timezone
    db = next(get_db())
    try:
        mappings = req.get("mappings", [])
        now = datetime.now(timezone.utc)
        persisted = 0
        for m in mappings:
            guid = m.get("lab_code", "")
            if not guid:
                continue
            key = f"guid:{guid}"
            existing = db.query(LabMapping).filter(LabMapping.lab_code == key).first()
            if existing:
                if m.get("ci_name"):
                    existing.ci_name = m["ci_name"]
                if m.get("ci_base"):
                    existing.ci_base = m["ci_base"]
                if m.get("ci_slug"):
                    existing.ci_slug = m["ci_slug"]
                if m.get("agnosticv_path"):
                    existing.agnosticv_path = m["agnosticv_path"]
                existing.updated_at = now
            else:
                db.add(LabMapping(
                    lab_code=key,
                    ci_name=m.get("ci_name"),
                    ci_base=m.get("ci_base"),
                    ci_slug=m.get("ci_slug"),
                    agnosticv_path=m.get("agnosticv_path"),
                    namespace_pattern=f"sandbox-{guid}-*",
                    updated_at=now,
                ))
            persisted += 1
        db.commit()
        return {"status": "ok", "persisted": persisted}
    finally:
        db.close()


@router.get("/api/failure-classes")
async def get_failure_classes():
    """Return all failure classes in normalized shared schema for cross-product sync."""
    from engine.failure_class_loader import get_all_classes
    from contracts.failure_class_schema import normalize_raw_class
    raw = get_all_classes()
    normalized = [normalize_raw_class(c) for c in raw]
    return {"classes": normalized, "count": len(normalized)}


@router.get("/constraints")
def list_all_constraints():
    """List constraints for all Summit 2026 labs."""
    agnosticv_dir = Path(__file__).parent.parent.parent.parent / "github review" / "agnosticv"
    if not agnosticv_dir.exists():
        return {"error": "AgnosticV repo not found"}
    from constraints.agnosticv_loader import load_all_constraints
    return load_all_constraints(agnosticv_dir)
