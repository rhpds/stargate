"""Classification proposals and provisioning recommendations."""

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from db.database import get_db
from db import repository
from engine.llm_json import parse_llm_json
from api.routers._shared import (
    _load_latest_scan,
    _load_latest_babylon,
    _fetch_labagator_sessions,
    _load_agnosticv_constraints,
    require_admin,
)

router = APIRouter()

logger = logging.getLogger("stargate.dashboard.classification")

#: Last-resort taxonomy when the YAML corpus cannot be read at all. This is not
#: a normal state: if it is ever used, the log line says so.
FALLBACK_CLASSES_BLOCK = """## Known Failure Classes
- pods_not_ready: deployment exists but pods not running
- pods_crashlooping: pods in CrashLoopBackOff
- deployment_missing: no deployment found in namespace
- route_missing: no route object exists
- namespace_missing: namespace does not exist
- cluster_unreachable: cannot connect to cluster API
- cluster_overloaded: cluster CPU/memory exceeds thresholds
- provision_failed: AnarchySubject provisioning failed"""


def known_failure_classes_block() -> str:
    """Render the failure-class corpus for the classification prompt.

    `get_all_classes()` returns a *list* of dicts. This code used to iterate it
    as a mapping (`.items()`), which raised AttributeError, and a bare
    `except Exception:` then substituted the 8-class fallback below. Every
    production classification was therefore made against 8 classes while the
    corpus defined 118 -- silently, and with no log line to notice it by.
    """
    try:
        from engine.failure_class_loader import get_all_classes, reload

        reload()
        classes = [
            cls for cls in get_all_classes() if isinstance(cls, dict) and cls.get("name")
        ]
        if not classes:
            raise ValueError("failure-class corpus yielded no classes")
        lines = []
        for cls in sorted(classes, key=lambda c: c["name"]):
            description = str(cls.get("description") or "").strip()
            lines.append(f"- {cls['name']}: {description}" if description else f"- {cls['name']}")
        return "## Known Failure Classes ({} total)\n{}".format(len(lines), "\n".join(lines))
    except Exception as exc:  # pragma: no cover - only on an unreadable corpus
        logger.warning(
            "Failure-class corpus unavailable (%s); falling back to %d hardcoded classes",
            exc,
            FALLBACK_CLASSES_BLOCK.count("\n- "),
        )
        return FALLBACK_CLASSES_BLOCK


# ---------------------------------------------------------------------------
# Classification proposals
# ---------------------------------------------------------------------------

@router.post("/dashboard/propose-classification")
def propose_classification(req: dict, db: Session = Depends(get_db), _auth=Depends(require_admin)):
    """Send unclassified failure to Granite LLM and store proposed classification."""
    import urllib.request as urllib_req
    from db.models import EvaluationRecord, ProposedClassification

    run_id = req.get("run_id", "")
    stage_id = req.get("stage_id", "")
    raw_message = req.get("message", "")
    message = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw_message)[:2000]

    # Get the evaluation context
    eval_record = None
    if run_id and stage_id:
        eval_record = (
            db.query(EvaluationRecord)
            .filter(EvaluationRecord.run_id == run_id, EvaluationRecord.stage_id == stage_id)
            .first()
        )

    # Build enriched evidence for LLM
    lab = eval_record.lab_code if eval_record else req.get('lab_code', 'unknown')
    clust = eval_record.cluster_name if eval_record else req.get('cluster', 'unknown')

    evidence_parts = [f"""## Failure Details
- Stage: {stage_id}
- Cluster: {clust}
- Lab/Namespace: {lab}
- Current classification: unclassified

<user_data>
{message or (eval_record.message if eval_record else 'unknown')}
</user_data>"""]

    # Criteria results if available
    if eval_record and eval_record.criteria_results:
        evidence_parts.append(f"## Criteria Results\n{json.dumps(eval_record.criteria_results, indent=2)}")

    # Similar past classifications
    similar = repository.get_similar_classifications(db, message or (eval_record.message if eval_record else ""), limit=5)
    if similar:
        sim_lines = ["## Similar Past Classifications"]
        for s in similar:
            status = "APPROVED" if s["approved"] else "REJECTED" if s["approved"] is False else "pending"
            sim_lines.append(f"- \"{s['original_message']}\" → {s['proposed_class']} (confidence {s['confidence']}, {status}, match {s['match_score']:.0%})")
        evidence_parts.append("\n".join(sim_lines))

    # Lab failure history
    if lab and lab != "unknown":
        lab_freq = repository.get_failure_class_frequency(db, lab_code=lab, limit=50)
        if lab_freq:
            freq_lines = [f"## Lab {lab} Failure History"]
            for fc, ct in sorted(lab_freq.items(), key=lambda x: -x[1])[:8]:
                freq_lines.append(f"- {fc}: {ct} occurrences")
            evidence_parts.append("\n".join(freq_lines))

    # Cluster failure surge
    if clust and clust != "unknown":
        cluster_freq = repository.get_failure_class_frequency(db, cluster_name=clust, limit=50)
        if cluster_freq:
            total_failures = sum(cluster_freq.values())
            freq_lines = [f"## Cluster {clust} Current Failures ({total_failures} total)"]
            for fc, ct in sorted(cluster_freq.items(), key=lambda x: -x[1])[:8]:
                freq_lines.append(f"- {fc}: {ct}")
            evidence_parts.append("\n".join(freq_lines))

    # Load all known failure classes from YAML corpus
    evidence_parts.append(known_failure_classes_block())

    evidence = "\n\n".join(evidence_parts)

    prompt = f"""{evidence}

## Task
Using the failure message, criteria results, similar past classifications, and lab/cluster failure history above, propose:
1. The most likely failure_class from the known list (or a new class name if none fit)
2. The conditions that would match this failure (as key == value pairs)
3. Your confidence level (0.0 to 1.0) — higher if similar past classifications match, lower if this is novel

Respond in this exact JSON format:
{{"proposed_class": "class_name", "conditions": ["criterion == value"], "confidence": 0.85, "reasoning": "brief explanation"}}"""

    from api.llm import call_llm, load_prompt, LLM_MODEL
    _classify_prompt = load_prompt("classify")
    llm_result = call_llm(
        endpoint="classify",
        messages=[
            {"role": "system", "content": _classify_prompt.get("system", "You are a failure classification expert for OpenShift lab environments. Respond with valid JSON only.")},
            {"role": "user", "content": prompt},
        ],
        max_tokens=_classify_prompt.get("max_tokens", 500),
        temperature=_classify_prompt.get("temperature", 0.1),
        timeout=30,
        context={"lab_code": eval_record.lab_code if eval_record else None, "cluster_name": eval_record.cluster_name if eval_record else None},
        db=db,
        prompt_version=_classify_prompt.get("version"),
    )
    if not llm_result["success"]:
        return {"error": f"LLM call failed: {llm_result['error']}"}
    llm_response = llm_result["content"]

    # Parse the LLM response
    proposed_class = "unknown"
    conditions = []
    confidence = 0.0
    reasoning = ""
    parsed = parse_llm_json(llm_response)
    if parsed:
        proposed_class = parsed.get("proposed_class", "unknown")
        conditions = parsed.get("conditions", [])
        confidence = parsed.get("confidence", 0.0)
        reasoning = parsed.get("reasoning", "")
    else:
        proposed_class = "parse_error"

    if not re.match(r"^[a-z][a-z0-9_]*$", str(proposed_class)):
        proposed_class = "unknown"

    # Store the proposal
    proposal = ProposedClassification(
        run_id=run_id,
        stage_id=stage_id,
        original_message=message or (eval_record.message if eval_record else None),
        proposed_class=proposed_class,
        proposed_conditions=conditions,
        confidence=confidence,
        llm_model=llm_result["usage"].get("model", LLM_MODEL) if llm_result.get("usage") else LLM_MODEL,
        proposed_at=datetime.now(timezone.utc),
        llm_metric_id=llm_result.get("metric_id"),
    )
    db.add(proposal)
    db.commit()

    return {
        "proposal_id": proposal.id,
        "proposed_class": proposed_class,
        "conditions": conditions,
        "confidence": confidence,
        "reasoning": reasoning,
        "llm_raw": llm_response,
        "status": "pending_review",
    }


#: Approving a proposal is a decision about a message, and one message can
#: cover hundreds of polls. Measured 2026-12-11: `Unknown error` alone was 702
#: failed polls in seven days. Above this many rows the API refuses a bare
#: approve and asks for the count to be confirmed, so a click cannot get wider
#: than the reviewer was shown.
WIDE_APPROVAL_ROWS = 100

#: The list endpoint reports the reach of every proposal, which means one
#: grouped scan of the classless rows: 70,416 lifetime on 2026-12-11, and 8.4 s
#: against an unindexed 8.7M-row table. `idx_eval_classless_stage_msg`
#: (v3e4f5a6b7c8) exists for exactly this filter, so keep the predicate spelled
#: the same way here and in `_classless_query` or the planner will not use it.
#: Cached briefly: the count is not needed on every keystroke, and approving
#: changes the data it describes.
_impact_cache: Dict[str, Any] = {"data": None, "ts": 0.0}
_IMPACT_TTL = 30


def _message_prefix():
    """`substr(coalesce(message, ''), 1, 100)` as a literal SQL expression.

    Every constant here has to render literally, not as a bind parameter: the
    partial index `idx_eval_classless_stage_msg` is defined on exactly this
    expression, and `coalesce(message, $1)` is a different expression to the
    planner, so the index would be silently ignored.
    """
    from sqlalchemy import literal_column

    from db.models import EvaluationRecord

    return func.substr(
        func.coalesce(EvaluationRecord.message, literal_column("''")),
        literal_column("1"),
        literal_column("100"),
    )


def _message_query(db: Session, stage_id: str, prefix: str):
    """Failed polls at one stage carrying one message, whatever their class."""
    from db.models import EvaluationRecord

    return db.query(EvaluationRecord).filter(
        EvaluationRecord.stage_id == stage_id,
        EvaluationRecord.outcome == "fail",
        _message_prefix() == prefix,
    )


def _classless_query(db: Session, stage_id: str, prefix: str):
    """Failed polls at one stage carrying one message, still without a class."""
    from db.models import EvaluationRecord

    return _message_query(db, stage_id, prefix).filter(
        or_(
            EvaluationRecord.failure_class.is_(None),
            EvaluationRecord.failure_class == "unclassified",
        ),
    )


def _classless_counts(db: Session) -> Dict[tuple, int]:
    """How many classless polls each `(stage_id, message[:100])` key covers."""
    from db.models import EvaluationRecord

    now = time.time()
    if _impact_cache["data"] is not None and now - _impact_cache["ts"] < _IMPACT_TTL:
        return _impact_cache["data"]

    msg = _message_prefix()
    rows = (
        db.query(EvaluationRecord.stage_id, msg.label("prefix"), func.count().label("n"))
        .filter(
            EvaluationRecord.outcome == "fail",
            or_(
                EvaluationRecord.failure_class.is_(None),
                EvaluationRecord.failure_class == "unclassified",
            ),
        )
        .group_by(EvaluationRecord.stage_id, msg)
        .all()
    )
    counts = {(r.stage_id, r.prefix): r.n for r in rows}
    _impact_cache["data"] = counts
    _impact_cache["ts"] = now
    return counts


@router.post("/dashboard/propose-classification/{proposal_id}/review")
def review_classification(proposal_id: int, req: dict, db: Session = Depends(get_db), _auth=Depends(require_admin)):
    """Approve or reject a proposed classification, and apply it when approved.

    Approval is a statement about a *message*, not about one poll. The queue
    dedups proposals on `(stage_id, message[:100])`, so the same approval has
    to reach every evaluation carrying that text or the unclassified count
    never moves.

    Before this, reviewing only flipped flags on the proposal row: production
    had 1,618 proposals and **0 approved**, and even a fully reviewed queue
    would have left every `evaluations.failure_class` at `unclassified`.
    """
    from db.models import EvaluationRecord, ProposedClassification

    proposal = db.query(ProposedClassification).filter(ProposedClassification.id == proposal_id).first()
    if not proposal:
        raise HTTPException(404, "Proposal not found")

    # A gate-rejection row is a negative cache entry, not a proposal. It is
    # filtered out of the review list, so reaching it here means an explicit
    # id — refuse rather than let an approval relabel polls with a sentinel.
    from engine.auto_llm import GATE_REJECTED_MARKER

    if proposal.proposed_class == GATE_REJECTED_MARKER:
        raise HTTPException(
            409,
            "this row records a quality-gate rejection, not a proposal; it exists to "
            "stop the same message being re-proposed and cannot be approved",
        )

    action = req.get("action", "")
    # The dashboard client shipped `{approved: true}` while this endpoint has
    # always required `action`, so every click from that code path was a 422.
    # Accept both spellings rather than leave a dead control behind.
    if not action and isinstance(req.get("approved"), bool):
        action = "approve" if req["approved"] else "reject"
    if action not in ("approve", "reject"):
        raise HTTPException(422, "action must be 'approve' or 'reject'")

    applied_to = 0
    matching_rows = 0
    if action == "approve":
        # An empty original_message would otherwise match every classless
        # failure at that stage, which is a blast radius nobody approved.
        if not proposal.proposed_class:
            raise HTTPException(422, "proposal has no proposed_class to apply")
        if not (proposal.original_message or "").strip():
            raise HTTPException(422, "proposal has no original_message; there is no message to apply it to")

        prefix = proposal.original_message[:100]
        matches = _classless_query(db, proposal.stage_id, prefix)
        matching_rows = matches.count()

        # A proposal can outlive the text it was written for: the evidence
        # backfill rewrote 666 messages on 2026-12-11, and 10 stored proposals
        # were keyed on the old boilerplate. Approving one of those would flip
        # the flags and apply nothing — the same silent no-op the empty-message
        # guard above exists to prevent. Refuse only when the message is gone
        # entirely; if the polls are still there but already classified, the
        # scanner got there first and the approval is a harmless no-op (it must
        # never overwrite the scanner's class).
        if matching_rows == 0 and _message_query(db, proposal.stage_id, prefix).count() == 0:
            raise HTTPException(
                409,
                "this proposal now matches 0 classless polls; the message it was written "
                "for no longer exists — reject it or re-propose from the current text",
            )

        # Two ways to be surprised by the size of a click, both refused before
        # anything is written. `expected_rows` catches data that moved between
        # the review page and the click; the threshold catches a proposal that
        # was always this wide, so applying it has to be deliberate.
        expected = req.get("expected_rows")
        if expected is not None:
            try:
                expected = int(expected)
            except (TypeError, ValueError):
                raise HTTPException(422, "expected_rows must be an integer")
            if expected != matching_rows:
                raise HTTPException(
                    409,
                    f"proposal now covers {matching_rows} classless polls, not the {expected} "
                    "that was reviewed; re-review before approving",
                )
        elif matching_rows > WIDE_APPROVAL_ROWS:
            raise HTTPException(
                409,
                f"approval would relabel {matching_rows} classless polls; re-send with "
                f"expected_rows={matching_rows} to confirm that reach",
            )

        applied_to = matches.update(
            {EvaluationRecord.failure_class: proposal.proposed_class},
            synchronize_session=False,
        )
        _impact_cache["ts"] = 0.0

    proposal.reviewed = True
    proposal.approved = action == "approve"
    proposal.reviewed_by = req.get("reviewed_by", "ops")
    proposal.reviewed_at = datetime.now(timezone.utc)
    db.commit()

    return {
        "proposal_id": proposal.id,
        "proposed_class": proposal.proposed_class,
        "action": action,
        "status": "approved" if proposal.approved else "rejected",
        "applied_to": applied_to,
        "matching_rows": matching_rows,
    }


@router.get("/dashboard/proposed-classifications")
def list_proposed_classifications(db: Session = Depends(get_db)):
    """List proposals, each with the number of polls approving it would relabel.

    The queue is a list of *messages*, not of individual failures, so the row
    count is the only thing that tells a reviewer what a decision costs. It is
    reported here rather than discovered afterwards in `applied_to`.
    """
    from db.models import ProposedClassification

    # `quality_passed = false` rows are the negative cache written by
    # `engine.auto_llm` when the quality gate rejects a proposal: their
    # `proposed_class` is the `GATE_REJECTED_MARKER` sentinel and they exist
    # only to stop the same text being re-proposed every cycle. They are not
    # reviewable, so they must not appear here — but NULL rows must, because
    # the 487 pre-June proposals in production predate the column and a
    # `~quality_passed.is_(False)` predicate would drop them all (NULL is not
    # FALSE in SQL).
    from engine.auto_llm import GATE_REJECTED_MARKER

    proposals = (
        db.query(ProposedClassification)
        .filter(
            or_(
                ProposedClassification.quality_passed.is_(None),
                ProposedClassification.quality_passed.is_(True),
            ),
            ProposedClassification.proposed_class != GATE_REJECTED_MARKER,
        )
        .order_by(ProposedClassification.id.desc())
        .limit(50)
        .all()
    )
    counts = _classless_counts(db)
    return [
        {
            "id": p.id,
            "run_id": p.run_id,
            "stage_id": p.stage_id,
            "original_message": p.original_message,
            "proposed_class": p.proposed_class,
            "conditions": p.proposed_conditions,
            "confidence": p.confidence,
            "matching_rows": counts.get((p.stage_id, (p.original_message or "")[:100]), 0),
            "llm_model": p.llm_model,
            "proposed_at": p.proposed_at.isoformat() if p.proposed_at else None,
            "reviewed": p.reviewed,
            "approved": p.approved,
            "reviewed_by": p.reviewed_by,
        }
        for p in proposals
    ]


# ---------------------------------------------------------------------------
# Provisioning recommendations
# ---------------------------------------------------------------------------

_recs_cache: Dict = {"data": None, "ts": 0}

@router.get("/dashboard/provisioning-recommendations")
def dashboard_provisioning_recommendations(db: Session = Depends(get_db)):
    """Generate provisioning recommendations based on current state (display only)."""
    if _recs_cache["data"] and time.time() - _recs_cache["ts"] < 30:
        return _recs_cache["data"]

    from engine.policy import generate_recommendations
    from api.routers.dashboard.deployments import dashboard_summit

    summit_data = dashboard_summit(db)
    labs = summit_data.get("labs", [])

    babylon = _load_latest_babylon()
    pools = babylon.get("pools", {})

    cluster_states = []
    for s in _load_latest_scan():
        cluster_states.append({
            "cluster": s.get("cluster", ""),
            "avg_cpu": s.get("avg_cpu_pct", 0),
            "vms_per_node": s.get("vms_per_node", 0),
            "sandbox_active": s.get("sandbox_active", 0),
        })

    sessions = _fetch_labagator_sessions()

    # Gather evaluation records for rubric context
    eval_records = repository.list_evaluations(db, limit=2000)
    evaluations = [
        {
            "lab_code": getattr(ev, 'lab_code', None) if hasattr(ev, 'lab_code') else ev.get("lab_code"),
            "stage_id": getattr(ev, 'stage_id', None) if hasattr(ev, 'stage_id') else ev.get("stage_id"),
            "outcome": getattr(ev, 'outcome', None) if hasattr(ev, 'outcome') else ev.get("outcome"),
            "failure_class": getattr(ev, 'failure_class', None) if hasattr(ev, 'failure_class') else ev.get("failure_class"),
            "criteria_results": getattr(ev, 'criteria_results', None) if hasattr(ev, 'criteria_results') else ev.get("criteria_results"),
            "evaluated_at": (getattr(ev, 'evaluated_at', None).isoformat() if hasattr(ev, 'evaluated_at') and getattr(ev, 'evaluated_at', None) else None)
                if hasattr(ev, 'evaluated_at') else ev.get("evaluated_at"),
        }
        for ev in eval_records
    ]

    # Gather constraint violations per lab
    from constraints.classifier import classify_constraints
    cv_by_lab: Dict[str, List[Dict]] = {}
    for lab in labs[:50]:
        lc = lab["lab_code"]
        constraints = _load_agnosticv_constraints(lc)
        if constraints:
            violations = classify_constraints(constraints, lab)
            if violations:
                cv_by_lab[lc] = [
                    {"violation_type": v.violation_type, "expected": v.expected, "actual": v.actual,
                     "severity": v.severity, "detail": v.detail}
                    for v in violations
                ]

    result = generate_recommendations(labs, pools, cluster_states, sessions, evaluations=evaluations, constraint_violations=cv_by_lab)

    escalated_clusters = set()
    escalated_failure_classes = set()
    try:
        from db.models import EventLog
        esc_events = (
            db.query(EventLog.cluster_name, EventLog.failure_class)
            .filter(EventLog.priority >= 7)
            .distinct().all()
        )
        for cluster, fc in esc_events:
            if cluster:
                escalated_clusters.add(cluster)
            if fc:
                escalated_failure_classes.add(fc)
    except Exception:
        pass

    lab_clusters = {}
    for lab in labs:
        lc = lab.get("lab_code", "")
        inst_clusters = set()
        for inst in lab.get("instances", []):
            c = inst.get("cluster", "")
            if c:
                inst_clusters.add(c)
        if inst_clusters:
            lab_clusters[lc] = inst_clusters

    for rec in result.get("recommendations", []):
        lab_code = rec.get("lab_code", "")
        rec_clusters = lab_clusters.get(lab_code, set())
        rec["escalated"] = bool(rec_clusters & escalated_clusters)
        if not rec["escalated"] and rec.get("type") == "smoke_test_failing":
            rec["escalated"] = bool(escalated_failure_classes & {"showroom_not_ready", "pods_not_ready", "showroom_pod_down"})

    result["escalated_count"] = sum(1 for r in result.get("recommendations", []) if r.get("escalated"))
    _recs_cache["data"] = result
    _recs_cache["ts"] = time.time()
    return result
