"""Babylon control plane worker — collects Poolboy, Anarchy, and CatalogItem data.

Runs against ocp-us-east-1 where the Babylon control plane lives.
Separate from the per-cluster lab workers — this collects provisioning
and pool state, not namespace-level evidence.

Usage:
  python3 -m cli.babylon_worker --once
  python3 -m cli.babylon_worker --interval 300
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from cli.kubeconfigs import resolve_kubeconfig
from contracts.outcome_contracts import ProvisionOutcome, resolve_provision_outcome

# Contract outcome → failure-class string for WorkshopProvision findings.
# The class strings are part of the taxonomy (failure-classes/workshop-provision.yaml);
# resolution semantics live in contracts/outcome_contracts.py.
WORKSHOP_PROVISION_CLASSES = {
    ProvisionOutcome.FAILED: "workshop_provision_failed",
    ProvisionOutcome.CONTROLLER_LAG: "workshop_provision_controller_lag",
    ProvisionOutcome.STALLED: "workshop_provision_stalled",
}

# Canonical only. The old `kubeconfig` fallback held a revoked token, so a
# missing canonical copy used to leave the control-plane collector pointing at
# dead credentials instead of reporting them missing.
KUBECONFIG = str(resolve_kubeconfig("ocp-us-east-1"))

#: Where babylon scan artifacts land. Overridable so a TEST never writes into the
#: real directory: `tests/test_scan_history_lifecycle.py` called the real
#: `_save_results` with a `{"provisioning": {"total": 5}}` fixture, and because this
#: path was hardcoded it wrote 215 fabricated `babylon-*.json` files into
#: `scan-history/` between Nov 16 and Dec 16 2026. `_load_latest_babylon()` sorts
#: those files by name and takes the newest complete one, so the Provisioning page
#: was reading a five-subject unit-test fixture in preference to real data.
SCAN_HISTORY_DIR = Path(
    os.environ.get(
        "STARGATE_SCAN_HISTORY_DIR",
        str(Path(__file__).parent.parent / "scan-history"),
    )
)


def _oc(args: List[str], timeout: int = 30) -> Optional[str]:
    env = {**os.environ, "KUBECONFIG": KUBECONFIG}
    try:
        r = subprocess.run(["oc"] + args, capture_output=True, text=True, timeout=timeout, env=env)
        if r.returncode == 0:
            return r.stdout
    except Exception:
        pass
    return None


def _oc_json_with_status(args: List[str], timeout: int = 30) -> tuple[Optional[Dict], Dict]:
    """Run an oc JSON query without turning API/RBAC failures into an empty list."""
    env = {**os.environ, "KUBECONFIG": KUBECONFIG}
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        r = subprocess.run(
            ["oc"] + args, capture_output=True, text=True, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return None, {"ok": False, "checked_at": checked_at, "error": "query timed out"}
    except Exception as exc:
        return None, {"ok": False, "checked_at": checked_at, "error": str(exc)[:500]}

    if r.returncode != 0:
        error = (r.stderr or r.stdout or f"oc exited {r.returncode}").strip()
        return None, {"ok": False, "checked_at": checked_at, "error": error[:500]}
    try:
        return json.loads(r.stdout), {"ok": True, "checked_at": checked_at, "error": None}
    except json.JSONDecodeError as exc:
        return None, {"ok": False, "checked_at": checked_at, "error": f"invalid JSON: {exc}"}


def collect_pool_summary() -> Dict:
    """Collect ResourcePool capacity summary."""
    from collectors.poolboy.collect_poolboy import collect_resource_pool

    raw = _oc(["get", "resourcepools", "-n", "poolboy", "-o", "json"])
    if not raw:
        return {"error": "failed to get resourcepools"}

    data = json.loads(raw)
    pools = data.get("items", [])

    total = len(pools)
    exhausted = []
    low = []
    all_pools = []

    for p in pools:
        name = p.get("metadata", {}).get("name", "")
        ev = collect_resource_pool(p)
        obs = ev.observed

        pool_entry = {
            "name": name,
            "available": obs.get("total_handles", 0),
            "ready": obs.get("ready_handles", 0),
            "min": obs.get("min_available", 0),
            "is_summit": "summit-2026" in name,
        }
        all_pools.append(pool_entry)

        if obs.get("pool_exhausted"):
            exhausted.append({"name": name, "min": obs["min_available"]})
        elif obs.get("pool_low"):
            low.append({"name": name, "available": obs["total_handles"], "min": obs["min_available"]})

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total_pools": total,
        "exhausted": exhausted,
        "low": low,
        "all_pools": all_pools,
        "summit_pools": [p for p in all_pools if p["is_summit"]],
        "status": "critical" if exhausted else "warning" if len(low) > 10 else "healthy",
    }


def collect_provision_summary() -> Dict:
    """Collect AnarchySubject provisioning summary, including measured waste.

    Reads JSON, not the table. The table has state and age and nothing else, which
    is the reason the provisioning-waste estimate was a hardcoded 15 for so long:
    the attempt timestamps the number needs were discarded before anyone could
    compute it. `oc get -o json` carries `status.actions` / `status.towerJobs`, and
    the collector turns the failing attempt's start->complete wall clock into
    `avg_wasted_minutes` plus the sample size it was computed over.

    The failure count also now matches the footnote the Provisioning page already
    made: failed-OR-error, which is what `summarize_subjects` counts. Counting only
    `*-failed` under-reported failures that carry `*-error`.
    """
    doc, status = _oc_json_with_status(
        ["get", "anarchysubjects", "-A", "-o", "json"], timeout=120,
    )
    if doc is None:
        return {"error": status.get("error") or "failed to get anarchysubjects"}

    from collectors.babylon.collect_anarchy_state import (
        collect_anarchysubject,
        summarize_subjects,
    )

    items = doc.get("items") or []
    summary = summarize_subjects(items)

    summit = {"total": 0, "started": 0, "failed": 0}
    for subject in items:
        meta = subject.get("metadata") or {}
        governor = str((subject.get("spec") or {}).get("governor") or "")
        name = str(meta.get("name") or "")
        if "summit-2026" not in name and "summit-2026" not in governor:
            continue
        state = collect_anarchysubject(subject).observed.get("current_state", "unknown")
        summit["total"] += 1
        if state == "started":
            summit["started"] += 1
        if "failed" in state or "error" in state:
            summit["failed"] += 1

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total": summary["total_subjects"],
        "started": summary["started"],
        "failed": summary["failed"],
        "by_state": summary["by_state"],
        "failure_rate": summary["failure_rate"],
        "provision_failed": summary["provision_failed"],
        "teardown_failed": summary["teardown_failed"],
        # Measured, and null rather than 0 when no failed subject carried timings:
        # an unmeasurable sample must not look like a free one.
        "avg_wasted_minutes": summary["avg_wasted_minutes"],
        "failed_with_timings": summary["failed_with_timings"],
        "summit_2026": summit,
    }


def collect_catalog_summary() -> Dict:
    """Collect CatalogItem counts and names per namespace."""
    result = {}
    for ns in ["babylon-catalog-event", "babylon-catalog-prod", "babylon-catalog-dev"]:
        raw = _oc(["get", "catalogitems", "-n", ns, "--no-headers"])
        if raw:
            lines = [l for l in raw.strip().split("\n") if l]
            result[ns] = len(lines)
        else:
            result[ns] = 0
    return result


def collect_catalog_items() -> List[Dict]:
    """Collect CatalogItem details from all catalog namespaces."""
    items = []
    for ns in ["babylon-catalog-event", "babylon-catalog-prod", "babylon-catalog-dev"]:
        raw = _oc(["get", "catalogitems", "-n", ns, "-o", "json"])
        if not raw:
            continue
        try:
            data = json.loads(raw)
            for item in data.get("items", []):
                meta = item.get("metadata", {})
                spec = item.get("spec", {})
                items.append({
                    "name": meta.get("name", ""),
                    "namespace": ns,
                    "category": ns.replace("babylon-catalog-", ""),
                    "display_name": spec.get("displayName", meta.get("name", "")),
                    "description": str(spec.get("description", "") or "")[:200],
                    "disabled": spec.get("disabled", False),
                    "provider": spec.get("provider", ""),
                    "labels": meta.get("labels", {}),
                    "created": meta.get("creationTimestamp", ""),
                })
        except (json.JSONDecodeError, KeyError):
            continue
    return items


def _parse_timestamp(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def collect_workshop_provisions() -> Dict:
    """Collect actionable WorkshopProvision state from the Babylon control plane.

    STARGATE_WORKSHOP_PROVISION_NAMESPACES selects the namespaces to query
    (comma-separated), or "-A" for all namespaces. WorkshopProvisions for
    user sandboxes live in per-user namespaces (user-*-redhat-com), so "-A"
    is the correct setting for the RHDP control plane; the legacy default
    covers the catalog namespace only.
    """
    raw_namespaces = os.environ.get(
        "STARGATE_WORKSHOP_PROVISION_NAMESPACES", "babylon-catalog-prod",
    )
    cluster_wide = raw_namespaces.strip() == "-A"
    namespaces = [] if cluster_wide else [
        value.strip() for value in raw_namespaces.split(",") if value.strip()
    ]
    items = []
    namespace_queries = {}
    query_targets = ["-A"] if cluster_wide else namespaces
    for target in query_targets:
        args = ["get", "workshopprovisions"]
        args += ["-A"] if target == "-A" else ["-n", target]
        data, status = _oc_json_with_status(args + ["-o", "json"], timeout=60)
        namespace_queries[target] = status
        if data is not None:
            items.extend(data.get("items", []))
    failed_queries = {
        namespace: status for namespace, status in namespace_queries.items()
        if not status.get("ok", False)
    }
    query = {
        "ok": not failed_queries,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "namespaces": namespace_queries,
        "error": "; ".join(
            f"{namespace}: {status.get('error', 'unknown error')}"
            for namespace, status in failed_queries.items()
        ) or None,
    }
    if failed_queries:
        return {"query": query, "total": None, "findings": []}

    now = datetime.now(timezone.utc)
    # Default 6h with claim-count semantics (below): the RHDP control-plane
    # WorkshopProvision controller writes NO conditions — its status carries
    # resourceClaimCount/failedCount/activeCount — and claims legitimately
    # take hours to appear (the 1-7h queue is normal; the dead ones are
    # 39+ days). The old 1h default was calibrated for a conditions-based
    # controller and flagged the whole fleet (found live Nov 16 2026:
    # 176/179 findings, 120 of them healthy with successful claims).
    stall_hours = int(os.environ.get("STARGATE_WORKSHOP_PROVISION_STALL_HOURS", "6"))
    findings = []
    succeeded = []
    state_counts: Dict[str, int] = {}
    scheduled_ahead_count = 0
    for item in items:
        metadata = item.get("metadata", {})
        spec = item.get("spec", {})
        status = item.get("status", {})
        conditions = status.get("conditions", []) or []
        by_type = {str(c.get("type", "")).lower(): c for c in conditions}
        generation = metadata.get("generation")
        observed_generation = status.get("observedGeneration")
        created_at = _parse_timestamp(metadata.get("creationTimestamp", ""))
        age_hours = round((now - created_at).total_seconds() / 3600, 1) if created_at else None

        failed = next((c for k, c in by_type.items() if "fail" in k and c.get("status") == "True"), None)
        ready = by_type.get("ready")
        progressing = next((c for k, c in by_type.items() if "progress" in k), None)
        last_transition = max(
            (_parse_timestamp(c.get("lastTransitionTime", "")) for c in conditions),
            default=None,
            key=lambda value: value or datetime.min.replace(tzinfo=timezone.utc),
        )
        transition_age = (now - last_transition) if last_transition else None

        # Claim-count semantics for controllers that write no conditions
        # (the RHDP control-plane shape). Used only as the fallback when
        # conditions are absent — conditions stay authoritative when present.
        resource_claims = status.get("resourceClaimCount") or 0
        failed_count = status.get("failedCount") or 0
        active_count = status.get("activeCount") or 0

        # Schedules are declared up front and the object exists before its
        # window opens: `actionSchedule.start` is often days in the future and
        # `count` can be 0 for a cancelled request. Neither means "stalled" —
        # live Nov 16 2026, 51 of 64 remaining findings were future-scheduled
        # workshops, including one "urgent" dead workshop starting Nov 18.
        action_schedule = spec.get("actionSchedule") or {}
        schedule_start = _parse_timestamp(
            action_schedule.get("start") or spec.get("start") or ""
        )
        scheduled_ahead = bool(schedule_start and schedule_start > now)
        declared_count = spec.get("count")
        no_instances_requested = declared_count == 0
        if scheduled_ahead:
            scheduled_ahead_count += 1

        condition = failed or ready or progressing or {}
        if conditions:
            stalled_evidence = bool(
                (ready and ready.get("status") == "False" and transition_age
                 and transition_age >= timedelta(hours=stall_hours))
                or (not ready and age_hours is not None and age_hours >= stall_hours)
            ) and not scheduled_ahead
            failed_evidence = failed is not None
        else:
            # No conditions: failed = the controller's own failure count;
            # stalled = zero resource claims past the threshold (nothing
            # was ever provisioned for this signup); healthy = claims exist.
            # A future schedule or count=0 is neither stalled nor failed.
            failed_evidence = failed_count > 0
            stalled_evidence = bool(
                resource_claims == 0
                and age_hours is not None
                and age_hours >= stall_hours
                and not scheduled_ahead
                and not no_instances_requested
            )
        outcome = resolve_provision_outcome({
            # Findings are only built from successful queries (failed queries
            # return early above), so collection is healthy here.
            "collection_ok": True,
            "workshopprovision_failed_condition": failed_evidence,
            "workshopprovision_ready": (
                ready and ready.get("status") == "True"
            ) if conditions else (active_count > 0 or resource_claims > 0 and not failed_evidence),
            "controller_lag": (
                generation is not None and observed_generation is not None
                and generation > observed_generation
            ),
            "workshopprovision_stalled": stalled_evidence,
        })
        failure_class = WORKSHOP_PROVISION_CLASSES.get(outcome)

        if conditions:
            state = "failed" if failed else "ready" if ready and ready.get("status") == "True" else "pending"
        else:
            state = ("failed" if failed_count > 0
                     else "ready" if active_count > 0 or resource_claims > 0
                     else "pending")
        state_counts[state] = state_counts.get(state, 0) + 1
        labels = metadata.get("labels", {}) or {}
        owner_refs = metadata.get("ownerReferences", []) or []
        if failure_class:
            findings.append({
                "name": metadata.get("name", ""),
                "namespace": metadata.get("namespace", ""),
                "failure_class": failure_class,
                "reason": condition.get("reason", ""),
                "message": str(condition.get("message", ""))[:1000],
                "generation": generation,
                "observed_generation": observed_generation,
                "age_hours": age_hours,
                "scheduled_start": schedule_start.isoformat() if schedule_start else None,
                "declared_count": declared_count,
                "last_transition_time": condition.get("lastTransitionTime", ""),
                "owner": owner_refs[0].get("name", "") if owner_refs else "",
                "catalog_item": labels.get("babylon.gpte.redhat.com/catalogItemName", spec.get("catalogItem", "")),
                "conditions": conditions,
            })
        if state == "ready":
            succeeded.append({
                "name": metadata.get("name", ""),
                "namespace": metadata.get("namespace", ""),
                "owner": owner_refs[0].get("name", "") if owner_refs else "",
                "catalog_item": labels.get("babylon.gpte.redhat.com/catalogItemName", spec.get("catalogItem", "")),
            })

    return {
        "query": query,
        "total": len(items),
        "state_counts": state_counts,
        "finding_count": len(findings),
        "scheduled_ahead_count": scheduled_ahead_count,
        "succeeded": succeeded,
        "stall_threshold_hours": stall_hours,
        "findings": findings,
    }


def collect_workshop_summary() -> Dict:
    """Collect legacy counts plus first-class WorkshopProvision health."""
    result = {"workshops": 0, "multiworkshops": 0}
    for resource, key in (("workshops", "workshops"), ("multiworkshops", "multiworkshops")):
        data, query = _oc_json_with_status(["get", resource, "-A", "-o", "json"])
        result[key] = len(data.get("items", [])) if data is not None else None
        result[f"{key}_query"] = query
    result["workshop_provisions"] = collect_workshop_provisions()
    return result


_SUBJECT_COLUMNS = (
    "NAME:.metadata.name,"
    "NS:.metadata.namespace,"
    "STATE:.spec.vars.current_state,"
    "LASTTS:.status.lastTransitionTime,"
    "CONSOLE:.spec.vars.provision_data.openshift_cluster_console_url,"
    "API:.spec.vars.provision_data.openshift_api_server_url"
)


def _parse_subject_line(line: str) -> Optional[Dict]:
    """Parse a custom-columns line into a subject dict."""
    parts = line.split(None, 5)
    if len(parts) < 3:
        return None
    name = parts[0]
    ns = parts[1] if len(parts) > 1 else ""
    state = parts[2] if len(parts) > 2 else "unknown"
    last_ts = parts[3] if len(parts) > 3 and parts[3] != "<none>" else ""
    console = parts[4] if len(parts) > 4 and parts[4] != "<none>" else ""
    api_url = parts[5] if len(parts) > 5 and parts[5] != "<none>" else ""
    if state == "<none>":
        state = "unknown"
    return {"name": name, "namespace": ns, "state": state, "last_transition": last_ts,
            "console_url": console, "api_url": api_url}


def collect_summit_namespace_mapping() -> Dict[str, List[Dict]]:
    """Map summit labs to their provisioned instances via AnarchySubjects."""
    raw = _oc([
        "get", "anarchysubjects", "-n", "babylon-anarchy-events",
        "--no-headers", "-o", f"custom-columns={_SUBJECT_COLUMNS}",
    ], timeout=60)
    if not raw:
        return {}

    by_lab: Dict[str, List[Dict]] = {}
    for line in raw.strip().split("\n"):
        subj = _parse_subject_line(line)
        if not subj or "summit-2026" not in subj["name"]:
            continue

        name_parts = subj["name"].split(".")
        if len(name_parts) < 2:
            continue
        slug = name_parts[1]
        lb_parts = slug.split("-")
        if lb_parts and lb_parts[0].startswith("lb"):
            lb_code = lb_parts[0].upper()
        elif slug.startswith("ai-"):
            lb_code = slug
        else:
            continue

        if lb_code not in by_lab:
            by_lab[lb_code] = []
        by_lab[lb_code].append({
            "anarchy_name": subj["name"],
            "state": subj["state"],
            "console_url": subj["console_url"],
            "api_url": subj["api_url"],
        })

    return by_lab


def collect_all_instance_mapping() -> Dict[str, Any]:
    """Map ALL labs to their provisioned instances via AnarchySubjects across all namespaces."""
    raw = _oc([
        "get", "anarchysubjects", "-A",
        "--no-headers", "-o", f"custom-columns={_SUBJECT_COLUMNS}",
    ], timeout=90)
    # `_oc` returns `None` for a failed query and `""` for a successful one with
    # no rows. `if not raw` treated both as "no instances", so an expired token or
    # a refused API produced an empty mapping that every dashboard rendered as a
    # fleet with no labs mapped. Store the failure as a collector error block
    # instead: `cycle_errors` names it, `instances_by_lab` degrades to `{}` on
    # purpose, and `/health` reports a failed collector rather than a quiet one.
    if raw is None:
        return {"error": "oc get anarchysubjects failed"}
    if not raw.strip():
        return {}

    by_lab: Dict[str, List[Dict]] = {}
    for line in raw.strip().split("\n"):
        subj = _parse_subject_line(line)
        if not subj:
            continue

        name_parts = subj["name"].split(".")
        if len(name_parts) < 2:
            continue
        prefix = name_parts[0]
        slug = name_parts[1]

        lb_parts = slug.split("-")
        if lb_parts and lb_parts[0].startswith("lb"):
            lb_code = lb_parts[0].upper()
        elif slug.startswith("ai-") or slug.startswith("zt-"):
            lb_code = slug
        else:
            lb_code = slug

        if lb_code not in by_lab:
            by_lab[lb_code] = []
        by_lab[lb_code].append({
            "anarchy_name": subj["name"],
            "namespace": subj["namespace"],
            "state": subj["state"],
            "last_transition": subj.get("last_transition", ""),
            "prefix": prefix,
            "console_url": subj["console_url"],
            "api_url": subj["api_url"],
        })

    return by_lab


def collect_guid_lab_mapping() -> Dict[str, Dict]:
    """Map sandbox GUIDs to catalog item details via ResourceClaims.

    Queries ResourceClaims on the Babylon control plane, then fetches
    the AgnosticV summary for each to get the lab name and repo path.

    Returns {guid: {catalog_item, display_name, agnosticv_path, governor}}
    """
    raw = _oc(["get", "resourceclaims", "-A", "--no-headers"], timeout=60)
    if not raw:
        return {}

    import re

    # Phase 1: parse tabular output for guid → governor mapping
    claims: Dict[str, Dict] = {}  # guid → {ns, name, governor}
    for line in raw.strip().split("\n"):
        parts = line.split()
        if len(parts) < 4:
            continue
        claim_ns = parts[0]
        claim_name = parts[1]
        guid_col = parts[2]
        governor = parts[3]

        m = re.match(r"^guid-([a-z0-9]+(?:-\d+)?)$", guid_col)
        if not m:
            continue
        guid = m.group(1)

        gov_parts = governor.split(".")
        catalog_item = gov_parts[1] if len(gov_parts) >= 2 else governor

        claims[guid] = {
            "catalog_item": catalog_item,
            "governor": governor,
            "claim_ns": claim_ns,
            "claim_name": claim_name,
        }

    # Phase 2: batch fetch AgnosticV summary from a sample of claims
    # Use jsonpath on individual claims (not -A dump which OOMs)
    guid_map: Dict[str, Dict] = {}
    fetched = 0
    for guid, info in claims.items():
        base_guid = guid.split("-")[0] if "-" in guid else guid
        if base_guid in guid_map:
            continue

        entry = {
            "catalog_item": info["catalog_item"],
            "governor": info["governor"],
        }

        # Fetch AgnosticV summary for this claim (lightweight jsonpath)
        if fetched < 200:
            agv = _oc([
                "get", "resourceclaim", info["claim_name"],
                "-n", info["claim_ns"],
                "-o", "jsonpath={.status.summary.agnosticv}",
            ], timeout=5)
            if agv:
                try:
                    import json as _json
                    agv_data = _json.loads(agv)
                    entry["display_name"] = agv_data.get("short_name", "")
                    entry["agnosticv_path"] = agv_data.get("path", "")
                    entry["agnosticv_repo"] = agv_data.get("repo", "")
                except Exception:
                    pass
            fetched += 1

        if not entry.get("display_name"):
            entry["display_name"] = info["catalog_item"].replace("-", " ").title()

        guid_map[base_guid] = entry

    return guid_map


def run_collection() -> Dict:
    """Run full Babylon control plane collection."""
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] Babylon control plane collection starting...")

    results = {}

    print("  Collecting pool capacity...")
    results["pools"] = collect_pool_summary()
    pools = results["pools"]
    print(f"    {pools.get('total_pools', 0)} pools, {len(pools.get('exhausted', []))} exhausted, {len(pools.get('low', []))} low")

    print("  Collecting provisioning state...")
    results["provisioning"] = collect_provision_summary()
    prov = results["provisioning"]
    print(f"    {prov.get('total', 0)} subjects, {prov.get('started', 0)} started, {prov.get('failed', 0)} failed ({prov.get('failure_rate', 0)}%)")
    if prov.get("avg_wasted_minutes") is not None:
        print(
            f"    measured waste: {prov['avg_wasted_minutes']} min/failure over "
            f"{prov.get('failed_with_timings', 0)} of {prov.get('failed', 0)} failures"
        )
    summit = prov.get("summit_2026", {})
    if summit.get("total", 0) > 0:
        print(f"    Summit 2026: {summit['total']} total, {summit['started']} started, {summit['failed']} failed")

    print("  Collecting catalog summary...")
    results["catalog"] = collect_catalog_summary()
    print(f"    Event: {results['catalog'].get('babylon-catalog-event', 0)}, Prod: {results['catalog'].get('babylon-catalog-prod', 0)}")

    print("  Collecting catalog items...")
    results["catalog_items"] = collect_catalog_items()
    print(f"    {len(results['catalog_items'])} catalog items loaded")

    print("  Collecting workshop summary...")
    results["workshops"] = collect_workshop_summary()
    wp = results["workshops"]["workshop_provisions"]
    print(
        f"    Workshops: {results['workshops']['workshops']}, "
        f"MultiWorkshops: {results['workshops']['multiworkshops']}, "
        f"WorkshopProvisions: {wp.get('total')} ({wp.get('finding_count', 0)} findings)"
    )

    # Guid → lab mapping from ResourceClaims (fast tabular query, run early)
    print("  Collecting guid → lab mapping from ResourceClaims...")
    guid_map = collect_guid_lab_mapping()
    results["guid_lab_mapping"] = guid_map
    print(f"    {len(guid_map)} guid → lab mappings")

    # Persist guid→lab mappings to StarGate API (batch)
    api_url = os.environ.get("STARGATE_API_URL", "")
    api_key = os.environ.get("STARGATE_ADMIN_API_KEY", "")
    if guid_map and api_url:
        import urllib.request
        batch = [
            {"lab_code": guid, "ci_name": info.get("display_name", info["catalog_item"]),
             "ci_base": info["catalog_item"], "ci_slug": info.get("governor", ""),
             "agnosticv_path": info.get("agnosticv_path", "")}
            for guid, info in guid_map.items()
        ]
        try:
            payload = json.dumps({"mappings": batch}).encode()
            req = urllib.request.Request(
                f"{api_url}/labs/guid-mapping-batch",
                data=payload,
                headers={"Content-Type": "application/json", "X-API-Key": api_key},
                method="PUT",
            )
            resp = urllib.request.urlopen(req, timeout=30)
            result = json.loads(resp.read())
            print(f"    Persisted {result.get('persisted', 0)} guid mappings to API")
        except Exception as e:
            print(f"    Guid mapping persistence failed: {e}")

    # Save core data + guid mappings immediately (marked incomplete —
    # instance mappings and gap detectors land in the second save)
    _save_results(results, complete=False)

    # Instance mappings (slower — full subject list, runs after priority data is saved)
    print("  Collecting all lab-to-instance mapping...")
    results["instance_mapping"] = collect_all_instance_mapping()
    im = results["instance_mapping"]
    if im.get("error"):
        print(f"    instance mapping failed: {im['error']}")
    else:
        print(f"    {len(im)} labs mapped, {sum(len(v) for v in im.values())} total instances")

    print("  Collecting summit lab-to-namespace mapping...")
    results["summit_mapping"] = collect_summit_namespace_mapping()
    sm = results["summit_mapping"]
    print(f"    {len(sm)} summit labs, {sum(len(v) for v in sm.values())} summit instances")

    # Labagator (external HTTP — may be slow/unreachable)
    print("  Collecting Labagator data...")
    try:
        from collectors.labagator.collect_labagator import summarize_labs
        results["labagator"] = summarize_labs()
        lg = results["labagator"]
        print(f"    {lg.get('total_labs', 0)} labs, {lg.get('total_sessions', 0)} sessions")
    except Exception as e:
        results["labagator"] = {"error": str(e)}
        print(f"    Labagator error: {e}")

    # Demolition (external HTTP — may be slow/unreachable)
    print("  Collecting Demolition data...")
    try:
        from collectors.demolition.collect_demolition import summarize_sessions, find_tracked_sessions
        results["demolition"] = summarize_sessions()
        event_prefix = os.environ.get("STARGATE_EVENT_PREFIX", "")
        results["demolition_tracked"] = find_tracked_sessions(prefix=event_prefix)
        results["demolition_summit"] = results["demolition_tracked"]
        demo = results["demolition"]
        print(f"    {demo.get('total_sessions', 0)} sessions, {demo.get('overall_pass_rate', 0)}% pass rate")
    except Exception as e:
        results["demolition"] = {"error": str(e)}
        print(f"    Demolition error: {e}")

    # Monitoring gap detectors — stuck teardowns + resource leaks. These
    # observe the Babylon control plane (AnarchySubjects live in the sharded
    # babylon-anarchy-* namespaces there), NOT the executor's stargate-test
    # scope: default to the worker's control-plane kubeconfig, overridable.
    gap_kubeconfig = os.environ.get("STARGATE_GAP_KUBECONFIG", KUBECONFIG)
    print("  Detecting stuck teardowns...")
    try:
        from collectors.cleanup.collect_stuck_teardowns import detect_stuck_teardowns
        results["stuck_teardowns"] = detect_stuck_teardowns(kubeconfig=gap_kubeconfig)
        st = results["stuck_teardowns"]
        print(f"    {st.get('stuck_count', 0)} stuck (threshold {st.get('threshold_hours', 2)}h)")
    except Exception as e:
        results["stuck_teardowns"] = {"error": str(e)}
        print(f"    Stuck teardown detection failed: {e}")

    # Namespace → lab code placements. Evaluations are keyed by namespace and
    # reclamation records by lab code; the AnarchySubject is the only place the
    # two identifiers appear together, and it is deleted at teardown. Record
    # the pair every cycle so a reclaim can still be resolved after the subject
    # is gone (db.repository.reclamation_state_for).
    print("  Recording lab placements...")
    try:
        from collectors.babylon.collect_placement_identity import collect_placements
        results["lab_placements"] = collect_placements(kubeconfig=gap_kubeconfig)
        pl = results["lab_placements"]
        if pl.get("error"):
            print(f"    Placement collection failed: {pl['error']}")
        else:
            print(
                f"    {pl.get('pairs_observed', 0)} namespace→lab-code pairs "
                f"from {pl.get('subjects_scanned', 0)} subjects"
            )
    except Exception as e:
        results["lab_placements"] = {"error": str(e)}
        print(f"    Placement collection failed: {e}")

    print("  Detecting resource leaks...")
    try:
        from collectors.cleanup.collect_leaks import detect_resource_leaks
        results["resource_leaks"] = detect_resource_leaks(kubeconfig=gap_kubeconfig)
        rl = results["resource_leaks"]
        print(f"    {rl.get('orphaned_count', 0)} orphaned PVs ({rl.get('orphaned_capacity_gi', 0)} Gi)")
    except Exception as e:
        results["resource_leaks"] = {"error": str(e)}
        print(f"    Resource leak detection failed: {e}")

    print("  Checking operator health...")
    try:
        from collectors.cleanup.collect_operator_health import detect_operator_issues
        results["operator_health"] = detect_operator_issues(kubeconfig=gap_kubeconfig)
        oh = results["operator_health"]
        print(f"    {oh.get('unhealthy_count', 0)} unhealthy operator pods across {len(oh.get('namespaces_checked', []))} namespaces")
    except Exception as e:
        results["operator_health"] = {"error": str(e)}
        print(f"    Operator health check failed: {e}")

    # Save again with Labagator/Demolition/monitoring gap data
    _save_results(results)
    return results


def _save_results(results: Dict, complete: bool = True):
    """Save collection results to scan-history files and database.

    complete=False marks a mid-cycle snapshot (core data saved early for
    freshness; instance mappings and gap detectors land in the second
    save). Readers prefer the latest COMPLETE snapshot so the
    provisioning page never renders from a half-collected cycle.
    """
    results["_cycle_complete"] = complete
    # Save to history
    history_dir = SCAN_HISTORY_DIR
    history_dir.mkdir(parents=True, exist_ok=True)
    ts_file = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    (history_dir / f"babylon-{ts_file}.json").write_text(json.dumps(results, indent=2))

    # Persist to database (extracted + logged: this path sat silently
    # dead in production — scan_snapshots empty, no DB URL on the
    # deployment, `except: pass` hiding it. Found Nov 12 2026.)
    _persist_babylon_snapshots(results)

    # Persist AAP metrics if collected (logged, never silent)
    try:
        from collectors.aap.collect_aap import collect_aap_jobs
        aap = collect_aap_jobs()
        if aap and aap.get("summary", {}).get("total_jobs", 0) > 0:
            from db.database import get_db as _gdb
            from db import repository as _repo
            _db = next(_gdb())
            _repo.save_aap_metrics(_db, aap)
            _db.close()
        else:
            # Storing a row of zeroes would read as a quiet fleet, so the skip
            # is correct — but it used to be silent, and on 2026-08-11 that
            # silence became a four-month-old table that nobody noticed until
            # someone tried to query AAP failure history. Name the reason.
            statuses = (aap or {}).get("collection_status") or []
            reason = ", ".join(
                "{0}={1}".format(s.get("controller"), s.get("status"))
                for s in statuses
            ) or "no controller inventory and no event-controller environment"
            logging.getLogger("stargate.babylon").warning(
                "AAP metrics not persisted (collection reported no jobs): %s", reason)
    except Exception as exc:
        logging.getLogger("stargate.babylon").warning(
            "AAP metrics persist failed: %s", exc)

    print(f"  Saved to scan-history/babylon-{ts_file}.json")


def _persist_babylon_snapshots(results) -> bool:
    """Persist babylon scan + provisioning snapshots to the database.

    Returns True on success. Failures LOG at warning level and return
    False — never raise, never pass silently (the silent variant kept
    scan_snapshots empty in production until Nov 12 2026).
    """
    db = None
    try:
        from db.database import get_db
        from db import repository
        db = next(get_db())
        repository.save_scan_snapshot(db, "babylon_scan", results)
        if results.get("provisioning"):
            repository.save_provisioning_snapshot(db, results["provisioning"])
        placements = results.get("lab_placements") or {}
        if placements.get("pairs"):
            stats = repository.upsert_lab_placements(db, placements["pairs"])
            logging.getLogger("stargate.babylon").info(
                "lab placements: %s inserted, %s refreshed, %s rebound",
                stats["inserted"], stats["refreshed"], stats["rebound"],
            )
        return True
    except Exception as exc:
        logging.getLogger("stargate.babylon").warning(
            "babylon snapshot persist failed: %s", exc)
        return False
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


def main():
    import argparse
    parser = argparse.ArgumentParser(prog="babylon-worker")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()

    if not os.path.exists(KUBECONFIG):
        print("No kubeconfig for ocp-us-east-1", file=sys.stderr)
        return 1

    if args.once:
        results = run_collection()
        print(json.dumps(results, indent=2))
        return 0

    print(f"Babylon worker running every {args.interval}s")
    while True:
        run_collection()
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main() or 0)
