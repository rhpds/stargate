"""Automatic LLM analysis — classifies new failures and generates remediation on each scan cycle.

Called from the MV refresh loop. Only processes failures that don't already
have a ProposedClassification. Sequential calls to avoid overwhelming the LLM endpoint.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

import re as _re

from engine.llm_json import parse_llm_json

logger = logging.getLogger("stargate.auto_llm")

MAX_CALLS_PER_CYCLE = 20
THROTTLE_SECONDS = 0.5

#: `proposed_class` sentinel for a row that exists only to remember that the
#: quality gate rejected a proposal for one `(stage_id, message[:100])` group.
#:
#: Measured on 2026-12-18, 100 minutes into revision 24: 50 consecutive cycles
#: logged `classified 0, errors 1, from 1 candidates`, and 100 gate rejections
#: all named `hwjlh/unclassified, outcome=red, red_dimensions=['edd']`. A
#: rejection returned `None` before the INSERT, so `already_classified_messages`
#: never learned the text and `_uncovered_groups` offered the same group every
#: ~2 minutes forever — one LLM call per cycle, no convergence.
#:
#: The row is a negative cache, not a proposal. It is excluded from the review
#: list and cannot be approved (both in
#: `api/routers/dashboard/classification.py`), so a reviewer never sees it, but
#: the group stops being retried.
GATE_REJECTED_MARKER = "__gate_rejected__"


def _sanitize_for_prompt(value: str, max_length: int = 500) -> str:
    """Strip control characters and truncate user data for safe LLM prompt inclusion."""
    if not value:
        return ""
    cleaned = _re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', str(value))
    return cleaned[:max_length]

_enabled = os.environ.get("STARGATE_AUTO_LLM", "true").lower() != "false"


def is_enabled() -> bool:
    return _enabled


def set_enabled(enabled: bool):
    global _enabled
    _enabled = enabled
    logger.info(f"Auto-LLM {'enabled' if enabled else 'disabled'}")


def _uncovered_groups(db: Session):
    """Unclassified failures grouped by the key the dedup actually uses.

    The previous query took the newest 60 unclassified rows and skipped any
    whose text already had a proposal. Once those texts were covered it went
    quiet for good: production sat at 2,068 unclassified failures across 344
    distinct texts, every one of them already proposed, and the loop returned
    "all failures already classified" every cycle forever.

    Grouping first fixes that in two ways. New texts are found wherever they
    are in the table rather than only among the newest rows, and ordering by
    group size means one review decision moves the most rows.

    Groups that already have a proposal (including the gate-rejected
    negative-cache rows) are excluded in SQL, and there is no LIMIT: the
    measured defect (rev 25, 2026-12-18) was a LIMIT of
    MAX_CALLS_PER_CYCLE * 10 = 200 applied *before* the already-proposed
    filter ran Python-side, so with 3,323 candidate groups the 3,320 outside
    the top-200 by count were unreachable forever — the same covered groups
    were re-offered every cycle and the loop never converged. Filtering in
    SQL makes every uncovered group reachable; the caller still caps work
    per cycle at MAX_CALLS_PER_CYCLE, and each classified/rejected group
    drops out of this query on the next cycle.
    """
    from sqlalchemy import func as _sql_func
    from db.models import EvaluationRecord, ProposedClassification

    # trim-then-substr mirrors the Python-side key `(msg or "").strip()[:100]`
    msg = _sql_func.substr(_sql_func.trim(_sql_func.coalesce(EvaluationRecord.message, "")), 1, 100)
    n = _sql_func.count()
    proposed_msg = _sql_func.substr(
        _sql_func.trim(_sql_func.coalesce(ProposedClassification.original_message, "")), 1, 100
    )
    not_proposed = ~db.query(ProposedClassification.id).filter(
        ProposedClassification.stage_id == EvaluationRecord.stage_id,
        proposed_msg == msg,
    ).exists()
    return (
        db.query(
            EvaluationRecord.stage_id,
            msg.label("msg"),
            n.label("n"),
            _sql_func.min(EvaluationRecord.id).label("sample_id"),
        )
        .filter(
            EvaluationRecord.outcome == "fail",
            (EvaluationRecord.failure_class.is_(None)) | (EvaluationRecord.failure_class == "unclassified"),
            not_proposed,
        )
        .group_by(EvaluationRecord.stage_id, msg)
        .order_by(n.desc())
        .all()
    )


def run_auto_analysis(db: Session) -> Dict:
    """Find unclassified failures and auto-classify them via LLM.

    Returns summary of what was processed.
    """
    if not _enabled:
        return {"classified": 0, "errors": 0, "rejected": 0, "skipped": "auto-llm disabled"}

    from db.models import EvaluationRecord, ProposedClassification
    from db import repository

    already_classified_runs = set()
    already_classified_messages = set()
    existing = db.query(
        ProposedClassification.run_id,
        ProposedClassification.stage_id,
        ProposedClassification.original_message,
    ).all()
    for run_id, stage_id, msg in existing:
        already_classified_runs.add((run_id, stage_id))
        if msg:
            already_classified_messages.add((stage_id, msg.strip()[:100]))

    unclassified_groups = _uncovered_groups(db)
    if not unclassified_groups:
        return {"classified": 0, "errors": 0, "rejected": 0, "skipped": "all failures already classified"}

    to_classify = []
    for stage_id, msg, _count, sample_id in unclassified_groups:
        if (stage_id, (msg or "").strip()[:100]) in already_classified_messages:
            continue
        ev = db.query(EvaluationRecord).filter(EvaluationRecord.id == sample_id).first()
        if ev is None or (ev.run_id, ev.stage_id) in already_classified_runs:
            continue
        to_classify.append(ev)
        if len(to_classify) >= MAX_CALLS_PER_CYCLE:
            break

    if not to_classify:
        return {"classified": 0, "errors": 0, "rejected": 0, "skipped": "all failures already classified"}

    classified = 0
    errors = 0
    rejected = 0

    for ev in to_classify:
        try:
            result = _classify_failure(db, ev)
            if result and result.get("rejected"):
                # A gate rejection now leaves a negative-cache row, so it is
                # neither a classification nor an error. Counting it as an
                # error is what made 50 cycles read "errors 1" with no cause.
                rejected += 1
            elif result:
                classified += 1
            else:
                errors += 1
        except Exception as e:
            logger.warning(f"Auto-classify failed for {ev.run_id}/{ev.stage_id}: {e}")
            errors += 1
        time.sleep(THROTTLE_SECONDS)

    if classified > 0:
        try:
            from api.contracts import record_source_fetch
            record_source_fetch("llm")
        except Exception:
            pass
    logger.info(f"Auto-LLM: classified {classified}, rejected {rejected}, "
                f"errors {errors}, from {len(to_classify)} candidates")
    return {"classified": classified, "errors": errors, "rejected": rejected,
            "candidates": len(to_classify)}


def _classify_failure(db: Session, ev) -> Optional[Dict]:
    """Classify a single failure evaluation via LLM."""
    from db.models import ProposedClassification
    from db import repository
    from api.llm import call_llm, load_prompt, LLM_MODEL

    evidence_parts = [f"""## Failure Details
<user-data>
- Stage: {_sanitize_for_prompt(str(ev.stage_id), 100)}
- Message: {_sanitize_for_prompt(ev.message or 'unknown')}
- Cluster: {_sanitize_for_prompt(ev.cluster_name or 'unknown', 100)}
- Lab/Namespace: {_sanitize_for_prompt(ev.lab_code or 'unknown', 100)}
- Current classification: {_sanitize_for_prompt(ev.failure_class or 'unclassified', 100)}
</user-data>"""]

    if ev.criteria_results:
        criteria_json = json.dumps(ev.criteria_results, indent=2)[:2000]
        evidence_parts.append(f"## Criteria Results\n<user-data>\n{criteria_json}\n</user-data>")

    similar = repository.get_similar_classifications(
        db, ev.message or "", limit=5
    )
    if similar:
        sim_lines = ["## Similar Past Classifications"]
        for s in similar:
            status = "APPROVED" if s["approved"] else "REJECTED" if s["approved"] is False else "pending"
            sim_lines.append(
                f"- \"{_sanitize_for_prompt(s['original_message'], 200)}\" → {s['proposed_class']} "
                f"(confidence {s['confidence']}, {status}, match {s['match_score']:.0%})"
            )
        evidence_parts.append("\n".join(sim_lines))

    if ev.lab_code:
        lab_freq = repository.get_failure_class_frequency(db, lab_code=ev.lab_code, limit=50)
        if lab_freq:
            freq_lines = [f"## Lab {ev.lab_code} Failure History"]
            for fc, ct in sorted(lab_freq.items(), key=lambda x: -x[1])[:8]:
                freq_lines.append(f"- {fc}: {ct} occurrences")
            evidence_parts.append("\n".join(freq_lines))

    # AAP provisioning context
    try:
        from collectors.aap.collect_aap import collect_aap_jobs
        aap = collect_aap_jobs()
        lab_aap = aap.get("by_lab", {})
        # Check if any lab matching this namespace has AAP failures
        for lab_code, info in lab_aap.items():
            if ev.lab_code and lab_code.lower() in ev.lab_code.lower():
                evidence_parts.append(f"## AAP Provisioning Data\n- {info['total']} AAP job failures for {lab_code}\n- Top error: {info.get('top_error', 'unknown')}")
                break
    except Exception:
        pass

    # Pool state context
    try:
        from api.routers._shared import _load_latest_babylon
        babylon = _load_latest_babylon()
        if babylon and ev.lab_code:
            pools = babylon.get("pools", {})
            for pname, pdata in pools.items():
                if isinstance(pdata, dict) and ev.lab_code.lower() in pname.lower():
                    evidence_parts.append(f"## Pool State\n- Pool: {pname}\n- Available: {pdata.get('available', '?')}\n- Ready: {pdata.get('ready', '?')}\n- Min required: {pdata.get('min_available', '?')}")
                    break
    except Exception:
        pass

    # Cluster CPU context
    try:
        from api.routers._shared import _load_latest_scan
        scans = _load_latest_scan()
        if scans and ev.cluster_name:
            for s in scans:
                if s.get("cluster") == ev.cluster_name:
                    evidence_parts.append(f"## Cluster Utilization\n- CPU: {s.get('avg_cpu_pct', '?')}%\n- VMs: {s.get('total_vms', '?')}\n- VMs/node: {s.get('vms_per_node', '?')}\n- Health: {s.get('health_rate', '?')}%")
                    break
    except Exception:
        pass

    # Known classes from the taxonomy — the same list the qualification
    # flywheel measured (91.7% for the deployed model). The previous
    # hardcoded sandbox list drifts from the taxonomy and starves the
    # classifier of most known classes.
    try:
        from engine.failure_class_loader import get_all_classes
        class_names = sorted(c["name"] for c in get_all_classes())
        evidence_parts.append(
            "## Known Failure Classes\n- " + ", ".join(class_names)
        )
    except Exception:
        evidence_parts.append("""## Known Failure Classes
- pods_not_ready, pods_crashlooping, deployment_missing, route_missing
- service_missing, service_has_no_endpoints, namespace_missing
- datavolume_missing, datavolume_not_ready, datavolume_failed
- vmi_not_running, vm_missing, guest_agent_not_connected
- showroom_not_reachable, showroom_not_ready, showroom_pod_down
- health_check_failed, cluster_unreachable, cluster_overloaded, provision_failed""")

    evidence = "\n\n".join(evidence_parts)

    _classify_prompt = load_prompt("classify")
    # Render the prompt's task/format template — the output contract the
    # qualification flywheel measured. Sending evidence alone (the previous
    # behavior) left the model to invent its own JSON schema, which failed
    # the quality gate on every call (observed 2026-10-29: "classified 0,
    # errors 20" with responses shaped as {"failure_classification": ...}).
    user_content = (
        _classify_prompt.get("user_template", "{evidence}").replace("{evidence}", evidence)
    )
    llm_result = call_llm(
        endpoint="classify",
        messages=[
            {"role": "system", "content": _classify_prompt.get("system", "You are a failure classification expert for OpenShift lab environments. Respond with valid JSON only.")},
            {"role": "user", "content": user_content},
        ],
        max_tokens=_classify_prompt.get("max_tokens", 500),
        temperature=_classify_prompt.get("temperature", 0.1),
        timeout=30,
        context={"lab_code": ev.lab_code, "cluster_name": ev.cluster_name, "failure_class": ev.failure_class},
        db=db,
        prompt_version=_classify_prompt.get("version"),
    )

    if not llm_result["success"]:
        logger.warning(f"LLM classify failed: {llm_result.get('error')}")
        return None

    # Quality gate — evaluate response across TDD/EDD/CDD/BDD dimensions.
    # The evidence dict mirrors the evaluator's designed shape (short
    # citation keys + stage/message); the production-shaped keys alone made
    # the citation checks unverifiable.
    from engine.llm_quality_gate import check_response_quality
    quality_passed, quality_result = check_response_quality(
        prompt_type="classify",
        response=llm_result["content"],
        evidence={
            "raw": evidence,
            "stage_id": str(ev.stage_id),
            "message": ev.message or "",
            "lab_code": ev.lab_code,
            "cluster_name": ev.cluster_name,
            "failure_class": ev.failure_class,
        },
        metadata={"lab_code": ev.lab_code, "cluster_name": ev.cluster_name},
    )
    quality_outcome = quality_result.overall_outcome.value if quality_result else None
    # mode="json": the result carries a timestamp datetime, and the plain
    # model_dump() left it unserializable — every quality-passing classify
    # crashed the proposal INSERT with "Object of type datetime is not JSON
    # serializable" (the reason no proposal had persisted since June 2).
    quality_details = quality_result.model_dump(mode="json") if quality_result else None

    if quality_passed is False:
        logger.warning("LLM quality gate REJECTED for %s/%s: outcome=%s",
                        ev.lab_code, ev.failure_class, quality_outcome)
        # Persist the rejection so the group is not offered again. This row is
        # a negative cache, not a proposal: its class is the sentinel, it is
        # hidden from the review queue, and approval of it is refused. Writing
        # nothing here is what made `_uncovered_groups` re-propose the same
        # text every cycle.
        rejected = ProposedClassification(
            run_id=ev.run_id,
            stage_id=ev.stage_id,
            original_message=ev.message,
            proposed_class=GATE_REJECTED_MARKER,
            proposed_conditions=[],
            confidence=0.0,
            llm_model=LLM_MODEL,
            proposed_at=datetime.now(timezone.utc),
            llm_metric_id=llm_result.get("metric_id"),
            quality_outcome=quality_outcome,
            quality_passed=False,
            quality_details=quality_details,
        )
        db.add(rejected)
        db.commit()
        return {"rejected": True, "quality": quality_outcome}
    if quality_passed is None:
        # The evaluator did not measure (crash, missing rubric). Fail open on
        # availability, but persist the null — a `true` here would be a pass
        # rate that was never measured.
        logger.warning("LLM quality gate DID NOT MEASURE for %s/%s; "
                        "persisting proposal with quality_passed=NULL",
                        ev.lab_code, ev.failure_class)

    proposed_class = ev.failure_class or "unknown"
    conditions = []
    confidence = 0.0
    parsed = parse_llm_json(llm_result["content"])
    if parsed:
        candidate = parsed.get("proposed_class")
        if isinstance(candidate, str) and _re.match(r"^[a-z][a-z0-9_]*$", candidate.strip()):
            proposed_class = candidate.strip()
        raw_conditions = parsed.get("conditions")
        if isinstance(raw_conditions, list):
            conditions = raw_conditions
        raw_confidence = parsed.get("confidence")
        if isinstance(raw_confidence, (int, float)) and not isinstance(raw_confidence, bool):
            confidence = float(raw_confidence)

    proposal = ProposedClassification(
        run_id=ev.run_id,
        stage_id=ev.stage_id,
        original_message=ev.message,
        proposed_class=proposed_class,
        proposed_conditions=conditions,
        confidence=confidence,
        llm_model=LLM_MODEL,
        proposed_at=datetime.now(timezone.utc),
        llm_metric_id=llm_result.get("metric_id"),
        quality_outcome=quality_outcome,
        quality_passed=quality_passed,
        quality_details=quality_details,
    )
    db.add(proposal)
    db.commit()

    return {"proposed_class": proposed_class, "confidence": confidence, "quality": quality_outcome}
