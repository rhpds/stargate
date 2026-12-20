"""Database repository — CRUD operations for StarGate persistence."""

import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from db.lab_identity import lab_code_filter
from db.models import (
    AuditLog,
    EvaluationRecord,
    EvidenceRecord,
    InvestigationRecord,
    LabPlacement,
    LabRemediationConfig,
    RemediationRecord,
    ResolutionRecord,
    RunRecord,
    StageRecord,
)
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

logger = logging.getLogger(__name__)


# --- Runs ---

def create_run(db: Session, run: Run) -> Run:
    record = RunRecord(
        run_id=run.run_id,
        demo_id=run.demo_id,
        namespace=run.namespace,
        requested_by=run.requested_by,
        status=run.status.value,
        rubric_version=run.rubric_version,
        git_sha=run.git_sha,
        started_at=run.started_at,
        completed_at=run.completed_at,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return run


def get_run(db: Session, run_id: str) -> Optional[Run]:
    record = db.query(RunRecord).filter(RunRecord.run_id == run_id).first()
    if not record:
        return None
    return Run(
        run_id=record.run_id,
        demo_id=record.demo_id,
        namespace=record.namespace,
        requested_by=record.requested_by,
        status=RunStatus(record.status),
        rubric_version=record.rubric_version,
        git_sha=record.git_sha,
        started_at=record.started_at,
        completed_at=record.completed_at,
    )


def list_runs(db: Session, limit: int = 100, offset: int = 0) -> List[Run]:
    records = db.query(RunRecord).order_by(RunRecord.id.desc()).offset(offset).limit(limit).all()
    return [
        Run(
            run_id=r.run_id,
            demo_id=r.demo_id,
            namespace=r.namespace,
            requested_by=r.requested_by,
            status=RunStatus(r.status),
            rubric_version=r.rubric_version,
            git_sha=r.git_sha,
            started_at=r.started_at,
            completed_at=r.completed_at,
        )
        for r in records
    ]


def update_run_status(
    db: Session,
    run_id: str,
    status: RunStatus,
    completed_at: Optional[datetime] = None,
) -> None:
    record = db.query(RunRecord).filter(RunRecord.run_id == run_id).first()
    if record:
        record.status = status.value
        if completed_at:
            record.completed_at = completed_at
        if status == RunStatus.RUNNING and not record.started_at:
            record.started_at = datetime.now(timezone.utc)
        db.commit()


# --- Stages ---

def create_stage(db: Session, stage: Stage) -> Stage:
    record = StageRecord(
        run_id=stage.run_id,
        stage_id=stage.stage_id,
        status=stage.status.value,
        started_at=stage.started_at,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return stage


def get_stage(db: Session, run_id: str, stage_id: str) -> Optional[Stage]:
    record = (
        db.query(StageRecord)
        .filter(StageRecord.run_id == run_id, StageRecord.stage_id == stage_id)
        .first()
    )
    if not record:
        return None
    result = None
    if record.result_outcome:
        result = StageResult(
            outcome=StageOutcome(record.result_outcome),
            failure_class=record.result_failure_class,
            message=record.result_message,
        )
    return Stage(
        run_id=record.run_id,
        stage_id=record.stage_id,
        status=StageStatus(record.status),
        started_at=record.started_at,
        completed_at=record.completed_at,
        duration_seconds=record.duration_seconds,
        result=result,
    )


def list_stages(db: Session, run_id: str) -> List[Stage]:
    records = db.query(StageRecord).filter(StageRecord.run_id == run_id).order_by(StageRecord.id).all()
    stages = []
    for r in records:
        result = None
        if r.result_outcome:
            result = StageResult(
                outcome=StageOutcome(r.result_outcome),
                failure_class=r.result_failure_class,
                message=r.result_message,
            )
        stages.append(Stage(
            run_id=r.run_id,
            stage_id=r.stage_id,
            status=StageStatus(r.status),
            started_at=r.started_at,
            completed_at=r.completed_at,
            duration_seconds=r.duration_seconds,
            result=result,
        ))
    return stages


def update_stage(
    db: Session,
    run_id: str,
    stage_id: str,
    status: Optional[StageStatus] = None,
    result: Optional[StageResult] = None,
    completed_at: Optional[datetime] = None,
    duration_seconds: Optional[float] = None,
) -> Optional[Stage]:
    record = (
        db.query(StageRecord)
        .filter(StageRecord.run_id == run_id, StageRecord.stage_id == stage_id)
        .first()
    )
    if not record:
        return None
    if status:
        record.status = status.value
    if result:
        record.result_outcome = result.outcome.value
        record.result_failure_class = result.failure_class
        record.result_message = result.message
    if completed_at:
        record.completed_at = completed_at
    if duration_seconds is not None:
        record.duration_seconds = duration_seconds
    db.commit()
    return get_stage(db, run_id, stage_id)


# --- Evidence ---

def _evidence_record(evidence: Evidence) -> EvidenceRecord:
    """Build the ORM row for a domain ``Evidence``.

    Shared by the single and batched inserts so the two paths cannot drift.
    """
    resource_dict = None
    if evidence.resource:
        resource_dict = evidence.resource.dict() if hasattr(evidence.resource, 'dict') else evidence.resource.model_dump()
    return EvidenceRecord(
        evidence_id=evidence.evidence_id,
        run_id=evidence.run_id,
        stage_id=evidence.stage_id,
        type=evidence.type,
        source=evidence.source,
        resource=resource_dict,
        observed=evidence.observed,
        result=evidence.result.value if hasattr(evidence.result, 'value') else evidence.result,
        timestamp=evidence.timestamp,
        raw_ref=evidence.raw_ref,
    )


def create_evidence(db: Session, evidence: Evidence) -> Evidence:
    record = _evidence_record(evidence)
    db.add(record)
    db.commit()
    db.refresh(record)
    return evidence


def create_evidence_batch(db: Session, items: List[Evidence]) -> List[str]:
    """Insert many evidence rows in one transaction.

    Returns the evidence ids in input order. One commit per stage instead of
    one per row is the whole point: the rows and the rubric are unchanged, only
    the number of round trips and commits drops. The caller owns run/stage
    validation and the duplicate-id fallback.
    """
    records = [_evidence_record(evidence) for evidence in items]
    db.add_all(records)
    db.commit()
    return [record.evidence_id for record in records]


def list_evidence_for_stage(db: Session, run_id: str, stage_id: str) -> List[Evidence]:
    records = (
        db.query(EvidenceRecord)
        .filter(EvidenceRecord.run_id == run_id, EvidenceRecord.stage_id == stage_id)
        .order_by(EvidenceRecord.id)
        .all()
    )
    return [
        Evidence(
            evidence_id=r.evidence_id,
            run_id=r.run_id,
            stage_id=r.stage_id,
            type=r.type,
            source=r.source,
            resource=EvidenceResource(**r.resource) if r.resource else None,
            observed=r.observed,
            result=StageOutcome(r.result),
            timestamp=r.timestamp,
            raw_ref=r.raw_ref,
        )
        for r in records
    ]


# --- Evaluations ---

def create_evaluation(
    db: Session,
    run_id: str,
    stage_id: str,
    outcome: str,
    failure_class: Optional[str],
    message: Optional[str],
    criteria_results: Optional[list],
    lab_code: Optional[str] = None,
    cluster_name: Optional[str] = None,
    sub_class: Optional[str] = None,
    lifecycle_state: Optional[str] = None,
) -> EvaluationRecord:
    record = EvaluationRecord(
        run_id=run_id,
        stage_id=stage_id,
        outcome=outcome,
        failure_class=failure_class,
        sub_class=sub_class,
        lifecycle_state=lifecycle_state,
        message=message,
        criteria_results=criteria_results,
        evaluated_at=datetime.now(timezone.utc),
        lab_code=lab_code,
        cluster_name=cluster_name,
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    if outcome == "pass" and lab_code and failure_class:
        _check_for_resolution(db, record)

    return record


def _check_for_resolution(db: Session, passing_eval: EvaluationRecord) -> None:
    """If the previous evaluation for this lab+failure_class was a fail,
    record a resolution with cause attribution."""
    import logging
    log = logging.getLogger("stargate.resolution")

    prev = (
        db.query(EvaluationRecord)
        .filter(
            EvaluationRecord.lab_code == passing_eval.lab_code,
            EvaluationRecord.failure_class == passing_eval.failure_class,
            EvaluationRecord.id < passing_eval.id,
        )
        .order_by(EvaluationRecord.id.desc())
        .first()
    )
    if not prev or prev.outcome != "fail":
        return

    try:
        resolution = record_resolution(
            db=db,
            lab_code=passing_eval.lab_code,
            cluster=passing_eval.cluster_name or "",
            failure_class=passing_eval.failure_class,
            failing_eval_id=prev.id,
            resolved_eval_id=passing_eval.id,
            detected_at=prev.evaluated_at,
            resolved_at=passing_eval.evaluated_at,
        )
        log.info(
            "Resolution recorded: %s/%s fail→pass (eval %d→%d)",
            passing_eval.lab_code, passing_eval.failure_class,
            prev.id, passing_eval.id,
        )
        if resolution:
            _link_recent_investigation(db, passing_eval, resolution, log)
    except Exception:
        log.exception("Failed to record resolution for %s", passing_eval.lab_code)


def _link_recent_investigation(db, passing_eval, resolution, log):
    """Link a completed investigation to its resolution for ground truth."""
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        inv = (
            db.query(InvestigationRecord)
            .filter(
                InvestigationRecord.lab_code == passing_eval.lab_code,
                InvestigationRecord.failure_class == passing_eval.failure_class,
                InvestigationRecord.status == "complete",
                InvestigationRecord.completed_at >= cutoff,
                InvestigationRecord.resolved_by_id.is_(None),
            )
            .order_by(InvestigationRecord.completed_at.desc())
            .first()
        )
        if inv:
            inv.resolved_by_id = resolution.id
            db.commit()
            log.info("Linked investigation %s to resolution %d", inv.job_id, resolution.id)
    except Exception:
        log.debug("No investigation to link for %s/%s", passing_eval.lab_code, passing_eval.failure_class)


def list_evaluations(
    db: Session,
    lab_code: Optional[str] = None,
    stage_id: Optional[str] = None,
    cluster_name: Optional[str] = None,
    limit: int = 50,
) -> List[EvaluationRecord]:
    query = db.query(EvaluationRecord)
    if lab_code:
        query = query.filter(EvaluationRecord.lab_code == lab_code)
    if stage_id:
        query = query.filter(EvaluationRecord.stage_id == stage_id)
    if cluster_name:
        query = query.filter(EvaluationRecord.cluster_name == cluster_name)
    return query.order_by(EvaluationRecord.id.desc()).limit(limit).all()


# --- Bundle queries ---

def get_evaluation_history(
    db: Session,
    lab_code: str,
    stage_id: Optional[str] = None,
    cluster_name: Optional[str] = None,
    limit: int = 20,
    lab_codes: Optional[List[str]] = None,
) -> List[dict]:
    """Get historical evaluations for a lab, optionally filtered by stage and cluster.

    ``lab_codes`` queries several identities at once — the same workload is
    recorded under different names by different collectors (Babylon slug, AAP
    job title, per-instance subject name), and one page has to show them all.

    Newest-first ids come from the covering index and only those rows are
    hydrated (see ``_newest_evaluation_ids``): a workload whose evaluations are
    old must not make the planner walk the primary-key index backward.
    """
    ids = _newest_evaluation_ids(
        db, limit=limit, lab_code=lab_code, lab_codes=lab_codes,
        stage_id=stage_id, cluster_name=cluster_name,
    )
    if not ids:
        return []
    by_id = {
        r.id: r
        for r in db.query(EvaluationRecord).filter(EvaluationRecord.id.in_(ids)).all()
    }
    records = [by_id[i] for i in ids if i in by_id]
    return [
        {
            "run_id": r.run_id,
            "stage_id": r.stage_id,
            "outcome": r.outcome,
            "failure_class": r.failure_class,
            "message": r.message,
            "evaluated_at": r.evaluated_at.isoformat() if r.evaluated_at else None,
            "cluster_name": r.cluster_name,
        }
        for r in records
    ]


def _identity_list(
    lab_code: Optional[str], lab_codes: Optional[List[str]]
) -> List[str]:
    """The identities to query for one workload, de-duplicated.

    The detail page resolves a slug to every name its evaluations are stored
    under (see ``_evaluation_lab_codes``) and passes that list as ``lab_codes``.
    The helper issues one query per entry, so a repeated entry is a wasted
    round trip, and in the count paths it would double-count.
    """
    identities = [code for code in (lab_codes or []) if code]
    if not identities and lab_code:
        identities = [lab_code]
    return list(dict.fromkeys(identities))


def _newest_evaluation_ids(
    db: Session,
    *,
    limit: int,
    lab_code: Optional[str] = None,
    lab_codes: Optional[List[str]] = None,
    stage_id: Optional[str] = None,
    cluster_name: Optional[str] = None,
    outcome: Optional[str] = None,
) -> List[int]:
    """Ids of the newest evaluations matching the filters, newest first.

    Two things keep this bounded on a 9.4M-row ``evaluations`` table, and both
    are load-bearing:

    It projects only ``id``. ``(lab_code, outcome, id)`` covers that, so the
    planner sorts a few hundred index tuples instead of reading heap rows that
    carry a full ``message`` and ``criteria_results``.

    And it asks for one identity at a time rather than putting all of them in
    one ``IN`` list. With an ``IN`` list the plan degrades to a backward
    primary-key scan with the identity list as a filter: Postgres walks ids
    descending, testing each row, and stops only once it has found ``limit``
    matches. How far back that is depends entirely on how recently the workload
    was evaluated — for a dormant workload it walks millions of rows.

    Measured 2026-12-14 on the Lab Detail page for ``ocp-virt-roadshow-2026``
    (74 identities, 1,652 evaluations, 9.4M rows): the whole-row ``IN`` query
    cancelled at the 30 s statement timeout, and because that killed the
    transaction every later query in the request failed too, so the page 500'd.
    The id-only ``IN`` query still took 1.0-9.8 s (backward pkey scan, warm and
    cold cache), whereas the same 74 identities asked one at a time cost 1.1 s
    total and every plan was an index range scan on ``lab_code``.
    """
    if limit <= 0:
        return []

    identities = _identity_list(lab_code, lab_codes)

    def _with_filters(query):
        if stage_id:
            query = query.filter(EvaluationRecord.stage_id == stage_id)
        if cluster_name:
            query = query.filter(EvaluationRecord.cluster_name == cluster_name)
        if outcome:
            query = query.filter(EvaluationRecord.outcome == outcome)
        return query

    # No lab filter at all (cluster-wide or global queries) — one bounded query
    # is the same shape as any single identity.
    if not identities:
        query = _with_filters(db.query(EvaluationRecord.id))
        return [
            row[0]
            for row in query.order_by(EvaluationRecord.id.desc()).limit(limit).all()
        ]

    ids: List[int] = []
    for identity in identities:
        query = _with_filters(
            db.query(EvaluationRecord.id).filter(
                EvaluationRecord.lab_code == identity
            )
        )
        ids.extend(
            row[0]
            for row in query.order_by(EvaluationRecord.id.desc()).limit(limit).all()
        )
    ids.sort(reverse=True)
    return ids[:limit]


def count_evaluations(
    db: Session,
    lab_code: Optional[str] = None,
    cluster_name: Optional[str] = None,
    lab_codes: Optional[List[str]] = None,
    since: Optional[datetime] = None,
) -> int:
    """Count evaluations for a lab (all identities when ``lab_codes`` given).

    The detail header shows this beside a pass rate and a last-evaluated time; it
    must not be the length of a capped history list (that reported 50 for a
    workload with 250).

    ``since`` bounds the count to a trailing window, and the detail page passes
    one. An all-time count is exact but unbounded: every row the workload ever
    wrote is a row Postgres has to visit, so its cost grows with the ledger, not
    with the question. Measured 2026-12-14 on the ledger (9.4M rows, statement
    timeout 30 s) with the 471 identities the page resolves for ``agd-v2``:
    15.8 s all-time against 10 ms for the trailing 24 h, 2.3 s of it cold — the
    window is answered from ``(lab_code, evaluated_at)``. ``zt-rhel`` (272
    identities) was 2.56 s against 8 ms.

    Counted with one ``IN`` list, unlike the newest-N queries: there is no
    ``ORDER BY id`` here for the planner to satisfy by walking the primary key,
    so it answers from the ``lab_code`` index entry and the cost is the number
    of matching rows. Measured 2026-12-14: 1.3 s in one ``IN`` list, versus
    4.2 s as separate per-identity counts. Callers that genuinely need the
    all-time number pass no ``since`` and accept the seconds.
    """
    query = db.query(EvaluationRecord)
    if lab_codes:
        query = query.filter(EvaluationRecord.lab_code.in_(lab_codes))
    elif lab_code:
        query = query.filter(EvaluationRecord.lab_code == lab_code)
    if cluster_name:
        query = query.filter(EvaluationRecord.cluster_name == cluster_name)
    if since is not None:
        query = query.filter(EvaluationRecord.evaluated_at >= since)
    return query.count()


def get_failure_class_frequency(
    db: Session,
    lab_code: Optional[str] = None,
    cluster_name: Optional[str] = None,
    limit: int = 100,
    lab_codes: Optional[List[str]] = None,
) -> dict:
    """Count failure class occurrences, optionally scoped to lab or cluster.

    Reads the newest ``limit`` failures — the ids come from the covering index
    (see ``_newest_evaluation_ids``) and only ``failure_class`` is hydrated, so
    the page's failure distribution cannot drag a whole-row scan through the
    primary-key index.
    """
    ids = _newest_evaluation_ids(
        db, limit=limit, lab_code=lab_code, lab_codes=lab_codes,
        cluster_name=cluster_name, outcome="fail",
    )
    if not ids:
        return {}
    rows = (
        db.query(EvaluationRecord.failure_class)
        .filter(EvaluationRecord.id.in_(ids))
        .all()
    )
    counts: dict = {}
    for (failure_class,) in rows:
        fc = failure_class or "unclassified"
        counts[fc] = counts.get(fc, 0) + 1
    return counts


def get_last_passing_run(
    db: Session,
    lab_code: str,
    stage_id: Optional[str] = None,
    lab_codes: Optional[List[str]] = None,
) -> Optional[dict]:
    """Find the most recent passing evaluation for a lab."""
    ids = _newest_evaluation_ids(
        db, limit=1, lab_code=lab_code, lab_codes=lab_codes,
        stage_id=stage_id, outcome="pass",
    )
    if not ids:
        return None
    record = (
        db.query(EvaluationRecord)
        .filter(EvaluationRecord.id == ids[0])
        .first()
    )
    if not record:
        return None
    return {
        "run_id": record.run_id,
        "stage_id": record.stage_id,
        "evaluated_at": record.evaluated_at.isoformat() if record.evaluated_at else None,
        "cluster_name": record.cluster_name,
    }


def get_cluster_failure_summary(
    db: Session,
    cluster_name: str,
    limit: int = 200,
) -> dict:
    """Aggregate failure data for a cluster.

    The window is the newest ``limit`` evaluations for the cluster with **no
    time bound**, which is what the board wants while a cluster is being
    scanned. It is also why every response carries its own age: a cluster that
    stops reporting keeps its last window indefinitely, and a 0% health rate
    from three weeks ago looks exactly like a 0% health rate from a minute ago.
    Callers that render a card must show ``freshness`` beside the numbers.

    ``freshness`` uses the same vocabulary as ``api.contracts.get_freshness``:
    ``fresh`` under 5 minutes, ``aging`` up to 15, ``stale`` beyond that, and
    ``unknown`` when the window is empty.
    """
    records = (
        db.query(EvaluationRecord)
        .filter(EvaluationRecord.cluster_name == cluster_name)
        .order_by(EvaluationRecord.id.desc())
        .limit(limit)
        .all()
    )

    from api.constants import WARNING_CLASSES as warning_classes

    passed = 0
    real_failed = 0
    warned = 0
    failure_classes: dict = {}
    labs_seen = set()
    labs_failing = set()

    for r in records:
        if r.lab_code:
            labs_seen.add(r.lab_code)
        if r.outcome == "pass":
            passed += 1
        elif r.outcome == "fail":
            fc = r.failure_class or "unclassified"
            if fc in warning_classes:
                warned += 1
            else:
                real_failed += 1
                failure_classes[fc] = failure_classes.get(fc, 0) + 1
                if r.lab_code:
                    labs_failing.add(r.lab_code)
        elif r.outcome == "warn":
            warned += 1

    total = len(records)
    healthy = passed + warned

    evaluated = [r.evaluated_at for r in records if r.evaluated_at is not None]
    latest = max(evaluated) if evaluated else None
    earliest = min(evaluated) if evaluated else None
    # SQLite drops tzinfo on the way out; the column is UTC everywhere else.
    if latest is not None and latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    if earliest is not None and earliest.tzinfo is None:
        earliest = earliest.replace(tzinfo=timezone.utc)
    age_seconds = (
        max(int((datetime.now(timezone.utc) - latest).total_seconds()), 0)
        if latest is not None
        else None
    )
    if age_seconds is None:
        freshness = "unknown"
    elif age_seconds < 300:
        freshness = "fresh"
    elif age_seconds <= 900:
        freshness = "aging"
    else:
        freshness = "stale"

    return {
        "cluster": cluster_name,
        "total_evaluations": total,
        "passed": passed,
        "failed": real_failed,
        "warned": warned,
        "health_rate": round(healthy / total * 100, 1) if total > 0 else 0,
        "failure_classes": failure_classes,
        "labs_seen": len(labs_seen),
        "labs_failing": len(labs_failing),
        "window_started_at": earliest,
        "last_evaluated_at": latest,
        "age_seconds": age_seconds,
        "freshness": freshness,
    }


def get_namespaces_for_cluster(db: Session, cluster_name: str, limit: int = 200) -> List[dict]:
    """Aggregate per-namespace stats for a cluster."""
    from sqlalchemy import func, case

    rows = (
        db.query(
            EvaluationRecord.lab_code,
            func.count(EvaluationRecord.id).label("total"),
            func.sum(case((EvaluationRecord.outcome == "pass", 1), else_=0)).label("passed"),
            func.sum(case((EvaluationRecord.outcome == "fail", 1), else_=0)).label("failed"),
            func.max(EvaluationRecord.evaluated_at).label("last_evaluated"),
        )
        .filter(
            EvaluationRecord.cluster_name == cluster_name,
            EvaluationRecord.lab_code.isnot(None),
        )
        .group_by(EvaluationRecord.lab_code)
        .order_by(func.sum(case((EvaluationRecord.outcome == "fail", 1), else_=0)).desc())
        .limit(limit)
        .all()
    )

    results = []
    for lab_code, total, passed, failed, last_evaluated in rows:
        health = round((total - failed) / total * 100, 1) if total > 0 else 0
        fc_rows = (
            db.query(EvaluationRecord.failure_class, func.count(EvaluationRecord.id))
            .filter(
                EvaluationRecord.cluster_name == cluster_name,
                EvaluationRecord.lab_code == lab_code,
                EvaluationRecord.outcome == "fail",
                EvaluationRecord.failure_class.isnot(None),
            )
            .group_by(EvaluationRecord.failure_class)
            .all()
        )
        failure_classes = {fc: ct for fc, ct in fc_rows}
        top_failure = max(failure_classes, key=failure_classes.get) if failure_classes else None
        results.append({
            "namespace": lab_code,
            "total": total,
            "passed": passed,
            "failed": failed,
            "health_rate": health,
            "failure_classes": failure_classes,
            "top_failure": top_failure,
            "last_evaluated": last_evaluated.isoformat() if last_evaluated else None,
        })

    return results


# --- Materialized view refresh functions ---

def refresh_cluster_summary(db: Session) -> None:
    from db.summary_refresh import refresh_clusters
    refresh_clusters(db, datetime.now(timezone.utc))


def refresh_pipeline_stages(db: Session) -> None:
    from db.summary_refresh import refresh_stages
    refresh_stages(db, datetime.now(timezone.utc))


def refresh_lab_eval_summary(db: Session) -> None:
    from db.summary_refresh import refresh_labs
    refresh_labs(db, datetime.now(timezone.utc))


def refresh_lab_identity_index(db: Session) -> None:
    from db.summary_refresh import refresh_lab_identities
    refresh_lab_identities(db, datetime.now(timezone.utc))


def get_all_cluster_summaries(db: Session) -> dict:
    from db.models import MVClusterSummary
    results = db.query(MVClusterSummary).all()
    return {
        r.cluster_name: {
            "total_evaluations": r.total_evaluations,
            "passed": r.passed,
            "failed": r.failed,
            "warned": r.warned,
            "health_rate": r.health_rate,
            "failure_classes": r.failure_classes or {},
            "labs_seen": r.labs_seen,
            "labs_failing": r.labs_failing,
        }
        for r in results
    }


def save_scan_snapshot(db: Session, scan_type: str, data: dict) -> None:
    """Persist a scan snapshot to the database."""
    from db.models import ScanSnapshot
    from datetime import datetime, timezone
    snapshot = ScanSnapshot(
        scan_type=scan_type,
        data=data,
        scanned_at=datetime.now(timezone.utc),
    )
    db.add(snapshot)
    db.commit()


def cleanup_old_scan_snapshots(db: Session, days: int = 7, batch_size: int = 1000) -> int:
    """Delete one bounded batch of expired scan snapshots.

    Callers should repeat until this returns zero. Batching keeps transactions and
    WAL growth controlled when a deployment has accumulated a large backlog.
    """
    from db.models import ScanSnapshot
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    expired_ids = [
        row[0]
        for row in (
            db.query(ScanSnapshot.id)
            .filter(ScanSnapshot.scanned_at < cutoff)
            .order_by(ScanSnapshot.id)
            .limit(max(1, batch_size))
            .all()
        )
    ]
    if not expired_ids:
        return 0
    deleted = (
        db.query(ScanSnapshot)
        .filter(ScanSnapshot.id.in_(expired_ids))
        .delete(synchronize_session=False)
    )
    db.commit()
    return deleted


def cleanup_old_runs(db: Session, days: int = 90, batch_size: int = 200) -> int:
    """Delete one bounded batch of expired runs and their detail rows.

    Cascade per run: evidence -> evaluations -> stages -> runs, selected by
    runs.started_at older than the cutoff. Runs with NULL started_at are
    left alone (incomplete runs; deleting blind is worse than keeping).
    Evaluations are safe to cascade: every MV refresh window is 24h
    (summary_refresh._window), so nothing recomputes from 90-day-old rows.
    Investigations, source_events, known_issues and audit trails are
    deliberately NOT touched — they are the durable record, not run detail.

    Callers should repeat until this returns zero. Batching keeps
    transactions and WAL growth controlled; the Nov 2026 evidence table
    (70.5M rows / 27GB) is the cautionary tale.
    """
    from db.models import RunRecord, StageRecord, EvidenceRecord, EvaluationRecord

    if days <= 0 or batch_size <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    run_ids = [
        row[0]
        for row in (
            db.query(RunRecord.run_id)
            .filter(RunRecord.started_at.isnot(None), RunRecord.started_at < cutoff)
            .order_by(RunRecord.id)
            .limit(batch_size)
            .all()
        )
    ]
    if not run_ids:
        return 0
    deleted = (
        db.query(EvidenceRecord)
        .filter(EvidenceRecord.run_id.in_(run_ids))
        .delete(synchronize_session=False)
    )
    deleted += (
        db.query(EvaluationRecord)
        .filter(EvaluationRecord.run_id.in_(run_ids))
        .delete(synchronize_session=False)
    )
    deleted += (
        db.query(StageRecord)
        .filter(StageRecord.run_id.in_(run_ids))
        .delete(synchronize_session=False)
    )
    deleted += (
        db.query(RunRecord)
        .filter(RunRecord.run_id.in_(run_ids))
        .delete(synchronize_session=False)
    )
    db.commit()
    return deleted


# The glx_* tables are written by the GeoLux pipeline sharing this database
# (owned by the stargate role; no stargate code references them). Only the
# high-volume event streams are retained-away; glx_constraint_definitions
# and glx_learned_patterns are long-lived config/learning, not exhaust.
GLX_RETENTION_TABLES = (
    "glx_audit_events",
    "glx_routing_decisions",
    "glx_classifications",
    "glx_llm_stability_records",
    "glx_hypotheses",
)


def cleanup_old_glx(db: Session, days: int = 60, batch_size: int = 20000) -> int:
    """Delete one bounded batch of expired GeoLux pipeline rows.

    Raw SQL because these tables have no ORM models in this codebase.
    Table names come from the hardcoded GLX_RETENTION_TABLES tuple —
    never from user input. Callers should repeat until zero.
    """
    from sqlalchemy import text

    if days <= 0 or batch_size <= 0:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    total = 0
    for table in GLX_RETENTION_TABLES:
        result = db.execute(
            text(
                f"DELETE FROM {table} WHERE id IN "
                f"(SELECT id FROM {table} WHERE created_at < :cutoff LIMIT :lim)"
            ),
            {"cutoff": cutoff, "lim": batch_size},
        )
        total += result.rowcount or 0
    db.commit()
    return total


def check_db_size_budget(size_bytes: int, budget_gb: int):
    """Classify database size against the deployment's size budget.

    Pure function (no live postgres needed) so threshold logic is
    unit-testable. pg_database_size is postgres-only; the caller supplies
    the measurement. warn at 70% of budget, critical at 85%.
    """
    if budget_gb <= 0 or size_bytes <= 0:
        return "disabled", 0.0
    budget_bytes = budget_gb * 1024 ** 3
    pct = 100.0 * size_bytes / budget_bytes
    if pct >= 85.0:
        return "critical", pct
    if pct >= 70.0:
        return "warn", pct
    return "ok", pct


def _select_latest_scan_record(db: Session, scan_type: str, require_complete: bool = False):
    """The newest ScanSnapshot row for a type — the one selection rule, in one place.

    require_complete: skip mid-cycle snapshots (data["_cycle_complete"] is False —
    the worker saves core data before the slower collectors finish). Walks back up
    to 5 snapshots to find a complete one; falls back to the newest available if
    none are marked.

    Split out from the getters because two callers want different halves of the same
    row: the data, and the `scanned_at` that says how old it is. Duplicating the
    query for the second one is how the two would drift.
    """
    from db.models import ScanSnapshot
    query = (
        db.query(ScanSnapshot)
        .filter(ScanSnapshot.scan_type == scan_type)
        .order_by(ScanSnapshot.scanned_at.desc())
    )
    if not require_complete:
        return query.first()
    for record in query.limit(5).all():
        if (record.data or {}).get("_cycle_complete") is not False:
            return record
    return query.first()


def get_latest_scan_snapshot(db: Session, scan_type: str, require_complete: bool = False) -> Optional[dict]:
    """Get the most recent scan snapshot of a given type (data only)."""
    record = _select_latest_scan_record(db, scan_type, require_complete)
    return record.data if record else None


def get_latest_scan_snapshot_with_timestamp(
    db: Session, scan_type: str, require_complete: bool = False
) -> Tuple[Optional[dict], Optional[datetime]]:
    """Same snapshot as get_latest_scan_snapshot, plus when it was collected.

    `scanned_at` was always on the row and every caller threw it away, so a consumer
    reading a six-week-old scan had nothing with which to say so. Returns
    (None, None) when the table is empty.
    """
    record = _select_latest_scan_record(db, scan_type, require_complete)
    if record is None:
        return None, None
    return record.data, record.scanned_at


def get_scan_timeline(db: Session, scan_type: str, limit: int = 50) -> list:
    """Get recent scan snapshots for timeline display."""
    from db.models import ScanSnapshot
    records = (
        db.query(ScanSnapshot)
        .filter(ScanSnapshot.scan_type == scan_type)
        .order_by(ScanSnapshot.scanned_at.desc())
        .limit(limit)
        .all()
    )
    return [{"data": r.data, "scanned_at": r.scanned_at.isoformat()} for r in reversed(records)]


def save_receipt(db: Session, receipt_type: str, phase: str, data: dict, passed: bool) -> None:
    from db.models import Receipt
    from datetime import datetime, timezone
    receipt = Receipt(
        receipt_type=receipt_type,
        phase=phase,
        data=data,
        passed=passed,
        generated_at=datetime.now(timezone.utc),
    )
    db.add(receipt)
    db.commit()


def get_receipts(db: Session, receipt_type: str = None, phase: str = None, limit: int = 50) -> list:
    from db.models import Receipt
    query = db.query(Receipt)
    if receipt_type:
        query = query.filter(Receipt.receipt_type == receipt_type)
    if phase:
        query = query.filter(Receipt.phase == phase)
    records = query.order_by(Receipt.id.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "receipt_type": r.receipt_type,
            "phase": r.phase,
            "data": r.data,
            "passed": r.passed,
            "generated_at": r.generated_at.isoformat() if r.generated_at else None,
        }
        for r in records
    ]


def get_latest_receipt(db: Session, receipt_type: str) -> dict:
    from db.models import Receipt
    record = db.query(Receipt).filter(Receipt.receipt_type == receipt_type).order_by(Receipt.id.desc()).first()
    if not record:
        return None
    return {
        "id": record.id,
        "receipt_type": record.receipt_type,
        "phase": record.phase,
        "data": record.data,
        "passed": record.passed,
        "generated_at": record.generated_at.isoformat() if record.generated_at else None,
    }


def get_recent_remediations(
    db: Session,
    lab_code: Optional[str] = None,
    cluster_name: Optional[str] = None,
    failure_class: Optional[str] = None,
    limit: int = 10,
) -> List[dict]:
    """Get recent remediation attempts and their outcomes."""
    from db.models import RemediationRecord
    query = db.query(RemediationRecord)
    if lab_code:
        query = query.filter(RemediationRecord.run_id.like(f"%{lab_code}%"))
    if failure_class:
        query = query.filter(RemediationRecord.failure_class == failure_class)
    records = query.order_by(RemediationRecord.id.desc()).limit(limit).all()
    return [
        {
            "remediation_id": r.remediation_id,
            "failure_class": r.failure_class,
            "action_taken": r.action_taken,
            "resolved": r.resolved,
            "applied_at": r.applied_at.isoformat() if r.applied_at else None,
            "notes": r.notes,
        }
        for r in records
    ]


def get_blast_radius(
    db: Session,
    lab_code: Optional[str] = None,
    cluster_name: Optional[str] = None,
    failure_class: Optional[str] = None,
    limit: int = 20,
) -> dict:
    """Get blast radius from event log — how widespread is a failure?"""
    from db.models import EventLog
    query = db.query(EventLog).filter(EventLog.filtered == False)
    if lab_code:
        query = query.filter(EventLog.lab_code == lab_code)
    if cluster_name:
        query = query.filter(EventLog.cluster_name == cluster_name)
    if failure_class:
        query = query.filter(EventLog.failure_class == failure_class)
    events = query.order_by(EventLog.id.desc()).limit(limit).all()

    if not events:
        return {"total_events": 0, "labs_affected": [], "clusters_affected": [], "systemic": False, "escalated": 0}

    labs = set()
    clusters = set()
    systemic = False
    escalated = 0
    for e in events:
        if e.lab_code:
            labs.add(e.lab_code)
        if e.cluster_name:
            clusters.add(e.cluster_name)
        if e.systemic:
            systemic = True
        if e.priority and e.priority >= 4.0:
            escalated += 1

    return {
        "total_events": len(events),
        "labs_affected": sorted(labs),
        "clusters_affected": sorted(clusters),
        "systemic": systemic,
        "escalated": escalated,
    }


def get_similar_classifications(
    db: Session,
    message: str,
    limit: int = 5,
) -> List[dict]:
    """Find similar past classifications by matching keywords in the original message."""
    from db.models import ProposedClassification
    keywords = [w.lower() for w in message.split() if len(w) > 4][:5]
    if not keywords:
        return []

    results = []
    proposals = db.query(ProposedClassification).filter(
        ProposedClassification.reviewed == True
    ).order_by(ProposedClassification.id.desc()).limit(200).all()

    for p in proposals:
        if not p.original_message:
            continue
        msg_lower = p.original_message.lower()
        matches = sum(1 for kw in keywords if kw in msg_lower)
        if matches >= 2:
            results.append({
                "proposed_class": p.proposed_class,
                "confidence": p.confidence,
                "approved": p.approved,
                "original_message": p.original_message[:100],
                "match_score": matches / len(keywords),
            })
    results.sort(key=lambda x: -x["match_score"])
    return results[:limit]


def get_proposed_classifications(
    db: Session,
    lab_code: Optional[str] = None,
    stage_id: Optional[str] = None,
    pending_only: bool = False,
    limit: int = 100,
) -> List[dict]:
    """Get proposed classifications, optionally filtered by lab/stage."""
    from db.models import ProposedClassification, EvaluationRecord

    query = db.query(ProposedClassification)
    if pending_only:
        query = query.filter(ProposedClassification.reviewed == False)
    if stage_id:
        query = query.filter(ProposedClassification.stage_id == stage_id)

    if lab_code:
        eval_run_ids = [
            r[0] for r in db.query(EvaluationRecord.run_id)
            .filter(EvaluationRecord.lab_code == lab_code)
            .distinct().all()
        ]
        if eval_run_ids:
            query = query.filter(ProposedClassification.run_id.in_(eval_run_ids))
        else:
            return []

    proposals = query.order_by(ProposedClassification.id.desc()).limit(limit).all()
    return [
        {
            "id": p.id,
            "run_id": p.run_id,
            "stage_id": p.stage_id,
            "proposed_class": p.proposed_class,
            "confidence": p.confidence,
            "conditions": p.proposed_conditions,
            "original_message": p.original_message,
            "reviewed": p.reviewed,
            "approved": p.approved,
            "proposed_at": p.proposed_at.isoformat() if p.proposed_at else None,
            "reviewed_by": p.reviewed_by,
        }
        for p in proposals
    ]


# --- Pool Snapshots ---

def save_pool_snapshot(db: Session, pool_name: str, available: int, ready: int, min_required: int, total_handles: int):
    """Save a pool handle snapshot for velocity tracking."""
    from db.models import PoolSnapshot
    snap = PoolSnapshot(
        pool_name=pool_name,
        available=available,
        ready=ready,
        min_required=min_required,
        total_handles=total_handles,
        captured_at=datetime.now(timezone.utc),
    )
    db.add(snap)
    db.commit()


def get_pool_timeline(db: Session, pool_name: str, hours: int = 6) -> list:
    """Get pool snapshots for the last N hours."""
    from db.models import PoolSnapshot
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    snaps = (
        db.query(PoolSnapshot)
        .filter(PoolSnapshot.pool_name == pool_name, PoolSnapshot.captured_at >= cutoff)
        .order_by(PoolSnapshot.captured_at)
        .all()
    )
    return [
        {"available": s.available, "ready": s.ready, "min_required": s.min_required,
         "total_handles": s.total_handles, "captured_at": s.captured_at.isoformat()}
        for s in snaps
    ]


def cleanup_old_pool_snapshots(db: Session, days: int = 7):
    """Remove pool snapshots older than N days."""
    from db.models import PoolSnapshot
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    db.query(PoolSnapshot).filter(PoolSnapshot.captured_at < cutoff).delete()
    db.commit()


# --- Lab Remediation Config ---

def get_lab_remediation_config(db: Session, lab_code: str) -> Optional[LabRemediationConfig]:
    return db.query(LabRemediationConfig).filter(LabRemediationConfig.lab_code == lab_code).first()


def get_all_lab_remediation_configs(db: Session) -> List[LabRemediationConfig]:
    return db.query(LabRemediationConfig).order_by(LabRemediationConfig.lab_code).all()


def upsert_lab_remediation_config(
    db: Session,
    lab_code: str,
    execution_mode: str,
    max_actions_per_hour: int = 5,
    enabled_by: Optional[str] = None,
    notes: Optional[str] = None,
) -> LabRemediationConfig:
    record = db.query(LabRemediationConfig).filter(LabRemediationConfig.lab_code == lab_code).first()
    now = datetime.now(timezone.utc)
    if record:
        record.execution_mode = execution_mode
        record.max_actions_per_hour = max_actions_per_hour
        record.enabled_by = enabled_by
        record.enabled_at = now
        record.notes = notes
    else:
        record = LabRemediationConfig(
            lab_code=lab_code,
            execution_mode=execution_mode,
            max_actions_per_hour=max_actions_per_hour,
            enabled_by=enabled_by,
            enabled_at=now,
            notes=notes,
        )
        db.add(record)
    db.commit()
    db.refresh(record)
    return record


def delete_lab_remediation_config(db: Session, lab_code: str) -> bool:
    count = db.query(LabRemediationConfig).filter(LabRemediationConfig.lab_code == lab_code).delete()
    db.commit()
    return count > 0


def get_remediation_activity(db: Session, limit: int = 50) -> List[dict]:
    records = (
        db.query(AuditLog)
        .filter(AuditLog.action_type != "proposed")
        .order_by(AuditLog.id.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": r.id,
            "action_type": r.action_type,
            "target": r.target,
            "status": r.status,
            "proposed_by": r.proposed_by,
            "approved_by": r.approved_by,
            "executed_at": r.executed_at.isoformat() if r.executed_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "result": r.result,
        }
        for r in records
    ]


def count_recent_actions(db: Session, lab_code: str, hours: int = 1) -> int:
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    return (
        db.query(AuditLog)
        .filter(
            AuditLog.status == "executed",
            AuditLog.executed_at >= cutoff,
            AuditLog.target.contains(lab_code),
        )
        .count()
    )


# ---------------------------------------------------------------------------
# Historical Data — AAP, Provisioning, Sandbox metrics
# ---------------------------------------------------------------------------

def save_aap_metrics(db: Session, data: Dict) -> None:
    from db.models import AAPJobMetric
    summary = data.get("summary", {})
    top_errors = data.get("top_errors", [])
    # `top_error` is one 500-character column, so the role has to travel inside
    # the string. Without it the stored cause is a task sentence shared by
    # several roles: on 2026-12-15 the top error for three different labs read
    # "Stop before creating a Subscription against an unhealthy catalog" for
    # both an RBAC taint and a genuine catalog failure.
    top_error = None
    if top_errors:
        top = top_errors[0]
        role = str(top.get("role") or "").strip()
        error = str(top.get("error") or "").strip()
        top_error = (f"{role}: {error}" if role else error)[:500] or None
    metric = AAPJobMetric(
        captured_at=datetime.now(timezone.utc),
        total_jobs=summary.get("total_jobs", 0),
        successful=summary.get("successful", 0),
        failed=summary.get("failed", 0),
        running=summary.get("running", 0),
        success_rate=summary.get("success_rate"),
        provision_sli=summary.get("provision_sli"),
        sli_met=summary.get("sli_met"),
        top_error=top_error,
        by_cluster=data.get("by_cluster"),
        by_lab=data.get("by_lab"),
    )
    db.add(metric)
    db.commit()


def latest_aap_metric_age(db: Session) -> Optional[float]:
    """Seconds since the newest stored AAP metric, or ``None`` if there is none.

    ``aap_job_metrics`` is a time series whose only writer is the Babylon
    worker, so a row that stops arriving is the whole signal. The table sat
    unchanged from 2026-08-11 to 2026-12-15 — four months — because nothing
    asked how old the newest row was: the dashboard timeline just rendered an
    empty window and read as a quiet fleet. Exposing the age lets /health
    answer the question the timeline could not.
    """
    from db.models import AAPJobMetric
    from sqlalchemy import func

    captured = db.query(func.max(AAPJobMetric.captured_at)).scalar()
    if captured is None:
        return None
    if captured.tzinfo is None:
        captured = captured.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - captured).total_seconds()


def get_aap_timeline(db: Session, hours: int = 24) -> List[Dict]:
    from db.models import AAPJobMetric
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = db.query(AAPJobMetric).filter(AAPJobMetric.captured_at >= cutoff).order_by(AAPJobMetric.captured_at).all()
    return [
        {
            "captured_at": r.captured_at.isoformat(),
            "total_jobs": r.total_jobs,
            "successful": r.successful,
            "failed": r.failed,
            "success_rate": r.success_rate,
            "provision_sli": r.provision_sli,
            "sli_met": r.sli_met,
            "top_error": r.top_error,
        }
        for r in rows
    ]


def save_provisioning_snapshot(db: Session, data: Dict) -> None:
    from db.models import ProvisioningSnapshot
    summit = data.get("summit_2026", {})
    snap = ProvisioningSnapshot(
        captured_at=datetime.now(timezone.utc),
        total=data.get("total", 0),
        started=data.get("started", 0),
        failed=data.get("failed", 0),
        failure_rate=data.get("failure_rate"),
        by_state=data.get("by_state"),
        summit_total=summit.get("total"),
        summit_started=summit.get("started"),
        summit_failed=summit.get("failed"),
    )
    db.add(snap)
    db.commit()


def get_provisioning_timeline(db: Session, hours: int = 24) -> List[Dict]:
    from db.models import ProvisioningSnapshot
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = db.query(ProvisioningSnapshot).filter(ProvisioningSnapshot.captured_at >= cutoff).order_by(ProvisioningSnapshot.captured_at).all()
    return [
        {
            "captured_at": r.captured_at.isoformat(),
            "total": r.total,
            "started": r.started,
            "failed": r.failed,
            "failure_rate": r.failure_rate,
            "by_state": r.by_state,
        }
        for r in rows
    ]


def save_sandbox_metrics(db: Session, data: Dict) -> None:
    from db.models import SandboxAPIMetric
    metric = SandboxAPIMetric(
        captured_at=datetime.now(timezone.utc),
        api_healthy=data.get("api_healthy"),
        replicas_desired=data.get("replicas_desired"),
        replicas_ready=data.get("replicas_ready"),
        queue_depth=data.get("queue_depth"),
        total_sandboxes=data.get("total_sandboxes"),
        active=data.get("active"),
        failing=data.get("failing"),
        crashloop=data.get("crashloop"),
        by_cluster=data.get("by_cluster"),
    )
    db.add(metric)
    db.commit()


def get_sandbox_timeline(db: Session, hours: int = 24) -> List[Dict]:
    from db.models import SandboxAPIMetric
    from datetime import timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = db.query(SandboxAPIMetric).filter(SandboxAPIMetric.captured_at >= cutoff).order_by(SandboxAPIMetric.captured_at).all()
    return [
        {
            "captured_at": r.captured_at.isoformat(),
            "api_healthy": r.api_healthy,
            "queue_depth": r.queue_depth,
            "total_sandboxes": r.total_sandboxes,
            "active": r.active,
            "failing": r.failing,
            "crashloop": r.crashloop,
        }
        for r in rows
    ]


def compute_mttr(db: Session, hours: int = 168) -> Dict:
    """Compute mean time to recovery from evaluation pass/fail transitions."""
    from db.models import EvaluationRecord
    from datetime import timedelta
    from sqlalchemy import func

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    evals = (
        db.query(EvaluationRecord)
        .filter(EvaluationRecord.evaluated_at >= cutoff, EvaluationRecord.failure_class.isnot(None))
        .order_by(EvaluationRecord.lab_code, EvaluationRecord.failure_class, EvaluationRecord.evaluated_at)
        .all()
    )

    durations_by_class: Dict[str, List[float]] = {}
    prev: Dict[str, Any] = {}

    for ev in evals:
        key = f"{ev.lab_code}:{ev.failure_class}"
        if ev.outcome == "fail":
            if key not in prev:
                prev[key] = ev.evaluated_at
        elif ev.outcome == "pass" and key in prev:
            start = prev.pop(key)
            if ev.evaluated_at and start:
                duration = (ev.evaluated_at - start).total_seconds() / 60.0
                if duration > 0:
                    fc = ev.failure_class or "unknown"
                    durations_by_class.setdefault(fc, []).append(duration)

    all_durations = [d for ds in durations_by_class.values() for d in ds]
    overall_mttr = sum(all_durations) / len(all_durations) if all_durations else None

    by_class = []
    for fc, ds in sorted(durations_by_class.items(), key=lambda x: -len(x[1])):
        ds_sorted = sorted(ds)
        by_class.append({
            "failure_class": fc,
            "count": len(ds),
            "avg_minutes": round(sum(ds) / len(ds), 1),
            "p50": round(ds_sorted[len(ds_sorted) // 2], 1),
            "p95": round(ds_sorted[int(len(ds_sorted) * 0.95)], 1) if len(ds_sorted) > 1 else round(ds_sorted[0], 1),
        })

    return {
        "overall_mttr_minutes": round(overall_mttr, 1) if overall_mttr else None,
        "total_recoveries": len(all_durations),
        "by_class": by_class[:20],
    }


def refresh_evaluation_trends(db: Session) -> None:
    """Refresh hourly evaluation trend buckets."""
    from db.models import EvaluationRecord, MVEvaluationTrends
    from sqlalchemy import func
    from datetime import datetime, timezone, timedelta

    db.query(MVEvaluationTrends).delete()
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    now = datetime.now(timezone.utc)

    rows = (
        db.query(
            func.date_trunc('hour', EvaluationRecord.evaluated_at).label("bucket"),
            EvaluationRecord.cluster_name,
            EvaluationRecord.outcome,
            EvaluationRecord.failure_class,
            func.count().label("count"),
        )
        .filter(EvaluationRecord.evaluated_at >= cutoff)
        .group_by("bucket", EvaluationRecord.cluster_name,
                  EvaluationRecord.outcome, EvaluationRecord.failure_class)
        .all()
    )

    for row in rows:
        db.add(MVEvaluationTrends(
            bucket=row.bucket, cluster_name=row.cluster_name,
            outcome=row.outcome, failure_class=row.failure_class,
            count=row.count, updated_at=now,
        ))
    db.commit()


def refresh_mttr_by_class(db: Session) -> None:
    """Refresh MTTR stats by failure class."""
    from db.models import EvaluationRecord, MVMttrByClass
    from datetime import datetime, timezone, timedelta

    db.query(MVMttrByClass).delete()
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    now = datetime.now(timezone.utc)

    evals = (
        db.query(EvaluationRecord)
        .filter(EvaluationRecord.evaluated_at >= cutoff,
                EvaluationRecord.outcome == "fail",
                EvaluationRecord.failure_class.isnot(None))
        .order_by(EvaluationRecord.lab_code, EvaluationRecord.evaluated_at)
        .limit(10000)
        .all()
    )

    durations_by_class = {}
    prev_by_lab = {}
    for ev in evals:
        key = ev.lab_code
        if key in prev_by_lab and prev_by_lab[key].outcome == "fail":
            pass
        elif key in prev_by_lab and prev_by_lab[key].outcome == "pass":
            fc = ev.failure_class
            if fc:
                dur = (ev.evaluated_at - prev_by_lab[key].evaluated_at).total_seconds() / 60
                if 0 < dur < 1440:
                    durations_by_class.setdefault(fc, []).append(dur)
        prev_by_lab[key] = ev

    for fc, durations in durations_by_class.items():
        durations.sort()
        n = len(durations)
        db.add(MVMttrByClass(
            failure_class=fc, incident_count=n,
            avg_mttr_seconds=round(sum(durations) / n * 60, 1) if n else None,
            p50_seconds=round(durations[n // 2] * 60, 1) if n else None,
            p95_seconds=round(durations[int(n * 0.95)] * 60, 1) if n > 1 else (round(durations[0] * 60, 1) if n else None),
            updated_at=now,
        ))
    db.commit()


def refresh_overview_snapshot(db: Session) -> None:
    """Refresh overview failure summary snapshot."""
    from db.models import EvaluationRecord, MVOverviewSnapshot
    from sqlalchemy import func
    from datetime import datetime, timezone, timedelta

    db.query(MVOverviewSnapshot).delete()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    now = datetime.now(timezone.utc)

    rows = (
        db.query(EvaluationRecord.failure_class, func.count().label("count"))
        .filter(EvaluationRecord.evaluated_at >= cutoff,
                EvaluationRecord.outcome == "fail",
                EvaluationRecord.failure_class.isnot(None))
        .group_by(EvaluationRecord.failure_class)
        .all()
    )

    failure_classes = {r.failure_class: r.count for r in rows}
    total = sum(failure_classes.values())
    top = max(failure_classes, key=failure_classes.get) if failure_classes else None

    db.add(MVOverviewSnapshot(
        total_failures=total, top_failure_class=top,
        failure_classes=failure_classes, systemic_count=0,
        updated_at=now,
    ))
    db.commit()


def record_resolution(
    db: Session,
    lab_code: str,
    cluster: str,
    failure_class: str,
    failing_eval_id: Optional[int],
    resolved_eval_id: Optional[int],
    detected_at: datetime,
    resolved_at: datetime,
) -> Optional[ResolutionRecord]:
    """Create a ResolutionRecord when a fail→pass transition is detected.

    Uses _determine_resolution_cause from historical_miner to attribute what
    fixed it: stargate_remediated, human_remediated, namespace_recycled,
    incident_acknowledged, geolux_remediated, or self_resolved.
    """
    from engine.historical_miner import _determine_resolution_cause

    cause = _determine_resolution_cause(lab_code, cluster or "", resolved_eval_id or 0, db)

    ttr = (resolved_at - detected_at).total_seconds() if detected_at and resolved_at else None

    rec = ResolutionRecord(
        lab_code=lab_code,
        cluster=cluster,
        failure_class=failure_class,
        failing_eval_id=failing_eval_id,
        resolved_eval_id=resolved_eval_id,
        resolution_type=cause.get("cause", "self_resolved"),
        resolved_by=cause.get("resolved_by"),
        resolution_action=cause.get("action"),
        detected_at=detected_at,
        resolved_at=resolved_at,
        ttr_seconds=ttr,
        audit_evidence=cause.get("audit_evidence"),
    )
    db.add(rec)
    db.commit()
    return rec


# --- Investigations ---

def create_investigation(
    db: Session,
    job_id: str,
    lab_code: str,
    cluster: str,
    failure_class: str,
    trigger_type: str = "manual",
    triggering_eval_id: Optional[int] = None,
) -> InvestigationRecord:
    record = InvestigationRecord(
        job_id=job_id,
        lab_code=lab_code,
        cluster=cluster,
        namespace=lab_code,
        failure_class=failure_class,
        trigger_type=trigger_type,
        status="queued",
        triggering_eval_id=triggering_eval_id,
        created_at=datetime.now(timezone.utc),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def start_investigation(db: Session, job_id: str) -> None:
    record = db.query(InvestigationRecord).filter(
        InvestigationRecord.job_id == job_id
    ).with_for_update().first()
    if record:
        from engine.functional_alignment import claim_source_events, find_knowledge, gate_enabled
        try:
            if record.status != "queued":
                raise ValueError("Investigation is not queued")
            record.status = "running"
            record.started_at = datetime.now(timezone.utc)
            if gate_enabled("diagnosis_claims"):
                source_id = (db.query(EvaluationRecord.source_event_id).filter(
                    EvaluationRecord.id == record.triggering_eval_id,
                ).scalar() if record.triggering_eval_id else None)
                if source_id:
                    if not claim_source_events(db, record):
                        raise ValueError("Source evidence claim unavailable; diagnosis not started")
            db.commit()
        except Exception:
            db.rollback()
            raise
        try:
            if gate_enabled("knowledge_retrieval"):
                matches = find_knowledge(db, record.lab_code, record.failure_class or "")
                record.knowledge_match = {"matches": matches} if matches else None
                db.commit()
        except Exception:
            db.rollback()


def _analysis_digest(analysis: Optional[str]) -> Optional[str]:
    """Content digest for `investigations.evidence_hash`.

    The column was never written by any code path, so every row carried NULL
    while the dashboard and admin API returned it as if it were populated. A
    digest of the stored analysis makes an identical diagnosis identifiable
    across runs; the adjudication path supplies its own evidence digest, which
    covers the frozen evidence rather than only the report.

    Returns None when there is no analysis to digest — a provider failure
    stores an error, not evidence, and a constant hash of the empty string
    would read as a real one.
    """
    if not analysis:
        return None
    return hashlib.sha256(analysis.encode()).hexdigest()


def complete_investigation(
    db: Session,
    job_id: str,
    analysis: str,
    tool_calls: Optional[list] = None,
    iterations: Optional[int] = None,
    model_used: Optional[str] = None,
    cost_estimate: Optional[float] = None,
    root_cause: Optional[str] = None,
    remediation_suggestion: Optional[str] = None,
    codebase_link: Optional[str] = None,
    trust_dimensions: Optional[dict] = None,
    fallback: bool = False,
    error: Optional[str] = None,
    evidence_hash: Optional[str] = None,
) -> bool:
    """Persist a finished investigation. Returns True when the row was written.

    A row the stuck-investigation sweeper already failed is *not* overwritten:
    the worker thread outlives the 300 s batch timeout, so a late finalisation
    would otherwise resurrect an `error` row as `complete` and hide the hang it
    was failed for. The failure stands; the analysis is discarded, which is
    honest — the run was already declared dead.
    """
    record = db.query(InvestigationRecord).filter(
        InvestigationRecord.job_id == job_id
    ).first()
    if not record:
        return False
    if record.status == "error":
        logger.warning(
            "Discarding completed investigation %s: already failed (%s)",
            job_id, (record.error or "no reason recorded")[:120],
        )
        return False
    # A run that produced no final report is not complete. The callers pass
    # error when analysis_is_incomplete() rejected the LLM's answer; stamping
    # the row 'complete' anyway hid the failure from reviewers — 102 rows in
    # production carry a non-null error with status='complete' and an empty
    # root_cause. Persist the evidence for debugging, but say what happened.
    record.status = "error" if error else "complete"
    record.completed_at = datetime.now(timezone.utc)
    record.analysis = analysis
    record.tool_calls = tool_calls
    record.iterations = iterations
    record.model_used = model_used
    record.cost_estimate = cost_estimate
    record.root_cause = root_cause
    record.remediation_suggestion = remediation_suggestion
    record.codebase_link = codebase_link
    record.trust_dimensions = trust_dimensions
    record.fallback = fallback
    record.error = error
    record.evidence_hash = evidence_hash or _analysis_digest(analysis)
    db.commit()
    try:
        from engine.functional_alignment import (
            create_jira_draft, finish_source_event_claims, gate_enabled,
            queue_slack_delivery,
        )
        finish_source_event_claims(db, record, success=bool(analysis) and not bool(error),
                                   reason=error or ("" if analysis else "empty diagnosis"))
        # Queueing is not gated; only delivery is. An investigation completes
        # in the worker, delivery runs in the api, and coupling the two meant a
        # disabled gate threw the finding away instead of parking it. A row
        # that is never delivered is still a record of what was found.
        if not error:
            queue_slack_delivery(db, record)
        if not error and gate_enabled("jira_drafting"):
            create_jira_draft(db, record)
    except Exception:
        db.rollback()
    # ACTIONABLE investigations queue a human-review remediation action —
    # the investigate -> suggest -> approve link. Never executes: the
    # approval queue is human-review only (the same pattern as deepfield
    # incidents), honoring the no-auto-remediation constraint.
    try:
        verdict = str(((trust_dimensions or {}).get("verdict")) or "").strip().upper()
        if not error and verdict == "ACTIONABLE":
            _queue_investigation_action(db, record)
    except Exception:
        db.rollback()
    return True


def _queue_investigation_action(db: Session, record) -> Optional[int]:
    """Queue a human-review remediation for an ACTIONABLE investigation.

    The investigation's remediation_suggestion is advisory text; the queued
    action carries the catalog-mapped remediation candidates plus the full
    lineage (investigation id, job id, triggering eval) so an approver can
    trace the evidence chain. One candidate is chosen by
    engine.action_selection and the reason is stored next to the full ranking.
    Confidence is the investigation's own measured score, not a constant.
    Idempotent per investigation.
    """
    from db.models import PendingAction

    suggestion = (record.remediation_suggestion or "").strip()
    if not suggestion:
        return None

    classes = {c.strip().lower() for c in (record.failure_class or "").split(",") if c.strip()}
    catalog_actions = set()
    try:
        from engine.catalog_loader import ACTION_TO_FAILURE_CLASSES
        catalog_actions.update(
            action for action, fcs in ACTION_TO_FAILURE_CLASSES.items()
            if classes & {fc.lower() for fc in fcs}
        )
    except Exception:
        pass
    # Also match the remediation catalog's allowed_when conditions — the
    # reclamation entries (investigate_stuck_teardown, reclaim_sandbox_placement,
    # launchpad_reclaim_*) live there, not in the hardcoded policy map.
    catalog_entries = []
    try:
        from engine.catalog_loader import load_catalog
        catalog_entries = load_catalog()
        for entry in catalog_entries:
            for condition in entry.allowed_when:
                parts = condition.split("==")
                if (len(parts) == 2 and parts[0].strip() == "failure_class"
                        and parts[1].strip().lower() in classes):
                    catalog_actions.add(entry.id)
                    break
    except Exception:
        pass
    catalog_actions = sorted(catalog_actions)

    # One action is queued, but the row keeps the whole candidate set and the
    # reason this one won. Selection used to be `catalog_actions[0]` — the
    # alphabetically first string — which silently preferred observations over
    # mutations. See engine/action_selection.py.
    from engine.action_selection import investigation_confidence, select_action
    selection = select_action(catalog_actions, catalog=catalog_entries)
    action_type = selection.chosen or "investigation_remediation"
    confidence, confidence_basis = investigation_confidence(record.trust_dimensions)

    existing = db.query(PendingAction).filter(
        PendingAction.proposed_by == "investigation",
        PendingAction.target == record.namespace,
        PendingAction.status.in_(("pending", "approved")),
    ).all()
    if any((a.parameters or {}).get("investigation_id") == record.id for a in existing):
        return None

    action = PendingAction(
        action_type=action_type,
        target=record.namespace,
        proposed_by="investigation",
        parameters={
            "investigation_id": record.id,
            "job_id": record.job_id,
            "triggering_eval_id": record.triggering_eval_id,
            "failure_class": record.failure_class,
            "root_cause": (record.root_cause or "")[:500],
            "remediation_suggestion": suggestion[:2000],
            "catalog_actions": catalog_actions,
            "action_selection": {
                "policy": selection.policy,
                "chosen": action_type,
                "ranked_candidates": selection.ranked,
                "reason": selection.reason,
            },
            "confidence_basis": confidence_basis,
            "cluster": record.cluster,
        },
        confidence=confidence,
        source_event_id=f"investigation:{record.id}:v{record.diagnosis_version or 1}",
        status="pending",
        proposed_at=datetime.now(timezone.utc),
    )
    db.add(action)
    db.commit()
    return action.id


def link_remediation_verification(db: Session, max_links: int = 50) -> int:
    """Link executed remediations to the passing eval that verified them.

    The verify leg of the investigate -> suggest -> approve -> verify loop:
    for each unresolved remediation, find the first passing evaluation for
    the same lab after the remediation was applied and record it as
    verification_eval_id. Returns the number of remediations verified.
    """
    from db.models import EvaluationRecord, RemediationRecord

    unresolved = db.query(RemediationRecord).filter(
        RemediationRecord.resolved.is_(None),
    ).order_by(RemediationRecord.id.desc()).limit(max_links).all()
    linked = 0
    for remediation in unresolved:
        try:
            applied_at = remediation.applied_at
            if applied_at is None:
                continue
            if applied_at.tzinfo is None:
                applied_at = applied_at.replace(tzinfo=timezone.utc)
            verification = db.query(EvaluationRecord.id).filter(
                EvaluationRecord.lab_code == remediation.run_id,
                EvaluationRecord.outcome == "pass",
                EvaluationRecord.evaluated_at > applied_at,
            ).order_by(EvaluationRecord.evaluated_at.asc()).first()
            if verification:
                remediation.verification_eval_id = verification.id
                remediation.resolved = True
                remediation.resolved_at = datetime.now(timezone.utc)
                linked += 1
        except Exception:
            continue
    if linked:
        db.commit()
    return linked


def fail_investigation(db: Session, job_id: str, error: str) -> None:
    record = db.query(InvestigationRecord).filter(
        InvestigationRecord.job_id == job_id
    ).first()
    if record:
        record.status = "error"
        record.error = error[:500] if error else None
        record.completed_at = datetime.now(timezone.utc)
        db.commit()
        try:
            from engine.functional_alignment import finish_source_event_claims
            finish_source_event_claims(db, record, success=False, reason=error)
        except Exception:
            db.rollback()


def get_investigation(db: Session, job_id: str) -> Optional[InvestigationRecord]:
    return db.query(InvestigationRecord).filter(
        InvestigationRecord.job_id == job_id
    ).first()


def get_recent_investigation(
    db: Session, lab_code: str, failure_class: Optional[str] = None, hours: int = 4,
) -> Optional[InvestigationRecord]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    q = db.query(InvestigationRecord).filter(
        InvestigationRecord.lab_code == lab_code,
        InvestigationRecord.created_at >= cutoff,
    )
    if failure_class:
        q = q.filter(InvestigationRecord.failure_class == failure_class)
    return q.order_by(InvestigationRecord.created_at.desc()).first()


def get_recent_complete_investigation(
    db: Session, lab_code: str, failure_class: str, hours: int = 24,
) -> Optional[InvestigationRecord]:
    """Most recent COMPLETE investigation for lab_code whose failure_class
    contains the given failure_class (comma-joined multi-class safe),
    within `hours`, that has a root_cause and an ACTIONABLE verdict.
    Returns InvestigationRecord or None.

    TRANSIENT verdicts never match: a self-resolving diagnosis must not
    suppress re-investigation. trust_dimensions is JSON, so the verdict
    check runs in Python over the newest candidates (limit 10) instead of
    a non-portable JSON path query.
    """
    if not lab_code or not failure_class:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    candidates = (
        db.query(InvestigationRecord)
        .filter(
            InvestigationRecord.lab_code == lab_code,
            InvestigationRecord.status == "complete",
            InvestigationRecord.root_cause.isnot(None),
            InvestigationRecord.root_cause != "",
            InvestigationRecord.failure_class.contains(failure_class),
            InvestigationRecord.created_at >= cutoff,
        )
        .order_by(InvestigationRecord.created_at.desc())
        .limit(10)
        .all()
    )
    for inv in candidates:
        if (inv.trust_dimensions or {}).get("verdict") == "ACTIONABLE":
            return inv
    return None


def record_investigation_recurrence(
    db: Session,
    investigation_id: int,
    triggering_eval_id: Optional[int] = None,
    note: Optional[str] = None,
) -> Optional[InvestigationRecord]:
    """Attach a deduped trigger attempt to an existing investigation.

    Debounced: only records if last_recurrence_at is None or older than
    STARGATE_INVESTIGATE_RECURRENCE_DEBOUNCE_MINUTES (default 30) minutes —
    scan cycles re-emit the same failure every 5-15 minutes and must not
    inflate the count. Bumps recurrence_count, sets last_recurrence_at,
    appends {"eval_id": triggering_eval_id, "at": now_iso, "note": note}
    to recurrence_log (capped at 50 entries, oldest dropped). Commits.

    Returns the updated record, or None when the investigation does not
    exist or the write was debounced.
    """
    record = db.query(InvestigationRecord).filter(
        InvestigationRecord.id == investigation_id
    ).first()
    if not record:
        return None

    debounce_minutes = int(os.environ.get(
        "STARGATE_INVESTIGATE_RECURRENCE_DEBOUNCE_MINUTES", "30",
    ))
    now = datetime.now(timezone.utc)
    if record.last_recurrence_at is not None:
        last = record.last_recurrence_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if (now - last).total_seconds() < debounce_minutes * 60:
            return None

    record.recurrence_count = (record.recurrence_count or 0) + 1
    record.last_recurrence_at = now
    log = list(record.recurrence_log or [])
    log.append({
        "eval_id": triggering_eval_id,
        "at": now.isoformat(),
        "note": note,
    })
    record.recurrence_log = log[-50:]
    db.commit()
    db.refresh(record)
    return record


def count_investigations_for_catalog_item(
    db: Session, catalog_item: str, hours: int = 1,
) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    return (
        db.query(InvestigationRecord)
        .filter(
            InvestigationRecord.lab_code.contains(catalog_item),
            InvestigationRecord.created_at >= cutoff,
        )
        .count()
    )


def count_investigations_today(db: Session, trigger_type: Optional[str] = None) -> int:
    today_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    query = db.query(InvestigationRecord).filter(
        InvestigationRecord.created_at >= today_start,
    )
    if trigger_type:
        query = query.filter(InvestigationRecord.trigger_type == trigger_type)
    return query.count()


def get_queued_investigations(
    db: Session, limit: int = 5,
) -> List[InvestigationRecord]:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    return (
        db.query(InvestigationRecord)
        .filter(
            (InvestigationRecord.status == "queued")
            | (
                (InvestigationRecord.status == "dispatched")
                & (InvestigationRecord.created_at < cutoff)
            )
        )
        .order_by(InvestigationRecord.created_at.asc())
        .limit(limit)
        .all()
    )


def list_investigations(
    db: Session,
    lab_code: Optional[str] = None,
    cluster: Optional[str] = None,
    status: Optional[str] = None,
    review_state: Optional[str] = None,
    limit: int = 50,
) -> List[InvestigationRecord]:
    return _investigations_query(
        db, lab_code=lab_code, cluster=cluster, status=status,
        review_state=review_state,
    ).order_by(InvestigationRecord.created_at.desc()).limit(limit).all()


def _investigations_query(
    db: Session,
    lab_code: Optional[str] = None,
    cluster: Optional[str] = None,
    status: Optional[str] = None,
    review_state: Optional[str] = None,
):
    """The filtered query both the page and its `total` are built from.

    Kept in one place: a list and a count that drift apart is how the review
    queue came to report "Showing 25 of 25" against 3,218 waiting rows.
    """
    q = db.query(InvestigationRecord)
    if lab_code:
        q = q.filter(InvestigationRecord.lab_code == lab_code)
    if cluster:
        q = q.filter(InvestigationRecord.cluster == cluster)
    if status:
        q = q.filter(InvestigationRecord.status == status)
    if review_state:
        q = q.filter(InvestigationRecord.review_state == review_state)
    return q


def count_investigations(
    db: Session,
    lab_code: Optional[str] = None,
    cluster: Optional[str] = None,
    status: Optional[str] = None,
    review_state: Optional[str] = None,
) -> int:
    return _investigations_query(
        db, lab_code=lab_code, cluster=cluster, status=status,
        review_state=review_state,
    ).count()


ARCHIVED_REVIEW_STATE = "archived"


def archive_stale_investigations(
    db: Session,
    older_than_days: int = 30,
    now: Optional[datetime] = None,
    apply: bool = False,
) -> Dict[str, Any]:
    """Move unreviewed investigations older than a cutoff out of the queue.

    `unreviewed` accumulated every diagnosis ever produced — 3,218 rows by
    2026-12, 2,351 of them older than 30 days — so the queue read as
    "nobody has ever looked" rather than "needs a decision". Archiving is a
    distinct state, not a verdict: the diagnosis, its evidence and its root
    cause stay exactly as they were, so nothing is lost and nothing claims a
    human judged it. Only the review queue shrinks.

    A row is selected on `review_state == "unreviewed"` and `created_at <
    cutoff` regardless of status: an 80-day-old errored investigation is not a
    pending decision either. `status` is untouched, so operational reporting
    still sees it.

    Dry run (the default) reports what would move and rolls back; with
    `apply=True` the same selection is written in one transaction. Selection
    and mutation share one predicate, so a dry run cannot over-report.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=older_than_days)
    candidates = db.query(InvestigationRecord).filter(
        InvestigationRecord.review_state == "unreviewed",
        InvestigationRecord.created_at < cutoff,
    ).order_by(InvestigationRecord.id).all()

    rows = [
        {
            "id": record.id,
            "job_id": record.job_id,
            "status": record.status,
            "created_at": record.created_at.isoformat(),
        }
        for record in candidates
    ]

    if apply:
        for record in candidates:
            record.review_state = ARCHIVED_REVIEW_STATE
        db.commit()
    else:
        db.rollback()

    return {
        "cutoff": cutoff.isoformat(),
        "examined": len(rows),
        "archived": len(rows) if apply else 0,
        "rows": rows,
    }


def revert_archived_investigations(db: Session, ids: List[int]) -> int:
    """Undo an archive for the given ids. Rows already moved on are untouched."""
    if not ids:
        return 0
    updated = db.query(InvestigationRecord).filter(
        InvestigationRecord.id.in_(ids),
        InvestigationRecord.review_state == ARCHIVED_REVIEW_STATE,
    ).update(
        {InvestigationRecord.review_state: "unreviewed"},
        synchronize_session=False,
    )
    db.commit()
    return updated


def link_investigation_to_resolution(
    db: Session, investigation_id: int, resolution_id: int,
) -> None:
    record = db.query(InvestigationRecord).filter(
        InvestigationRecord.id == investigation_id
    ).first()
    if record:
        record.resolved_by_id = resolution_id
        db.commit()


def build_causal_chain(
    db: Session,
    investigation_id: Optional[int] = None,
    namespace: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble the causal chain for an investigation: symptom -> evidence ->
    diagnosis -> (adjudication) -> action -> remediation -> verification.

    The smoking-gun artifact: one view over the lineage keys (triggering_eval_id,
    investigation_id on actions, verification_eval_id on remediations) that
    shows whether a demonstrated cause is cited, a remedy was applied, and a
    passing eval proved resolution. Missing legs are reported explicitly —
    an incomplete chain is honest about what is not yet proven.
    """
    from db.models import EvaluationRecord, InvestigationRecord, PendingAction, RemediationRecord

    query = db.query(InvestigationRecord)
    if investigation_id is not None:
        inv = query.filter(InvestigationRecord.id == investigation_id).first()
    elif namespace:
        inv = query.filter(
            (InvestigationRecord.namespace == namespace)
            | (InvestigationRecord.lab_code == namespace),
        ).order_by(InvestigationRecord.id.desc()).first()
    else:
        raise ValueError("investigation_id or namespace is required")
    if not inv:
        return {"found": False, "reason": "no investigation found"}

    def _eval_summary(e):
        if not e:
            return None
        return {
            "id": e.id, "outcome": e.outcome, "failure_class": e.failure_class,
            "message": (e.message or "")[:200], "evaluated_at": e.evaluated_at.isoformat() if e.evaluated_at else None,
        }

    # T0: the symptom that triggered the investigation
    symptom = None
    if inv.triggering_eval_id:
        symptom = _eval_summary(
            db.query(EvaluationRecord).filter(EvaluationRecord.id == inv.triggering_eval_id).first())

    # Evidence collected by the agent
    evidence = [
        {"tool": tc.get("tool"), "args": tc.get("args"), "result_preview": (tc.get("result_preview") or "")[:200]}
        for tc in (inv.tool_calls or []) if isinstance(tc, dict)
    ]

    # Adjudication (if the blind review ran)
    adjudication = None
    try:
        from db.models import AdjudicationRecord
        adj = db.query(AdjudicationRecord).filter(
            AdjudicationRecord.investigation_id == inv.id,
        ).order_by(AdjudicationRecord.id.desc()).first()
        if adj:
            adjudication = {
                "status": adj.status, "models": adj.models, "judge": adj.judge,
                "reason": adj.reason, "completed_at": adj.completed_at.isoformat() if adj.completed_at else None,
            }
    except Exception:
        pass

    # The queued / approved action
    action = None
    pending = db.query(PendingAction).filter(
        PendingAction.proposed_by == "investigation",
        PendingAction.target == inv.namespace,
    ).order_by(PendingAction.id.desc()).all()
    for candidate in pending:
        if (candidate.parameters or {}).get("investigation_id") == inv.id:
            action = {
                "id": candidate.id, "action_type": candidate.action_type,
                "status": candidate.status, "parameters": candidate.parameters,
                "proposed_at": candidate.proposed_at.isoformat() if candidate.proposed_at else None,
            }
            break

    # The executed remediation and its verification eval (T2)
    remediation = None
    verification = None
    rem = db.query(RemediationRecord).filter(
        RemediationRecord.notes == f"investigation:{inv.id}",
    ).order_by(RemediationRecord.id.desc()).first()
    if rem:
        remediation = {
            "id": rem.id, "remediation_id": rem.remediation_id,
            "action_taken": (rem.action_taken or "")[:200],
            "applied_at": rem.applied_at.isoformat() if rem.applied_at else None,
            "resolved": rem.resolved,
        }
        if rem.verification_eval_id:
            verification = _eval_summary(
                db.query(EvaluationRecord).filter(EvaluationRecord.id == rem.verification_eval_id).first())

    verdict = ((inv.trust_dimensions or {}).get("verdict")) if inv.trust_dimensions else None
    chain = {
        "found": True,
        "investigation": {
            "id": inv.id, "job_id": inv.job_id, "namespace": inv.namespace,
            "lab_code": inv.lab_code, "cluster": inv.cluster,
            "failure_class": inv.failure_class, "status": inv.status,
            "created_at": inv.created_at.isoformat() if inv.created_at else None,
            "recurrence_count": inv.recurrence_count or 0,
            "last_recurrence_at": inv.last_recurrence_at.isoformat() if inv.last_recurrence_at else None,
        },
        "symptom": symptom,
        "evidence": evidence,
        "evidence_count": len(evidence),
        "diagnosis": {
            "root_cause": inv.root_cause,
            "remediation_suggestion": inv.remediation_suggestion,
            "verdict": verdict,
            "confidence": (inv.trust_dimensions or {}).get("confidence") if inv.trust_dimensions else None,
        },
        "adjudication": adjudication,
        "action": action,
        "remediation": remediation,
        "verification": verification,
    }
    chain["chain_complete"] = bool(
        symptom and inv.root_cause and remediation and verification and verification["outcome"] == "pass"
    )
    chain["missing_legs"] = [
        leg for leg, present in [
            ("symptom_eval", bool(symptom)),
            ("diagnosis", bool(inv.root_cause)),
            ("action", bool(action)),
            ("remediation", bool(remediation)),
            ("verification_eval", bool(verification)),
        ] if not present
    ]
    return chain


def save_capacity_forecast(db: Session, *, generated_at, window_hours: int,
                           risk: str, authority: str,
                           supply_vm_slots=None, supply_basis=None,
                           sessions_total: int = 0, sessions_with_profiles: int = 0,
                           sessions_fallback: int = 0, peak_hour=None,
                           hourly=None):
    """Persist one capacity-forecast/v1 cycle (authority gate, A-track)."""
    from db.models import CapacityForecastRecord
    record = CapacityForecastRecord(
        generated_at=generated_at, window_hours=window_hours,
        risk=risk, authority=authority,
        supply_vm_slots=supply_vm_slots, supply_basis=supply_basis,
        sessions_total=sessions_total,
        sessions_with_profiles=sessions_with_profiles,
        sessions_fallback=sessions_fallback,
        peak_hour=peak_hour, hourly=hourly,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


def latest_capacity_forecasts(db: Session, limit: int = 20) -> list:
    """Most recent persisted forecasts, newest first."""
    from db.models import CapacityForecastRecord
    return (
        db.query(CapacityForecastRecord)
        .order_by(CapacityForecastRecord.generated_at.desc(), CapacityForecastRecord.id.desc())
        .limit(limit)
        .all()
    )


def record_reclamation_resolution(
    db: Session, *, lab_code: str, cluster: str = "",
    source: str = "aap_destroy_job", source_ref: str = "",
    occurred_at=None,
) -> Optional[ResolutionRecord]:
    """Write the lifecycle ground truth for one legitimate reclamation.

    The approved diagnosis (investigation 2612, Nov 13 2026) named the
    gap: teardowns complete without resolution records, so the evaluator
    fires on absent namespaces and the feedback loops miss the closure.
    Every reclamation-outcome/v1 RECLAIMED observation writes exactly one
    record — idempotent per (source, source_ref), the durable-event rule.

    failure_class is 'lifecycle_complete' (not a failure — the record
    exists so lifecycle-aware consumers can distinguish absence-by-
    teardown from absence-by-breakage); audit_evidence carries the
    contract version and outcome.
    """
    import json
    from datetime import datetime, timezone
    from db.models import ResolutionRecord

    if not lab_code:
        return None

    dedupe_key = f"reclamation:{source}:{source_ref or lab_code}"
    existing = (
        db.query(ResolutionRecord)
        .filter(ResolutionRecord.lab_code == lab_code,
                ResolutionRecord.resolution_action == dedupe_key_action(dedupe_key))
        .first()
    )
    if existing:
        return None

    now = occurred_at or datetime.now(timezone.utc)

    # Detection time: a reclamation resolves the lab's terminal failure
    # episode when one exists — the namespace was gone or failing before the
    # destroy job ran. detected_at is the start of that episode (the earliest
    # fail after the lab's last pass; the earliest fail ever for a lab that
    # never came up), and TTR is how long the lab had been failing before the
    # reclaim. A lab destroyed healthy has no detection, and ttr_seconds
    # stays NULL rather than being faked as zero. Before this, both
    # timestamps were stamped at reclaim time, so the reclaimed rows written
    # since 16 Nov 2026 carry no usable TTR — and they are the only
    # resolution records this platform still writes.
    from sqlalchemy import func

    def _utc(value):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    last_pass = db.query(func.max(EvaluationRecord.evaluated_at)).filter(
        EvaluationRecord.lab_code == lab_code,
        EvaluationRecord.outcome == "pass",
        EvaluationRecord.evaluated_at <= now,
    ).scalar()
    fail_query = db.query(func.min(EvaluationRecord.evaluated_at)).filter(
        EvaluationRecord.lab_code == lab_code,
        EvaluationRecord.outcome == "fail",
        EvaluationRecord.evaluated_at <= now,
    )
    if last_pass is not None:
        # Only the terminal episode counts: a failure the lab recovered from
        # was resolved by the recovery, not by the teardown.
        fail_query = fail_query.filter(EvaluationRecord.evaluated_at > last_pass)
    detected_at = _utc(fail_query.scalar())
    now_utc = _utc(now)
    ttr = (now_utc - detected_at).total_seconds() if detected_at is not None else None

    rec = ResolutionRecord(
        lab_code=lab_code,
        cluster=cluster or None,
        failure_class="lifecycle_complete",
        resolution_type="reclaimed",
        resolved_by=source,
        resolution_action=dedupe_key_action(dedupe_key),
        detected_at=detected_at or now,
        resolved_at=now,
        ttr_seconds=ttr,
        audit_evidence=json.dumps({
            "contract": "reclamation-outcome/v1",
            "outcome": "reclaimed",
            "source": source,
            "source_ref": source_ref,
        }),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


def dedupe_key_action(dedupe_key: str) -> str:
    """The resolution_action value used for dedupe (source:ref form)."""
    return dedupe_key.replace("reclamation:", "", 1)


def upsert_lab_placements(db: Session, pairs, *, now=None) -> Dict[str, int]:
    """Persist observed (namespace, lab code) pairs and refresh their age.

    Called by the Babylon worker once per collection cycle with the output of
    `collectors.babylon.collect_placement_identity.collect_placements`. Three
    outcomes per pair, and they mean different things:

    * **insert** — a placement we had not seen (``first_seen_at`` = now).
    * **refresh** — the same namespace still belongs to the same lab code, so
      only ``last_seen_at`` moves. This is the common case, and it is what
      makes the row evidence of a *current* placement rather than a memory.
    * **rebind** — the namespace now belongs to a different lab code. The
      namespace was reused, so ``first_seen_at`` resets: a reclaim of the
      previous lab code must not explain the absence of the new placement,
      which is exactly what `reclamation_state_for` checks.

    Idempotent: running it twice with the same pairs writes the same rows.
    Never raises for a pair it cannot use — a collector cycle that stores 440
    of 451 pairs is more useful than one that aborts and stores none.
    """
    now = now or datetime.now(timezone.utc)
    inserted = refreshed = rebound = 0
    seen = set()
    for namespace, lab_code in pairs or ():
        if not namespace or not lab_code:
            continue
        if namespace in seen:
            # Two pairs for one namespace in a single cycle means the source
            # disagreed with itself. Keep the first: the namespace is the key,
            # and choosing by iteration order would make the table's content
            # depend on dict ordering in the collector.
            logger.warning(
                "lab_placements: duplicate namespace %s in one cycle; keeping the first lab code",
                namespace,
            )
            continue
        seen.add(namespace)

        existing = (
            db.query(LabPlacement)
            .filter(LabPlacement.namespace == namespace)
            .first()
        )
        if existing is None:
            db.add(
                LabPlacement(
                    namespace=namespace,
                    lab_code=lab_code,
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
            inserted += 1
            continue

        if existing.lab_code != lab_code:
            existing.lab_code = lab_code
            existing.first_seen_at = now
            rebound += 1
        else:
            refreshed += 1
        existing.last_seen_at = now

    if inserted or refreshed or rebound:
        db.commit()
    return {"inserted": inserted, "refreshed": refreshed, "rebound": rebound}


def reclamation_state_for(db: Session, *, lab_code: Optional[str], at=None):
    """The lifecycle state that explains an absent namespace at `at`, if any.

    Reads the record written by `record_reclamation_resolution` — an AAP
    destroy job that reported success — and returns ``"reclaimed"`` when it
    accounts for the absence right now.

    Three deliberate exclusions:

    * ``resolution_type='namespace_recycled'`` (7,260 rows in 90 days) is
      attributed from "no evaluations in 30 minutes", which is the ordering
      signature `docs/intelligence/classification-roadmap.md` refuses to treat as proof. A
      missed scan and a reclaimed lab look identical to that heuristic.
    * a reclamation older than the lab's most recent pass. If the lab came
      back and is failing again, the old reclaim no longer explains the
      absence; the new failure is a new episode.
    * ``gap-%`` run rows (monitoring-gap episodes) never count as that pass.
      The reclaim episode itself is written as a `pass` row in the same cycle
      as the reclamation record, so without this the function would answer
      None for the very reclamations it explains.

    **How the key is bridged (2026-12-09).** The join above is on ``lab_code``,
    and the two sides do not speak the same language: ``evaluations.lab_code``
    is the namespace (``sandbox-8mpgx-ocp4-cluster``), while reclamation rows
    are keyed by lab template (``LB1048``, ``ZT-RHEL-BU-LAB-DEVELOPER-CNV``).
    Of 24,527 reclamation rows, zero are namespace-shaped, and `lab_mappings`
    holds no template→namespace edge. Without a bridge, a dry run over seven
    days of production absences found 4,785 rows / 1,573 labs and **0** this
    function would explain.

    The bridge is `lab_placements`: the AnarchySubject carries both identifiers
    while the lab is alive (namespace in ``job_vars.sandbox_openshift_namespace``,
    code in the subject name), and `collectors.babylon.collect_placement_identity`
    persists the pair each cycle. When no reclaim is keyed by the namespace
    itself, this resolves the namespace to its lab code and looks again. That
    covers the codes the control plane exposes — measured 8,800 of 24,638
    reclamations (36%) — and not the rest: the RHPDS ``agd-v2.*`` catalog items
    are stored by catalog name and appear on no subject namespace, so those
    reclamations still cannot be joined. A ``None`` result means "no evidence
    this key can see", not "no lab was reclaimed".

    Returns ``None`` more often than not, and that is the intended answer: no
    lifecycle evidence means the failure stands, not that it gets excused.
    """
    from datetime import datetime, timezone

    if not lab_code:
        return None
    at = at or datetime.now(timezone.utc)

    def _latest_reclaim(key: str):
        return (
            db.query(ResolutionRecord)
            .filter(
                ResolutionRecord.lab_code == key,
                ResolutionRecord.resolution_type == "reclaimed",
                # `lifecycle_complete` is written only by
                # record_reclamation_resolution, so it separates a real
                # reclamation observation from any other `reclaimed` row.
                ResolutionRecord.failure_class == "lifecycle_complete",
                ResolutionRecord.resolved_at <= at,
            )
            .order_by(ResolutionRecord.resolved_at.desc())
            .first()
        )

    def _latest_destroy_episode(key: str):
        # A destroy-complete pass episode from the gap detectors — an explicit
        # reclamation observation (an AAP destroy job that reported success,
        # or a teardown the Babylon control-plane collector watched complete).
        # The AAP resolution record is not the only place that observation
        # lands, and it is the *newer* of the two: the per-namespace
        # resolution write only landed 2026-12-14, and a destroy job that
        # names no namespace still records only the catalog-keyed episode.
        # Measured: sandbox-g5bfg-zt-ansiblebu was reclaimed by AAP job
        # 131996 on 2026-12-10 with a pass episode under
        # ZT-ANS-BU-LAB-DEVELOPER-CNV and no resolution record, and its
        # absence six hours later was scored namespace_missing
        # (investigation 3380). Same proof standard as resolution_records:
        # an observation, never the 30-minute ordering heuristic — failed and
        # stuck episodes carry a failure_class and a non-pass outcome and do
        # not match this filter.
        return (
            db.query(EvaluationRecord)
            .filter(
                EvaluationRecord.run_id.like("gap-%"),
                EvaluationRecord.stage_id == "destroy-complete",
                EvaluationRecord.outcome == "pass",
                EvaluationRecord.lab_code == key,
                EvaluationRecord.evaluated_at <= at,
            )
            .order_by(EvaluationRecord.evaluated_at.desc())
            .first()
        )

    row = _latest_reclaim(lab_code)
    placement = None
    if row is None:
        # The namespace is not itself a reclamation key. Resolve it through
        # the observed placement, which is the only place the two identifiers
        # were ever recorded together.
        placement = (
            db.query(LabPlacement)
            .filter(LabPlacement.namespace == lab_code)
            .first()
        )
        if placement is not None and placement.lab_code and placement.lab_code != lab_code:
            row = _latest_reclaim(placement.lab_code)

    resolved_at = None
    if row is not None:
        resolved_at = row.resolved_at
    else:
        # No resolution record this key can see. The destroy-complete pass
        # episode is the same observation recorded by the other collector —
        # try the namespace directly (episodes are namespace-keyed when the
        # destroy job named one), then through the placement bridge.
        episode = _latest_destroy_episode(lab_code)
        if episode is None and placement is not None and placement.lab_code and placement.lab_code != lab_code:
            episode = _latest_destroy_episode(placement.lab_code)
        if episode is None:
            return None
        resolved_at = episode.evaluated_at

    if resolved_at.tzinfo is None:
        resolved_at = resolved_at.replace(tzinfo=timezone.utc)

    if placement is not None:
        first_seen = placement.first_seen_at
        if first_seen is not None and first_seen.tzinfo is None:
            first_seen = first_seen.replace(tzinfo=timezone.utc)
        if first_seen is not None and resolved_at < first_seen:
            # The reclaim is older than this placement, so it reclaimed a
            # previous instance of the same lab code. The namespace was reused
            # and its absence is a new episode with no lifecycle evidence yet.
            return None

    came_back = (
        db.query(EvaluationRecord.id)
        .filter(
            EvaluationRecord.lab_code == lab_code,
            EvaluationRecord.outcome == "pass",
            EvaluationRecord.lifecycle_state.is_(None),
            # Gap episodes (`api.app._record_gap_detections`) write `pass` rows
            # to `evaluations` too — the AAP destroy-job success is one of
            # them, written in the same cycle as the reclamation record above.
            # That is the lifecycle event being honoured, not a lab that came
            # back: counting it would make this function answer None for
            # exactly the reclamations it exists to explain.
            ~EvaluationRecord.run_id.like("gap-%"),
            EvaluationRecord.evaluated_at > resolved_at,
            EvaluationRecord.evaluated_at <= at,
        )
        .first()
    )
    if came_back is not None:
        return None

    from engine.lifecycle import RECLAIMED

    return RECLAIMED


def get_run_showroom_context(db, run_id: str):
    """Showroom URL, status, endpoints and catalog item for a run.

    Reads stored evidence rather than the cluster, so a deleted sandbox can
    still be reproduced for the retention window.
    """
    from db.models import EvidenceRecord

    rows = db.query(EvidenceRecord).filter(EvidenceRecord.run_id == run_id).all()
    if not rows:
        return None

    def newest(kind):
        matches = [r for r in rows if r.type == kind]
        return max(matches, key=lambda r: r.timestamp) if matches else None

    health = newest("ShowroomHealth")
    routes = [r for r in rows if r.type == "Route"]
    # A namespace can expose the container view alongside the showroom; the
    # newest route is not necessarily the one that failed.
    showroom_routes = [
        r for r in routes
        if "showroom" in (((r.observed or {}).get("host") or "").lower())
    ]
    route = max(showroom_routes, key=lambda r: r.timestamp) if showroom_routes else newest("Route")
    endpoints = [r for r in rows if r.type == "Endpoints"]
    observed = (health.observed or {}) if health else {}

    route_url = observed.get("route_url") or ""
    if not route_url and route:
        host = (route.observed or {}).get("host")
        route_url = f"https://{host}" if host else ""

    ready = observed.get("ready_endpoint_count")
    if ready is None and len(endpoints) == 1:
        # A namespace has an Endpoints object per Service. Summing them is
        # meaningless (a real run showed 30 for one showroom); only a single
        # unambiguous object is safe to report.
        ready = (endpoints[0].observed or {}).get("ready_endpoint_count")

    checked = health or route
    return {
        "run_id": run_id,
        "route_url": route_url or None,
        "http_status": observed.get("http_status"),
        "error": observed.get("error") or None,
        "ready_endpoint_count": ready,
        "catalog_item": observed.get("catalog_item") or None,
        "checked_at": checked.timestamp.isoformat() if checked else None,
    }


def failure_precision(db, hours: int = 24, since=None, until=None):
    """Per failure class: volume, reach, and whether it self-resolves.

    `self_resolved` = a lab that failed this class also passed the same stage
    somewhere in the window. That is a noise signal, not ground truth: a class
    that mostly self-resolves is either flapping or measuring the wrong thing
    (showroom_route_reachable probed adminer/containerview routes for weeks).
    """
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord

    until = until or datetime.now(timezone.utc)
    since = since or (until - timedelta(hours=hours))

    passes = {
        (stage, lab)
        for stage, lab in db.query(EvaluationRecord.stage_id, EvaluationRecord.lab_code)
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.evaluated_at < until,
            EvaluationRecord.outcome == "pass",
            EvaluationRecord.lab_code.isnot(None),
        )
        .distinct()
    }

    rows = (
        db.query(
            EvaluationRecord.failure_class,
            EvaluationRecord.stage_id,
            EvaluationRecord.lab_code,
            EvaluationRecord.cluster_name,
        )
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.evaluated_at < until,
            EvaluationRecord.failure_class.isnot(None),
        )
        .all()
    )

    agg = {}
    for failure_class, stage, lab, cluster in rows:
        entry = agg.setdefault(failure_class, {
            "evaluations": 0, "labs": set(), "clusters": set(), "stages": set(),
        })
        entry["evaluations"] += 1
        if lab:
            entry["labs"].add(lab)
        if stage:
            entry["stages"].add(stage)
        if cluster:
            entry["clusters"].add(cluster)

    classes = []
    for failure_class, entry in agg.items():
        resolved = {
            lab
            for lab in entry["labs"]
            if any((stage, lab) in passes for stage in entry["stages"])
        }
        labs = len(entry["labs"])
        classes.append({
            "failure_class": failure_class,
            "evaluations": entry["evaluations"],
            "labs": labs,
            "clusters": len(entry["clusters"]),
            "self_resolved_labs": len(resolved),
            "self_resolved_pct": round(100 * len(resolved) / labs) if labs else 0,
        })

    classes.sort(key=lambda row: (-row["evaluations"], row["failure_class"]))
    return {
        "window_hours": hours,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "classes": classes,
        "summary": {
            "classes": len(classes),
            "evaluations": sum(row["evaluations"] for row in classes),
        },
    }


def save_precision_digest(db, period: str, markdown: str, generated_at=None):
    """Upsert one week's digest."""
    from datetime import datetime, timezone

    from db.models import PrecisionDigest

    generated_at = generated_at or datetime.now(timezone.utc)
    row = db.query(PrecisionDigest).filter_by(period=period).first()
    if row is None:
        row = PrecisionDigest(period=period, markdown=markdown, generated_at=generated_at)
        db.add(row)
    else:
        row.markdown = markdown
        row.generated_at = generated_at
    db.commit()
    return row


def latest_precision_digest(db):
    """The most recently generated digest, or None."""
    from db.models import PrecisionDigest

    return (
        db.query(PrecisionDigest)
        .order_by(PrecisionDigest.generated_at.desc())
        .first()
    )


# Evidence that should exist for a class to be diagnosable at all.
EXPECTED_EVIDENCE = {
    "showroom_not_ready": ("Route", "ShowroomHealth"),
    "showroom_content_missing": ("Route", "ShowroomHealth"),
    "pods_not_ready": ("PodList", "Deployment"),
    "deployment_not_ready": ("Deployment", "PodList"),
    "vmi_not_running": ("VirtualMachineInstance", "VirtualMachine"),
    "service_has_no_endpoints": ("Endpoints", "Service"),
    "route_not_admitted": ("Route",),
    "pvc_pending": ("PersistentVolumeClaim",),
}


def evidence_completeness(db, hours: int = 24):
    """Of the runs failing a class, how many carry the evidence to diagnose it?

    A failure you cannot diagnose is worse than no failure record: it costs an
    investigation and returns nothing.
    """
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord, EvidenceRecord

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    failing = (
        db.query(EvaluationRecord.failure_class, EvaluationRecord.run_id)
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.failure_class.in_(list(EXPECTED_EVIDENCE)),
        )
        .distinct()
        .all()
    )

    runs_by_class = {}
    for failure_class, run_id in failing:
        runs_by_class.setdefault(failure_class, set()).add(run_id)

    all_runs = {run_id for runs in runs_by_class.values() for run_id in runs}
    kinds_by_run = {}
    if all_runs:
        for run_id, evidence_type in (
            db.query(EvidenceRecord.run_id, EvidenceRecord.type)
            .filter(EvidenceRecord.run_id.in_(all_runs))
            .distinct()
        ):
            kinds_by_run.setdefault(run_id, set()).add(evidence_type)

    rows = []
    for failure_class, run_ids in runs_by_class.items():
        expected = EXPECTED_EVIDENCE[failure_class]
        covered = sum(
            1 for run_id in run_ids
            if all(kind in kinds_by_run.get(run_id, set()) for kind in expected)
        )
        rows.append({
            "failure_class": failure_class,
            "failing_runs": len(run_ids),
            "expected": list(expected),
            "covered_runs": covered,
            "coverage_pct": round(100 * covered / len(run_ids)) if run_ids else 0,
        })
    rows.sort(key=lambda row: (row["coverage_pct"], -row["failing_runs"]))
    return {"window_hours": hours, "classes": rows}


def failure_owners(db, hours: int = 24):
    """Which owner/team is behind the failing labs.

    Reads the provisioner's LabMapping (indexed by lab_code) rather than
    scanning Namespace evidence: that scan read tens of millions of evidence
    rows and blew the route timeout, so the tool never returned.
    """
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord, LabMapping

    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    by_lab = {}
    for failure_class, lab, cluster in (
        db.query(
            EvaluationRecord.failure_class,
            EvaluationRecord.lab_code,
            EvaluationRecord.cluster_name,
        )
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.failure_class.isnot(None),
            EvaluationRecord.lab_code.isnot(None),
        )
        .all()
    ):
        entry = by_lab.setdefault(lab, {"failures": 0, "classes": set(), "clusters": set()})
        entry["failures"] += 1
        entry["classes"].add(failure_class)
        if cluster:
            entry["clusters"].add(cluster)

    owners = {}
    if by_lab:
        owners = {
            lab_code: owner
            for lab_code, owner in db.query(LabMapping.lab_code, LabMapping.owner)
            .filter(LabMapping.lab_code.in_(list(by_lab)))
            .all()
            if owner
        }

    grouped = {}
    for lab, info in by_lab.items():
        who = owners.get(lab) or "(unattributed)"
        entry = grouped.setdefault(who, {
            "owner": who, "labs": set(), "failures": 0, "classes": set(),
        })
        entry["labs"].add(lab)
        entry["failures"] += info["failures"]
        entry["classes"] |= info["classes"]

    rows = [
        {
            "owner": entry["owner"],
            "labs": len(entry["labs"]),
            "failures": entry["failures"],
            "top_classes": sorted(entry["classes"])[:4],
        }
        for entry in grouped.values()
    ]
    rows.sort(key=lambda row: -row["failures"])
    return {"window_hours": hours, "owners": rows}


def lab_session(db, namespace: str, hours: int = 168):
    """One lab's life, assembled from what we already recorded.

    A lab is identified by its namespace: scans store it as `lab_code`, while
    container runs store a different `namespace`, so both are followed. This is
    the environment timeline — readiness, flapping, failures and teardown — not
    user behaviour (that needs RUM, which the showroom does not have yet).
    """
    from collections import Counter, defaultdict
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord, EvidenceRecord, RunRecord

    until = datetime.now(timezone.utc)
    since = until - timedelta(hours=hours)

    runs = (
        db.query(RunRecord)
        .filter(RunRecord.namespace == namespace, RunRecord.started_at >= since)
        .all()
    )
    run_ids = {run.run_id for run in runs}

    evals = (
        db.query(EvaluationRecord)
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.evaluated_at < until,
            (EvaluationRecord.lab_code == namespace)
            | (EvaluationRecord.run_id.in_(run_ids) if run_ids else False),
        )
        .order_by(EvaluationRecord.evaluated_at.asc())
        .all()
    )
    run_ids |= {evaluation.run_id for evaluation in evals}

    evidence = []
    if run_ids:
        evidence = (
            db.query(EvidenceRecord)
            .filter(EvidenceRecord.run_id.in_(run_ids))
            .order_by(EvidenceRecord.timestamp.asc())
            .all()
        )

    if not runs and not evals and not evidence:
        return {"found": False, "namespace": namespace, "window_hours": hours}

    stamps = [run.started_at for run in runs if run.started_at]
    stamps += [evaluation.evaluated_at for evaluation in evals if evaluation.evaluated_at]
    stamps += [item.timestamp for item in evidence if item.timestamp]
    first_seen = min(stamps)
    last_seen = max(stamps)

    # Stage-by-stage transitions: fail→pass is a flap, not progress.
    by_stage = defaultdict(list)
    for evaluation in evals:
        by_stage[evaluation.stage_id].append(evaluation)

    transitions = []
    flaps = 0
    first_pass = {}
    for stage, sequence in by_stage.items():
        previous = None
        for evaluation in sequence:
            if previous is not None and evaluation.outcome != previous:
                transitions.append({
                    "at": evaluation.evaluated_at.isoformat(),
                    "stage": stage,
                    "from": previous,
                    "to": evaluation.outcome,
                })
                if previous == "fail" and evaluation.outcome == "pass":
                    flaps += 1
            if evaluation.outcome == "pass" and stage not in first_pass:
                first_pass[stage] = evaluation.evaluated_at
            previous = evaluation.outcome

    ready_at = max(first_pass.values()) if first_pass else None
    observed_stages = {evaluation.stage_id for evaluation in evals}
    all_stages_passed = observed_stages and observed_stages == set(first_pass)

    namespace_evidence = [item for item in evidence if item.type == "Namespace"]
    latest_namespace = namespace_evidence[-1].observed if namespace_evidence else {}
    anarchy = [item for item in evidence if item.type == "AnarchySubject"]
    latest_anarchy = anarchy[-1].observed if anarchy else {}

    # Namespace annotations are not always populated; the provisioner's
    # mapping (lab_code → owner/ci_slug) is the next best identity.
    from db.models import LabMapping, RunRecord as _RunRecord

    mapping = db.query(LabMapping).filter(LabMapping.lab_code == namespace).first()
    run_rows = (
        db.query(_RunRecord).filter(_RunRecord.run_id.in_(run_ids)).all()
        if run_ids else []
    )

    failed = [evaluation for evaluation in evals if evaluation.outcome == "fail"]
    owners = {
        "owner": (latest_namespace or {}).get("owner") or (mapping.owner if mapping else "") or "",
        "owner_email": (latest_namespace or {}).get("owner_email") or "",
        "catalog_item": (latest_namespace or {}).get("catalog_item")
        or (mapping.ci_slug if mapping else "")
        or "",
    }
    clusters = Counter(run.cluster_name for run in run_rows if run.cluster_name)

    return {
        "found": True,
        "namespace": namespace,
        "window_hours": hours,
        "owner": owners["owner"],
        "owner_email": owners["owner_email"],
        "catalog_item": owners["catalog_item"],
        "cluster": clusters.most_common(1)[0][0] if clusters else "",
        "first_seen": first_seen.isoformat(),
        "last_seen": last_seen.isoformat(),
        "duration_minutes": round((last_seen - first_seen).total_seconds() / 60),
        "runs": {
            "total": len(run_rows),
            "failed": sum(1 for run in run_rows if run.status == "failed"),
            "open": sum(1 for run in run_rows if run.status in ("pending", "running")),
        },
        "evaluations": {
            "total": len(evals),
            "failed": len(failed),
            "top_failure_classes": [
                {"class": name, "count": count}
                for name, count in Counter(
                    evaluation.failure_class for evaluation in failed
                    if evaluation.failure_class
                ).most_common(5)
            ],
        },
        "ready_at": ready_at.isoformat() if (ready_at and all_stages_passed) else None,
        "time_to_ready_minutes": (
            round((ready_at - first_seen).total_seconds() / 60)
            if (ready_at and all_stages_passed)
            else None
        ),
        "flaps": flaps,
        "evidence": {
            "count": len(evidence),
            "kinds": sorted({item.type for item in evidence}),
        },
        "state": {
            "namespace_phase": (latest_namespace or {}).get("phase"),
            "anarchy_state": (latest_anarchy or {}).get("current_state"),
            "anarchy_last_error": (latest_anarchy or {}).get("no_error_conditions") is False,
        },
        "timeline": transitions[-50:],
    }


def lab_story(db, lab: str, hours: int = 168):
    """One lab's whole loop, as one object: signal → class → decision → action → learning.

    The demo (and any reviewer) should not have to stitch five endpoints with
    five different subjects. Everything here is read-only and sourced from
    stored evidence; absences are reported as absences.
    """
    from datetime import datetime, timedelta, timezone

    from db.models import (
        EvaluationRecord,
        InvestigationRecord,
        KnowledgeEntry,
        PendingAction,
        RemediationRecord,
    )

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)

    evaluations = (
        db.query(EvaluationRecord)
        .filter(
            EvaluationRecord.lab_code == lab,
            EvaluationRecord.evaluated_at >= since,
        )
        .order_by(EvaluationRecord.evaluated_at.desc())
        .all()
    )
    session = lab_session(db, lab, hours=hours)
    if not evaluations and not session.get("found"):
        return {"found": False, "lab": lab, "window_hours": hours}

    latest_by_stage = {}
    for evaluation in evaluations:
        latest_by_stage.setdefault(evaluation.stage_id, evaluation)
    failing = next(
        (e for e in evaluations if e.outcome == "fail"), None
    )

    investigation = (
        db.query(InvestigationRecord)
        .filter(
            (InvestigationRecord.namespace == lab)
            | (InvestigationRecord.lab_code == lab)
        )
        .order_by(InvestigationRecord.id.desc())
        .first()
    )

    chain = {}
    if investigation:
        try:
            chain = build_causal_chain(db, investigation_id=investigation.id)
        except Exception:
            chain = {}

    pending = (
        db.query(PendingAction)
        .filter(PendingAction.target == lab, PendingAction.status == "pending")
        .order_by(PendingAction.id.desc())
        .first()
    )
    pending_total = db.query(PendingAction).filter(PendingAction.status == "pending").count()

    knowledge_for_lab = 0
    if investigation:
        knowledge_for_lab = (
            db.query(KnowledgeEntry)
            .filter(KnowledgeEntry.investigation_id == investigation.id)
            .count()
        )
    knowledge_total = db.query(KnowledgeEntry).filter(KnowledgeEntry.active == True).count()  # noqa: E712

    thirty_days = now - timedelta(days=30)
    investigations_30d = (
        db.query(InvestigationRecord)
        .filter(InvestigationRecord.created_at >= thirty_days)
        .count()
    )
    verified_30d = (
        db.query(RemediationRecord)
        .filter(
            RemediationRecord.applied_at >= thirty_days,
            RemediationRecord.verification_eval_id.isnot(None),
        )
        .count()
    )

    diagnosis = (chain.get("diagnosis") or {}) if isinstance(chain, dict) else {}
    root_cause = investigation.root_cause if investigation else ""
    legs = {
        "symptom": bool(chain.get("symptom")),
        "evidence": bool(chain.get("evidence")),
        "diagnosis": bool(root_cause),
        "adjudication": bool(chain.get("adjudication")),
        "action": bool(chain.get("action") or pending),
        "remediation": bool(chain.get("remediation")),
        "verification": bool(chain.get("verification")),
    }

    criterion = ""
    if failing and failing.message:
        criterion = failing.message.replace("Entry criterion not met: ", "").split(" — ")[0]

    return {
        "found": True,
        "lab": lab,
        "generated_at": now.isoformat(),
        "window_hours": hours,
        "signal": {
            "state": "failing" if failing else ("ready" if latest_by_stage and all(e.outcome == "pass" for e in latest_by_stage.values()) else "unknown"),
            "cluster": session.get("cluster", ""),
            "owner": session.get("owner", ""),
            "catalog_item": session.get("catalog_item", ""),
            "first_seen": session.get("first_seen"),
            "last_seen": session.get("last_seen"),
            "stages": {stage: evaluation.outcome for stage, evaluation in latest_by_stage.items()},
        },
        "classification": {
            "stage": failing.stage_id if failing else None,
            "failure_class": failing.failure_class if failing else None,
            "criterion": criterion or None,
            "message": (failing.message or "")[:200] if failing else None,
            "at": failing.evaluated_at.isoformat() if failing else None,
        },
        "decision": {
            "investigation_id": investigation.id if investigation else None,
            "chain_complete": bool(chain.get("chain_complete")) if chain else False,
            "missing_legs": chain.get("missing_legs", []) if chain else [],
            "root_cause": (root_cause or str(diagnosis.get("root_cause") or ""))[:300],
            "legs": legs,
        },
        "action": {
            "pending_for_lab": 1 if pending else 0,
            "action_type": pending.action_type if pending else None,
            "confidence": pending.confidence if pending else None,
            "queue_pending_total": pending_total,
        },
        "learning": {
            "knowledge_for_lab": knowledge_for_lab,
            "knowledge_total": knowledge_total,
        },
        "gate": {
            "investigations_30d": investigations_30d,
            "pending_total": pending_total,
            "verified_30d": verified_30d,
        },
        "sources": [
            "evaluations", "causal-chain", "approval-queue", "knowledge",
        ],
    }


def fleet_divergence(db, hours: int = 24, min_sample: int = 5, min_gap: int = 50):
    """A lab family that works on one cluster and not on another.

    Comparing "any pass" vs "any fail" is useless — every cluster has both.
    This compares per-cluster pass rates and reports only a meaningful gap
    (default: ≥50 points, ≥5 evaluations per cluster).
    """
    from collections import defaultdict
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord
    from engine.namespace import strip_sandbox_prefix

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = (
        db.query(
            EvaluationRecord.lab_code,
            EvaluationRecord.cluster_name,
            EvaluationRecord.stage_id,
            EvaluationRecord.outcome,
        )
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.lab_code.isnot(None),
            EvaluationRecord.cluster_name.isnot(None),
            EvaluationRecord.outcome.in_(("pass", "fail")),
        )
        .all()
    )

    agg = defaultdict(lambda: defaultdict(lambda: {"pass": 0, "fail": 0}))
    for lab, cluster, stage, outcome in rows:
        agg[(strip_sandbox_prefix(lab), stage)][cluster][outcome] += 1

    divergences = []
    for (family, stage), clusters in agg.items():
        rates = {}
        for cluster, counts in clusters.items():
            total = counts["pass"] + counts["fail"]
            if total < min_sample:
                continue
            rates[cluster] = 100 * counts["pass"] / total
        if len(rates) < 2:
            continue
        best, worst = max(rates, key=rates.get), min(rates, key=rates.get)
        if rates[best] - rates[worst] < min_gap:
            continue
        divergences.append({
            "family": family,
            "stage": stage,
            "gap_points": round(rates[best] - rates[worst]),
            "best_cluster": {"cluster": best, "pass_pct": round(rates[best])},
            "worst_cluster": {"cluster": worst, "pass_pct": round(rates[worst])},
            "clusters": [
                {
                    "cluster": cluster,
                    "pass": clusters[cluster]["pass"],
                    "fail": clusters[cluster]["fail"],
                    "pass_pct": round(rates[cluster]) if cluster in rates else None,
                }
                for cluster in sorted(clusters)
            ],
        })

    divergences.sort(key=lambda row: -row["gap_points"])
    return {"window_hours": hours, "divergences": divergences[:20]}


def recovery_time(db, hours: int = 24):
    """First fail → next pass, per failure class and lab.

    Uses run completion (fixed 19 Nov) only insofar as evaluations are ordered;
    a lab that never passes is reported as unrecovered, not as a zero duration.
    """
    from collections import Counter, defaultdict
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = (
        db.query(
            EvaluationRecord.lab_code,
            EvaluationRecord.stage_id,
            EvaluationRecord.outcome,
            EvaluationRecord.failure_class,
            EvaluationRecord.evaluated_at,
        )
        .filter(
            EvaluationRecord.evaluated_at >= since,
            EvaluationRecord.lab_code.isnot(None),
            EvaluationRecord.outcome.in_(("pass", "fail")),
        )
        .order_by(EvaluationRecord.evaluated_at.asc())
        .all()
    )

    sequences = defaultdict(list)
    for lab, stage, outcome, failure_class, at in rows:
        sequences[(lab, stage)].append((at, outcome, failure_class))

    durations = defaultdict(list)
    unrecovered = Counter()
    for sequence in sequences.values():
        failed_at = None
        failed_class = None
        for at, outcome, failure_class in sequence:
            if outcome == "fail":
                failed_at = at
                failed_class = failure_class or "unclassified"
            elif outcome == "pass" and failed_at is not None:
                durations[failed_class].append((at - failed_at).total_seconds() / 60)
                failed_at = None
        if failed_at is not None:
            unrecovered[failed_class] += 1

    import statistics

    def _median(values):
        return round(statistics.median(values)) if values else None

    def _percentile(values, fraction):
        if not values:
            return None
        ordered = sorted(values)
        index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
        return round(ordered[index])

    classes = []
    for failure_class in set(durations) | set(unrecovered):
        values = durations.get(failure_class, [])
        classes.append({
            "failure_class": failure_class,
            "recoveries": len(values),
            "unrecovered": unrecovered.get(failure_class, 0),
            "median_minutes": _median(values),
            "p90_minutes": _percentile(values, 0.9),
            "max_minutes": round(max(values)) if values else None,
        })
    classes.sort(key=lambda row: (-(row["median_minutes"] or 0), -row["recoveries"]))
    return {"window_hours": hours, "classes": classes}


def mcp_usage(db, hours: int = 168):
    """Who used the MCP surface, and which tools — from the durable record.

    Labels resolve key ids to people via STARGATE_API_KEY_LABELS
    (JSON: {"929e6e5f": "wharris"}); the key itself is never stored.
    """
    import json
    import os
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    from db.models import MCPCall

    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = (
        db.query(MCPCall)
        .filter(MCPCall.called_at >= since)
        .order_by(MCPCall.called_at.asc())
        .all()
    )
    try:
        labels = json.loads(os.environ.get("STARGATE_API_KEY_LABELS", "") or "{}")
    except ValueError:
        labels = {}

    by_key = Counter(row.key_id for row in rows)
    by_method = Counter(row.method for row in rows)
    tool_calls = Counter(row.tool for row in rows if row.method == "tools/call" and row.tool)
    daily = Counter(row.called_at.date().isoformat() for row in rows)

    return {
        "window_hours": hours,
        "total": len(rows),
        "first_call": rows[0].called_at.isoformat() if rows else None,
        "last_call": rows[-1].called_at.isoformat() if rows else None,
        "by_key": [
            {"key_id": key, "label": labels.get(key, ""), "calls": count}
            for key, count in by_key.most_common()
        ],
        "tools": [
            {"tool": tool, "calls": count} for tool, count in tool_calls.most_common()
        ],
        "methods": dict(by_method.most_common()),
        "daily": [{"date": day, "calls": count} for day, count in sorted(daily.items())],
    }


def live_labs(db, window_hours: int = 2, limit: int = 500):
    """The current state of every lab seen in the window.

    "Live" means the scanner evaluated it recently, and "recently" is not a
    constant: tier 3 re-checks a namespace in one sweep, measured 2026-11-23 as
    0.5 h on ocpv03 and 4.2 h on ocpv07. The default window is therefore
    *shorter* than the refresh period on four of five clusters, so the default
    response under-reports on purpose-built clusters and carries no denominator
    to say by how much — measured coverage of pod-bearing namespaces inside 2 h
    was 703 of 994. Callers that need the whole scanned fleet should pass a
    window at least as long as the slowest cluster's sweep; callers that need
    freshness should not read a lab's absence here as evidence it is gone.

    An earlier version of this docstring said "roughly every 5-15 minutes",
    which was wrong by a factor of 3 to 16.

    State is derived per stage from the latest outcome, so a lab that
    failed deployment but passed namespace is reported as failing, not ready.

    `ready` includes labs whose only non-pass outcome is `warn`, with
    `degraded: true` and the warning stages listed. `warn` is reached only
    after the evaluator rules out a required failure *and* rules out an
    unobserved criterion, so it means "all required criteria observed
    passing, an optional one observed failing" — not "not measured". `unknown`
    is reserved for a stage that is genuinely indeterminate or in retry.

    Owner/catalog come from LabMapping: namespace annotations are usually empty.
    """
    from collections import Counter
    from datetime import datetime, timedelta, timezone

    from db.models import EvaluationRecord, LabMapping
    from engine.namespace import strip_sandbox_prefix

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=window_hours)

    def _aware(value):
        # SQLite returns naive datetimes; Postgres returns aware ones.
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    rows = (
        db.query(
            EvaluationRecord.lab_code,
            EvaluationRecord.cluster_name,
            EvaluationRecord.stage_id,
            EvaluationRecord.outcome,
            EvaluationRecord.failure_class,
            EvaluationRecord.evaluated_at,
        )
        .filter(
            EvaluationRecord.evaluated_at >= since,
            # Only real lab namespaces: cluster-health, dependency and model
            # evaluations also set lab_code (to the cluster/service name), and
            # counting those made "labs" include babylon, primary and jira.
            # The predicate itself lives in db/lab_identity.py, so the API, the
            # miners and the collector cannot drift apart on what a lab is.
            lab_code_filter(EvaluationRecord.lab_code),
        )
        .order_by(EvaluationRecord.evaluated_at.asc())
        .all()
    )

    labs = {}
    for lab, cluster, stage, outcome, failure_class, at in rows:
        entry = labs.setdefault(lab, {
            "lab": lab,
            "cluster": cluster or "",
            "stages": {},
            "warned": {},
            "first_seen": at,
            "last_seen": at,
            "failure_class": None,
        })
        entry["stages"][stage] = outcome
        entry["last_seen"] = at
        if cluster:
            entry["cluster"] = cluster
        if outcome == "fail" and failure_class:
            entry["failure_class"] = failure_class
        if outcome == "warn" and failure_class:
            entry["warned"][stage] = failure_class

    mappings = {}
    if labs:
        for mapping in (
            db.query(LabMapping).filter(LabMapping.lab_code.in_(list(labs))).all()
        ):
            mappings[mapping.lab_code] = mapping

    records = []
    for lab, entry in labs.items():
        entry["first_seen"] = _aware(entry["first_seen"])
        entry["last_seen"] = _aware(entry["last_seen"])
        outcomes = set(entry["stages"].values())
        # `warn` is not ignorance. The rubric evaluator only reaches WARN after
        # it has ruled out a required failure and ruled out any unobserved
        # criterion (engine/rubric_evaluator.py: fail → indeterminate → warn →
        # pass). WARN therefore means "every required criterion was observed
        # passing, at least one optional criterion was observed failing" — a
        # lab a user can be given, with a caveat. Reporting it as `unknown`
        # claims we never measured it, which is the one thing we know is false.
        #
        # Verified against the live store rather than assumed: 172 warn rows in
        # 2 h, 0 with a required criterion not observed True, 0 containing an
        # unobserved criterion. All 172 were vm-runtime-ready with the VM
        # running and the guest agent not connected.
        #
        # `retry` and `escalate` stay unknown: they are stage-level markers,
        # not a statement about readiness.
        if "fail" in outcomes:
            state = "failing"
        elif outcomes <= {"pass", "warn"}:
            state = "ready"
        else:
            state = "unknown"
        warnings = [
            {"stage": stage, "failure_class": entry["warned"].get(stage)}
            for stage, outcome in sorted(entry["stages"].items())
            if outcome == "warn"
        ]
        mapping = mappings.get(lab)
        records.append({
            "lab": lab,
            "family": strip_sandbox_prefix(lab),
            "cluster": entry["cluster"],
            "state": state,
            # A lab that passed every required criterion but tripped an
            # optional one is ready-with-caveat. `degraded` is a sub-count of
            # ready, so it never claims a failing lab is merely degraded.
            "degraded": state == "ready" and bool(warnings),
            "warnings": warnings,
            "stages": entry["stages"],
            "failure_class": entry["failure_class"] if state == "failing" else None,
            "owner": (mapping.owner if mapping else "") or "",
            "catalog_item": (mapping.ci_slug if mapping else "") or "",
            "first_seen": entry["first_seen"].isoformat(),
            "last_seen": entry["last_seen"].isoformat(),
            "age_minutes": round((now - entry["first_seen"]).total_seconds() / 60),
            "idle_minutes": round((now - entry["last_seen"]).total_seconds() / 60),
        })

    records.sort(key=lambda r: (r["state"] != "failing", -r["age_minutes"]))
    summary = Counter(record["state"] for record in records)
    return {
        "window_hours": window_hours,
        "generated_at": now.isoformat(),
        "summary": {
            "labs": len(records),
            "ready": summary.get("ready", 0),
            "degraded": sum(1 for r in records if r["degraded"]),
            "failing": summary.get("failing", 0),
            "unknown": summary.get("unknown", 0),
            "unowned": sum(1 for r in records if not r["owner"]),
            "by_cluster": dict(Counter(r["cluster"] for r in records).most_common()),
            "by_family": dict(Counter(r["family"] for r in records).most_common(8)),
        },
        "labs": records[:limit],
    }
