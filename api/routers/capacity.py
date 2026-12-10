"""Provisioning intelligence API — cluster capacity, placement scoring, and forecasting.

Called by Launchpad to decide WHERE and WHEN to provision workloads.
All data sourced from existing scanner cache, Babylon pool data, and evaluation history.
"""

import json
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from db.database import get_db
from api.schemas import EventForecastResponse, ResourceForecastResponse
from api.routers._shared import (
    _load_latest_scan,
    _load_latest_babylon,
    _scan_to_worker_format,
    require_admin,
)

router = APIRouter(prefix="/api/v1")


@router.get("/clusters/capacity")
def cluster_capacity():
    """Per-cluster capacity data for placement decisions.

    Returns CPU utilization, VM density, sandbox health, and pool availability
    for each scanned cluster. Launchpad uses this to choose the best cluster
    for a new lab session.
    """
    scans = _load_latest_scan()
    babylon = _load_latest_babylon()
    pools = babylon.get("pools", {})
    all_pools = pools.get("all_pools", pools.get("summit_pools", []))

    clusters = []
    for s in scans:
        name = s.get("cluster", "")
        avg_cpu = s.get("avg_cpu_pct", 0) or 0
        vms_per_node = s.get("vms_per_node", 0) or 0
        sandbox_active = s.get("sandbox_active", 0) or 0
        sandbox_failing = s.get("sandbox_failing", 0) or 0
        health_rate = s.get("health_rate", 0) or 0

        cluster_pools = [p for p in all_pools if name in p.get("name", "")]
        pool_available = sum(p.get("available", 0) for p in cluster_pools)
        pool_total = sum(p.get("min", 0) for p in cluster_pools)

        score = _compute_placement_score(
            avg_cpu=avg_cpu,
            vms_per_node=vms_per_node,
            health_rate=health_rate,
            pool_available=pool_available,
            sandbox_active=sandbox_active,
        )

        clusters.append({
            "cluster": name,
            "score": score,
            "cpu_pct": avg_cpu,
            "vms_per_node": vms_per_node,
            "sandbox_active": sandbox_active,
            "sandbox_failing": sandbox_failing,
            "health_rate": health_rate,
            "pool_available": pool_available,
            "pool_total": pool_total,
            "status": s.get("status", "unknown"),
            "hot_nodes": s.get("hot_nodes", 0),
        })

    clusters.sort(key=lambda c: -c["score"])
    return {"clusters": clusters, "total": len(clusters)}


@router.get("/clusters/{name}/score")
def cluster_score(name: str):
    """Detailed placement suitability score for a specific cluster."""
    scans = _load_latest_scan()
    cluster_scan = next((s for s in scans if s.get("cluster") == name), None)
    if not cluster_scan:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=f"Cluster '{name}' not found in scanner data")

    avg_cpu = cluster_scan.get("avg_cpu_pct", 0) or 0
    vms_per_node = cluster_scan.get("vms_per_node", 0) or 0
    health_rate = cluster_scan.get("health_rate", 0) or 0
    sandbox_active = cluster_scan.get("sandbox_active", 0) or 0

    babylon = _load_latest_babylon()
    all_pools = babylon.get("pools", {}).get("all_pools", babylon.get("pools", {}).get("summit_pools", []))
    cluster_pools = [p for p in all_pools if name in p.get("name", "")]
    pool_available = sum(p.get("available", 0) for p in cluster_pools)

    score = _compute_placement_score(
        avg_cpu=avg_cpu,
        vms_per_node=vms_per_node,
        health_rate=health_rate,
        pool_available=pool_available,
        sandbox_active=sandbox_active,
    )

    return {
        "cluster": name,
        "score": score,
        "breakdown": {
            "cpu_score": max(0, 100 - avg_cpu),
            "density_score": max(0, 100 - vms_per_node),
            "health_score": health_rate,
            "capacity_score": min(pool_available * 10, 100),
        },
        "raw": {
            "cpu_pct": avg_cpu,
            "vms_per_node": vms_per_node,
            "health_rate": health_rate,
            "pool_available": pool_available,
            "sandbox_active": sandbox_active,
            "hot_nodes": cluster_scan.get("hot_nodes", 0),
            "status": cluster_scan.get("status", "unknown"),
        },
    }


@router.get("/pools/availability")
def pool_availability():
    """Pool handle availability across all clusters."""
    babylon = _load_latest_babylon()
    pools_data = babylon.get("pools", {})
    all_pools = pools_data.get("all_pools", pools_data.get("summit_pools", []))
    exhausted = pools_data.get("exhausted", [])
    low = pools_data.get("low", [])

    exhausted_names = {p.get("name") for p in exhausted if isinstance(p, dict)}
    low_names = {p.get("name") for p in low if isinstance(p, dict)}

    result = []
    for p in all_pools:
        name = p.get("name", "")
        available = p.get("available", 0)
        ready = p.get("ready", 0)
        min_req = p.get("min", 0)

        if name in exhausted_names:
            status = "exhausted"
        elif name in low_names:
            status = "low"
        else:
            status = "healthy"

        result.append({
            "name": name,
            "available": available,
            "ready": ready,
            "min": min_req,
            "status": status,
        })

    total_available = sum(p["available"] for p in result)
    total_exhausted = sum(1 for p in result if p["status"] == "exhausted")

    return {
        "pools": result,
        "total_pools": len(result),
        "total_available": total_available,
        "total_exhausted": total_exhausted,
        "platform_status": pools_data.get("status", "unknown"),
    }


@router.get("/forecast")
def capacity_forecast(hours: int = Query(default=7, le=48)):
    """Capacity forecast for the next N hours based on cluster utilization trends."""
    scans = _load_latest_scan()
    babylon = _load_latest_babylon()
    all_pools = babylon.get("pools", {}).get("all_pools", babylon.get("pools", {}).get("summit_pools", []))

    total_pool_available = sum(p.get("available", 0) for p in all_pools)

    cluster_projections = []
    for s in scans:
        r = _scan_to_worker_format(s)
        n = r["nodes"]
        p = r["pods"]
        avg_cpu = n.get("avg_cpu", 0)

        cluster_projections.append({
            "cluster": r["cluster"],
            "current_cpu": avg_cpu,
            "current_vms": p.get("total_vms", 0),
            "current_sandboxes": p.get("sandbox_active", 0),
            "capacity_warning": avg_cpu > 60 or p.get("vms_per_node", 0) > 80,
        })

    return {
        "pools_available": total_pool_available,
        "cluster_projections": cluster_projections,
        "risk": "high" if total_pool_available < 5 else "medium" if total_pool_available < 20 else "low",
    }


@router.get("/health/summary")
def health_summary():
    """Quick per-cluster health check for placement gating.

    Returns a simple pass/fail/warn per cluster that Launchpad can use
    to gate provisioning decisions.
    """
    scans = _load_latest_scan()
    clusters = {}
    for s in scans:
        name = s.get("cluster", "")
        clusters[name] = {
            "status": s.get("status", "unknown"),
            "healthy": s.get("status") == "healthy",
            "cpu_pct": s.get("avg_cpu_pct", 0),
            "health_rate": s.get("health_rate", 0),
            "sandbox_failing": s.get("sandbox_failing", 0),
        }

    healthy_count = sum(1 for c in clusters.values() if c["healthy"])
    return {
        "clusters": clusters,
        "total": len(clusters),
        "healthy": healthy_count,
        "degraded": len(clusters) - healthy_count,
        "platform_healthy": healthy_count >= len(clusters) * 0.7,
    }


def _compute_placement_score(
    avg_cpu: float,
    vms_per_node: float,
    health_rate: float,
    pool_available: int,
    sandbox_active: int,
) -> float:
    """Compute a 0-100 placement suitability score.

    Higher = more suitable for new workloads.
    Weights: CPU(30%) + density(20%) + health(30%) + capacity(20%)
    """
    cpu_score = max(0, 100 - avg_cpu)
    density_score = max(0, 100 - vms_per_node)
    health_score = health_rate
    capacity_score = min(pool_available * 10, 100)

    return round(
        cpu_score * 0.30 +
        density_score * 0.20 +
        health_score * 0.30 +
        capacity_score * 0.20,
        1,
    )


# --- Advisory resource forecast (capacity-forecast/v1) ---------------------
#
# The forecaster's advisory surface: Labagator sessions x resource profiles
# -> project_resource_demand -> the capacity-forecast/v1 contract. Supply
# evidence joins as observed peak VM density x current compute nodes; when no
# scan history exists it is unobserved (None), hours resolve INDETERMINATE,
# and the risk rubric cannot report green. Promotion beyond advisory authority
# is earned through the retrospective gate (docs/intelligence/capacity-forecaster-plan.md).

_PROFILE_CACHE: dict = {"profiles": None, "ts": 0.0}
_PROFILE_TTL_SECONDS = 1800.0


def _resolve_agnosticv_dir():
    import os
    from pathlib import Path
    configured = os.environ.get("STARGATE_AGNOSTICV_DIR", "")
    if configured and Path(configured).is_dir():
        return Path(configured)
    for candidate in (
        Path(__file__).resolve().parent.parent.parent / "agnosticv",
        Path.home() / "agnosticv",
    ):
        if candidate.is_dir():
            return candidate
    return None


def _resource_profiles() -> dict:
    """All-catalog resource profiles, TTL-cached (10 min). Empty when no
    AgnosticV checkout is resolvable — the forecast stays honest about
    fallback coverage rather than erroring."""
    if _PROFILE_CACHE["profiles"] is not None \
            and time.time() - _PROFILE_CACHE["ts"] < _PROFILE_TTL_SECONDS:
        return _PROFILE_CACHE["profiles"]

    profiles: Dict = {}
    agnosticv_dir = _resolve_agnosticv_dir()
    if agnosticv_dir is not None:
        try:
            from constraints.agnosticv_loader import load_all_constraints
            from engine.resource_profiles import build_resource_profiles
            profiles = build_resource_profiles(load_all_constraints(agnosticv_dir))
        except Exception:
            profiles = {}

    _PROFILE_CACHE["profiles"] = profiles
    _PROFILE_CACHE["ts"] = time.time()
    return profiles


def _lab_code_resolution() -> dict:
    """Map Labagator lab_codes (room codes like RHSC-H01) to AgnosticV
    catalog item names via the labs endpoint. Found live Nov 15 2026:
    0/19 sessions mapped because the lab_codes are room identifiers,
    not catalog items — the join was never built. Two resolution paths:
    ci_name (preferred) and agnosticv_url (fallback), both stripped of
    channel suffixes and org prefixes to match profile keys."""
    from collectors.labagator.collect_labagator import collect_labs
    import re

    mapping = {}
    # limit=500: the default 200 truncates before many labs (387 total,
    # found live — the RHSC rooms with ci_names were past the cutoff)
    for lab in collect_labs(limit=500) or []:
        code = str(lab.get("lab_code") or "")
        if not code:
            continue

        ci_name = str(lab.get("ci_name") or "")
        if ci_name and ci_name != "None":
            item = re.sub(r"\.(prod|dev|event)$", "", ci_name)
            item = re.sub(r"^(published|enterprise|agd-v2)\.", "", item)
            mapping[code] = item
            continue

        # fallback: extract the catalog item from the agnosticv_url
        # (e.g. .../agnosticv/tree/master/published/ocp4-cluster -> ocp4-cluster)
        agv_url = str(lab.get("agnosticv_url") or "")
        if agv_url and agv_url != "None" and "/tree/master/" in agv_url:
            item = agv_url.split("/tree/master/")[-1].strip("/")
            item = re.sub(r"\.(prod|dev|event)$", "", item)
            item = re.sub(r"^(published|enterprise|agd-v2)/", "", item)
            if item:
                mapping[code] = item

    return mapping


def _upcoming_sessions(hours: int) -> list[dict]:
    """Sessions starting inside the window, in projector shape. Lab codes
    are resolved to catalog item names via the Labagator labs endpoint —
    session lab_codes are often room identifiers (RHSC-H01), not catalog
    items."""
    from datetime import timedelta
    from collectors.labagator.collect_labagator import collect_sessions

    now = datetime.now(timezone.utc)
    window_end = now + timedelta(hours=hours)
    lab_map = _lab_code_resolution()
    out: List[Dict] = []
    for s in collect_sessions() or []:
        session_date = s.get("session_date")
        start_time = s.get("start_time")
        if not session_date or not start_time:
            continue
        try:
            dt = datetime.fromisoformat(f"{session_date}T{start_time}")
        except (ValueError, TypeError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if now <= dt < window_end:
            raw_code = s.get("lab_code") or ""
            resolved = lab_map.get(raw_code, raw_code)
            out.append({
                "lab_code": resolved,
                "attendees": s.get("attendees") or 0,
                "start_time": dt.isoformat(),
            })
    return out


@router.get("/resource-forecast",
            response_model=ResourceForecastResponse)
def resource_forecast(hours: int = Query(default=24, le=72)):
    """Advisory capacity-forecast/v1: per-hour resource demand from the
    session schedule and catalog resource profiles. Coverage is tri-state
    and demand is a lower bound while unprofiled sessions exist."""
    from contracts.capacity_forecast import build_capacity_forecast
    from engine.capacity_projector import project_resource_demand

    sessions = _upcoming_sessions(hours)
    projection = project_resource_demand(sessions, _resource_profiles(), hours=hours)
    supply = fleet_supply_vm_slots(window_hours=48)
    forecast = build_capacity_forecast(
        projection,
        supply_vm_slots=(supply or {}).get("vm_slots"),
        window_hours=hours,
    )
    if supply is not None:
        forecast["supply"] = supply
    return forecast


# --- Fleet supply: the evidence-based ceiling --------------------------------
#
# Supply = what the fleet has demonstrably sustained: per cluster, the
# observed peak VM density over the scan-history window x current compute
# nodes. This is a floor-of-capacity (true capacity >= the observed peak),
# so deficits against it are early warnings — the conservative direction
# for an advisory forecast. Source: scan-history files (the scan_snapshots
# DB path revives with the persistence fix).

_SUPPLY_CACHE: dict = {}  # (dir, window_hours) -> {"supply": ..., "ts": ...}
_SUPPLY_TTL_SECONDS = 1800.0


def _scan_history_dir():
    import os
    from pathlib import Path
    return Path(os.environ.get(
        "STARGATE_SCAN_HISTORY_DIR", "/opt/app-root/src/scan-history"))


def _scan_file_timestamp(path):
    """scan-YYYYMMDD-HHMMSS.json -> aware datetime, or None."""
    try:
        stem = path.stem.replace("scan-", "")
        return datetime.strptime(stem, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fleet_supply_vm_slots(window_hours: int = 48):
    """Fleet VM-slot supply from observed peak density, or None if no
    history exists (unobserved, never zero)."""
    import time as _time
    from datetime import timedelta

    history_dir = _scan_history_dir()
    cache_key = (str(history_dir), window_hours)
    cached = _SUPPLY_CACHE.get(cache_key)
    if cached is not None and _time.time() - cached["ts"] < _SUPPLY_TTL_SECONDS:
        return cached["supply"]

    if not history_dir.is_dir():
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(hours=window_hours)

    peak_density: dict = {}
    compute_nodes: dict = {}
    for path in sorted(history_dir.glob("scan-*.json")):
        ts = _scan_file_timestamp(path)
        if ts is None or ts < cutoff:
            continue
        try:
            clusters = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if not isinstance(clusters, list):
            continue
        for c in clusters:
            name = c.get("cluster")
            if not name:
                continue
            density = c.get("vms_per_node") or 0
            nodes = c.get("compute_nodes") or 0
            if nodes:
                compute_nodes[name] = nodes
            if density > peak_density.get(name, 0):
                peak_density[name] = density

    if not compute_nodes:
        return None

    per_cluster = [
        {"cluster": name, "compute_nodes": nodes,
         "peak_vms_per_node": peak_density.get(name, 0),
         "vm_slots": nodes * peak_density.get(name, 0)}
        for name, nodes in compute_nodes.items()
    ]
    supply = {
        "vm_slots": sum(c["vm_slots"] for c in per_cluster),
        "clusters": per_cluster,
        "basis": "observed_peak_density",
        "window_hours": window_hours,
    }
    _SUPPLY_CACHE[cache_key] = {"supply": supply, "ts": _time.time()}
    return supply


@router.get("/event-forecast",
            response_model=EventForecastResponse)
def event_forecast(days: int = Query(default=90, le=365)):
    """Event-grouped demand (Summit/RH1-scale): per event, per day —
    cohort bound (rotating people), summed bound (separate audiences),
    peak concurrent from real session times. Bounds, not points."""
    from collectors.labagator.collect_labagator import collect_sessions
    from engine.event_demand import project_event_demand

    result = project_event_demand(collect_sessions() or [], days=days)
    return result
