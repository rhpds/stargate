"""Shared state, caches, and helper functions used by all routers."""

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from slowapi import Limiter
from slowapi.util import get_remote_address

from db.database import get_db
from db import repository
from engine.models import Rubric

limiter = Limiter(key_func=get_remote_address)

# --- Event / operations config ---

EVENT_DATE = os.environ.get("STARGATE_EVENT_DATE", "")  # ISO date, e.g. "2026-05-11". Empty = continuous ops.
EVENT_NAME = os.environ.get("STARGATE_EVENT_NAME", "Platform Operations")
EVENT_PREFIX = os.environ.get("STARGATE_EVENT_PREFIX", "")  # e.g. "summit-2026". Empty = all pools.

# --- Execution target ---

EXECUTION_TARGET = os.environ.get("STARGATE_EXECUTION_TARGET", "mock")
EXECUTOR_KUBECONFIG = os.environ.get("STARGATE_EXECUTOR_KUBECONFIG", "")
TEST_NAMESPACE = os.environ.get("STARGATE_TEST_NAMESPACE", "stargate-test")

# --- Evidence source + dry-run + confidence ---

_evidence_source: str = os.environ.get("STARGATE_EVIDENCE_SOURCE", "real")
_synthetic_scenario: Optional[str] = None
_dry_run_enabled: bool = os.environ.get("STARGATE_DRY_RUN", "false").lower() == "true"
CONFIDENCE_THRESHOLD: float = float(os.environ.get("STARGATE_CONFIDENCE_THRESHOLD", "0.8"))

# --- Auth ---

ADMIN_API_KEY = os.environ.get("STARGATE_ADMIN_API_KEY", "")

# Additional API keys for per-user access (comma-separated in
# STARGATE_ADDITIONAL_API_KEYS). Each gets the same admin access but with
# individual audit trail via the hashed key ID in MCP logs.
_ADDITIONAL_KEYS = [
    k.strip() for k in os.environ.get("STARGATE_ADDITIONAL_API_KEYS", "").split(",")
    if k.strip()
]

# Read-only keys authenticate (MCP queries, dashboard reads) but cannot reach
# an admin/mutating endpoint. Use for agents and people who only need answers.
_READONLY_KEYS = [
    k.strip() for k in os.environ.get("STARGATE_READONLY_API_KEYS", "").split(",")
    if k.strip()
]

_ALL_VALID_KEYS = (
    ([ADMIN_API_KEY] if ADMIN_API_KEY else []) + _ADDITIONAL_KEYS + _READONLY_KEYS
)


def _is_readonly_api_key(api_key: str) -> bool:
    """True when this key is explicitly scoped read-only."""
    import hmac
    if not api_key or not _READONLY_KEYS:
        return False
    return any(
        hmac.compare_digest(api_key.encode(), valid.encode())
        for valid in _READONLY_KEYS
    )


def _is_valid_api_key(api_key: str) -> bool:
    """Check against the admin key and any additional per-user keys."""
    import hmac
    if not api_key or not _ALL_VALID_KEYS:
        return False
    return any(
        hmac.compare_digest(api_key.encode(), valid.encode())
        for valid in _ALL_VALID_KEYS
    )
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

if not ADMIN_API_KEY:
    logging.getLogger("stargate").warning(
        "STARGATE_ADMIN_API_KEY is not set — admin endpoints will reject all requests"
    )

CORS_ORIGINS = os.environ.get("STARGATE_CORS_ORIGINS", "http://localhost:3000,http://localhost:8090")
TRUST_PROXY_AUTH = os.environ.get("STARGATE_TRUST_PROXY_AUTH", "false").lower() == "true"


def _origin_from_url(url: str) -> str:
    """Extract origin (scheme://host[:port]) from a full URL."""
    from urllib.parse import urlparse
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname:
            return ""
        origin = f"{parsed.scheme}://{parsed.hostname}"
        if parsed.port and not (
            (parsed.scheme == "http" and parsed.port == 80) or
            (parsed.scheme == "https" and parsed.port == 443)
        ):
            origin += f":{parsed.port}"
        return origin
    except ValueError:
        return ""


def require_admin(request: Request = None, api_key: str = Security(_api_key_header)):
    """Require API key or trusted proxy auth. Used for mutating admin operations."""
    if _is_valid_api_key(api_key):
        if _is_readonly_api_key(api_key):
            raise HTTPException(status_code=403, detail="Read-only API key")
        return
    if request and TRUST_PROXY_AUTH:
        oauth_user = request.headers.get("x-forwarded-user", "")
        if oauth_user:
            return
    if not ADMIN_API_KEY:
        raise HTTPException(status_code=503, detail="Admin API key not configured")
    raise HTTPException(status_code=403, detail="Invalid or missing API key")


def require_admin_read(request: Request = None, api_key: str = Security(_api_key_header)):
    """Read-only admin access: API key or trusted OAuth proxy."""
    if _is_valid_api_key(api_key):
        return
    if request and TRUST_PROXY_AUTH:
        oauth_user = request.headers.get("x-forwarded-user", "")
        if oauth_user:
            return
    if not ADMIN_API_KEY:
        raise HTTPException(status_code=503, detail="Admin API key not configured")
    raise HTTPException(status_code=403, detail="Invalid or missing API key")


# --- Module-level state ---

RUBRIC_DIR = Path(__file__).parent.parent.parent / "rubrics" / "platform"

PIPELINE_STAGES = [
    "cluster-health", "run-created", "provision-complete", "namespace-ready",
    "deployment-ready", "storage-clone-ready", "route-ready", "vm-runtime-ready",
    "smoke-test-ready", "showroom-healthy", "model-endpoint-ready",
    "destroy-complete",
]

# Event bus — singleton
from events.bus import EventBus
from events.nanoagents import create_default_pipeline
from events.consumers import LogConsumer, InvestigationConsumer

_event_bus = EventBus()
for _agent in create_default_pipeline():
    _event_bus.register_nanoagent(_agent)
_event_bus.register_consumer(LogConsumer())
_inv_consumer = InvestigationConsumer()
if _inv_consumer._enabled:
    _event_bus.register_consumer(_inv_consumer)

# Scheduler
_scheduler = None
_scheduler_lock = __import__("threading").Lock()

# Shutdown
_shutdown_event = __import__("threading").Event()

# --- Caches ---

import threading as _threading

_cache_lock = _threading.Lock()

_scan_cache: Dict = {"data": [], "ts": 0.0}
_babylon_cache: Dict = {"data": {}, "ts": 0.0}
_labagator_cache: Dict = {"labs": None, "sessions": None, "ts": 0.0}
_demolition_cache: Dict = {"data": None, "ts": 0.0}
_deployments_cache: Dict = {"data": None, "ts": 0.0}
_deployments_refreshing = _threading.Event()
from collections import OrderedDict

_constraints_cache = OrderedDict()
_constraints_cache_lock = _threading.Lock()
_rubric_cache: Dict[str, Rubric] = {}
_rubric_cache_ts: float = 0

_FILE_CACHE_TTL = 120
_EXTERNAL_CACHE_TTL = 120
_CONSTRAINTS_CACHE_TTL = 600
_CONSTRAINTS_CACHE_MAX_ENTRIES = 256
_RUBRIC_CACHE_TTL = 300


# --- File readers (TTL cached) ---

# A scan snapshot is written every 5 minutes from whatever the workers have
# reported so far. One minute after a scheduler restart, only the workers that
# have already finished a tick appear in it — so the newest file can describe
# two clusters out of five, and the fleet view then reports a two-cluster
# fleet. That is not hypothetical: after a pod restart on 2026-11-23 the 18:57
# snapshot held ocpv03 and ocpv06 while the 18:52 one held all five.
#
# So the test for a usable snapshot is which clusters it covers, not whether it
# is non-empty. The windows are bounded on purpose: too short and a restart
# still shows a shrunken fleet; too long and a cluster genuinely dropped (a
# revoked kubeconfig) hides behind an old snapshot for that long. Six files at
# a 5-minute cadence is ~30 minutes.
SCAN_LOOKBACK_FILES = 6


def _snapshot_clusters(data) -> set:
    """The cluster names a snapshot covers, ignoring malformed rows."""
    return {
        row.get("cluster")
        for row in data
        if isinstance(row, dict) and row.get("cluster")
    }


def _newest_complete_scan(scan_dir) -> List[Dict]:
    """The newest snapshot that is not missing clusters its neighbours have.

    A snapshot written mid-cycle covers a subset of the fleet. Comparing sizes
    within the recent window is what distinguishes "this tick had two workers
    done" from "the fleet is two clusters", without the reader having to know
    the configured cluster list — which the API does not.
    """
    candidates = []
    for path in sorted(scan_dir.glob("scan-*.json"), reverse=True)[:SCAN_LOOKBACK_FILES]:
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, list) and data:
            candidates.append((data, _snapshot_clusters(data)))

    if not candidates:
        return []

    widest = max(len(clusters) for _, clusters in candidates)
    for data, clusters in candidates:  # newest first
        if len(clusters) >= widest:
            return data
    return []


def _load_latest_scan() -> List[Dict]:
    """Load the most recent scan. Cached 30s. Tries live scheduler → files → DB."""
    if time.time() - _scan_cache["ts"] < _FILE_CACHE_TTL:
        return _scan_cache["data"]
    with _cache_lock:
        if time.time() - _scan_cache["ts"] < _FILE_CACHE_TTL:
            return _scan_cache["data"]
        return _load_latest_scan_inner()


def _load_latest_scan_inner() -> List[Dict]:
    """Inner loader — called under _cache_lock."""

    data: List[Dict] = []

    # Priority 1: live scheduler data
    if _scheduler and hasattr(_scheduler, 'workers'):
        # Same row builder the history writer uses. This block used to grade a
        # cluster from node load alone, which is why a failed tier-1 read (zeros
        # everywhere) came out "healthy" here even after the writer was fixed.
        from cli.scheduler import scan_row

        for wt in _scheduler.workers:
            if wt.tick_count == 0 or not wt.last_result:
                continue
            data.append(scan_row(wt))

    # Priority 2: scan-history files
    if not data:
        scan_dir = Path(__file__).parent.parent.parent / "scan-history"
        data = _newest_complete_scan(scan_dir)

    # Priority 3: database
    if not data:
        try:
            db = next(get_db())
            db_data = repository.get_latest_scan_snapshot(db, "cluster_scan")
            db.close()
            if db_data:
                data = db_data if isinstance(db_data, list) else [db_data]
        except Exception:
            pass

    _scan_cache["data"] = data
    _scan_cache["ts"] = time.time()
    from api.contracts import record_source_fetch
    record_source_fetch("scanner")
    return data


#: How old a Babylon scan may be before the loader says so out loud. The worker
#: runs every 300 s, so this is two consecutive missed cycles: late enough not to
#: fire on one slow tick, early enough to be logged before a page goes stale.
BABYLON_SCAN_STALE_SECONDS_DEFAULT = 600


def _babylon_scan_stale_seconds() -> float:
    """Threshold from env, defaulting rather than failing on a bad value."""
    raw = os.environ.get("STARGATE_BABYLON_SCAN_STALE_SECONDS", "")
    if not raw.strip():
        return float(BABYLON_SCAN_STALE_SECONDS_DEFAULT)
    try:
        return float(raw)
    except ValueError:
        logging.getLogger("stargate").warning(
            "STARGATE_BABYLON_SCAN_STALE_SECONDS=%r is not a number; using %ss",
            raw, BABYLON_SCAN_STALE_SECONDS_DEFAULT,
        )
        return float(BABYLON_SCAN_STALE_SECONDS_DEFAULT)


def _artifact_collected_at(path: Path) -> Tuple[Optional[datetime], str]:
    """When an artifact's data was produced, and which signal established it.

    The worker names files `babylon-<UTC %Y%m%d-%H%M%S>.json` at save time, so the
    name carries the collection time even if the file is later copied around; mtime
    is the fallback for a renamed or hand-placed file. What this is deliberately
    *not* is the time we read it — reading is what let a 117-day-old scan report
    `fresh, age_seconds: 0`.

    Returns (None, "unavailable") when neither signal can be trusted (an unreadable
    mtime). The caller must then decline to claim freshness at all rather than
    substituting "now": a label asserting a measurement never taken is the defect.
    """
    stem = path.name[:-len(".json")] if path.name.endswith(".json") else path.name
    try:
        # The name is written from `datetime.now(timezone.utc)`, so it is UTC.
        return (
            datetime.strptime(stem, "babylon-%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc),
            "filename",
        )
    except ValueError:
        pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc), "mtime"
    except OSError:
        return None, "unavailable"


def _load_latest_babylon() -> Dict:
    """Load the most recent babylon scan. Cached 30s. Tries files first, falls back to DB."""
    if time.time() - _babylon_cache["ts"] < _FILE_CACHE_TTL:
        return _babylon_cache["data"]
    with _cache_lock:
        if time.time() - _babylon_cache["ts"] < _FILE_CACHE_TTL:
            return _babylon_cache["data"]
        return _load_latest_babylon_inner()


def _load_latest_babylon_inner() -> Dict:
    """Inner loader — called under _cache_lock."""

    data: Dict = {}

    # Try scan-history files first — newest COMPLETE snapshot (the worker
    # saves mid-cycle with _cycle_complete=False before the slower
    # collectors land; a half-collected cycle must never be "latest").
    #
    # Two guards, both learned from a real defect: `run_collection` always writes
    # `pools` (its first collector, before either save), so an artifact without it
    # did not come from the worker. Without the shape check, 215 fabricated
    # `babylon-*.json` files written by `tests/test_scan_history_lifecycle.py` —
    # which called the real `_save_results` with a `{"provisioning": {"total": 5}}`
    # fixture — sorted newest and shadowed every real scan, so the Provisioning page
    # rendered a five-subject unit test. Skipping them, and scanning past the first
    # few, means one bad file cannot hide good ones and the DB fallback still runs.
    scan_dir = Path(
        os.environ.get(
            "STARGATE_SCAN_HISTORY_DIR",
            str(Path(__file__).parent.parent.parent / "scan-history"),
        )
    )
    babylon_files = sorted(scan_dir.glob("babylon-*.json"), reverse=True)
    skipped_not_scan_shaped = 0
    collected_at: Optional[datetime] = None
    collected_basis = ""
    for bf in babylon_files[:25]:
        try:
            with open(bf) as f:
                candidate = json.load(f)
            if candidate.get("_cycle_complete") is False:
                continue
            if "pools" not in candidate:
                skipped_not_scan_shaped += 1
                continue
            data = candidate
            collected_at, collected_basis = _artifact_collected_at(bf)
            break
        except Exception:
            continue
    if skipped_not_scan_shaped:
        logging.getLogger("stargate").warning(
            "Ignored %s babylon scan artifact(s) with no `pools` block — not written "
            "by run_collection (a test fixture or a corrupt save).",
            skipped_not_scan_shaped,
        )

    # Fall back to database (same completeness rule)
    if not data:
        try:
            db = next(get_db())
            db_data, db_scanned_at = repository.get_latest_scan_snapshot_with_timestamp(
                db, "babylon_scan", require_complete=True
            )
            db.close()
            if db_data and isinstance(db_data, dict):
                data = db_data
                collected_at, collected_basis = db_scanned_at, "database_row"
        except Exception:
            pass

    _babylon_cache["data"] = data
    _babylon_cache["ts"] = time.time()

    # Freshness is a property of the data, not of this read. Stamping `now` here
    # reported `fresh, age_seconds: 0` for a scan collected 117 days earlier, on
    # every request, forever — the load succeeded, so the label was never wrong by
    # its own rules and nothing ever noticed. Report the age the artifact carries.
    from api.contracts import forget_source_fetch, record_source_fetch
    if not data:
        # Nothing served: there is nothing to be fresh about, and the previous
        # stamp would keep asserting the last good read.
        forget_source_fetch("babylon")
    elif collected_at is None:
        # Served data we cannot date. `unknown` is the honest answer; "now" is not.
        forget_source_fetch("babylon")
        logging.getLogger("stargate").warning(
            "Serving a babylon scan of unknown age — no usable timestamp from %s.",
            collected_basis or "the artifact name or mtime",
        )
    else:
        record_source_fetch("babylon", observed_at=collected_at)
        age = (datetime.now(timezone.utc) - collected_at).total_seconds()
        stale_after = _babylon_scan_stale_seconds()
        if age > stale_after:
            logging.getLogger("stargate").warning(
                "Babylon scan is %.1f h old (threshold %.0f s, basis=%s). The worker "
                "writes every 300 s, so collectors are not landing — pages driven by "
                "this snapshot are stale, not live.",
                age / 3600.0, stale_after, collected_basis,
            )
    return data


# --- Reading collected blocks -------------------------------------------------

#: Fields every successful `collect_provision_summary()` returns. A tuple, not a set,
#: because the response order is part of what a reader sees in the JSON.
PROVISIONING_FIELDS = ("total", "started", "failed", "failure_rate", "by_state")

#: Fields every successful `collect_pool_summary()` returns.
POOL_FIELDS = ("total_pools", "exhausted", "low", "all_pools", "summit_pools")


def collector_failed(block) -> bool:
    """True when a collector returned nothing but its error.

    `run_collection` wraps each collector and stores `{"error": str(e)}` when it raises;
    `collect_pool_summary` and `collect_provision_summary` do the same when an `oc`
    query fails. Those dicts contain no measurements at all.

    The test is deliberately narrow — "no keys besides `error`" rather than "has an
    error" — because `detect_stuck_teardowns` sets `result["error"]` *alongside* real
    findings, and that block is still a measurement.
    """
    return isinstance(block, dict) and bool(block) and set(block) <= {"error"}


def _measured(scan: Dict, name: str, fields) -> Dict:
    """A collector block's fields, with unmeasured ones as `None`.

    `.get("failed", 0)` over a failed collector renders "0 failed", which on a
    dashboard is indistinguishable from a healthy fleet — and the Ecosystem Health card
    turned exactly that into "All healthy". A count that was never collected is not
    zero, it is absent. `collect_provision_summary` returns a real `0` when it looked
    and found none, which is why `None` vs `0` has to survive all the way out.
    """
    block = scan.get(name) if isinstance(scan, dict) else None
    if collector_failed(block) or block is None:
        return {field: None for field in fields}
    if not isinstance(block, dict):
        return {field: None for field in fields}
    return {field: block.get(field) for field in fields}


def provisioning_summary(scan: Dict) -> Dict:
    """`provisioning` with unmeasured fields as `None` (see `_measured`)."""
    return _measured(scan, "provisioning", PROVISIONING_FIELDS)


def pools_summary(scan: Dict) -> Dict:
    """`pools` with unmeasured fields as `None` (see `_measured`).

    Worth the same treatment as provisioning: a failed `oc get resourcepools` used to
    report `total_pools: 0` and an empty pool list, which reads as "no capacity
    configured" — a calm-looking page about a query that never ran.
    """
    return _measured(scan, "pools", POOL_FIELDS)


def cycle_errors(scan: Dict) -> List[Dict[str, str]]:
    """Which collector blocks came back empty, and why.

    `_cycle_complete` answers "did the cycle finish", not "did it measure anything" —
    the worker stamps it `True` on the final save whatever the collectors returned, and
    every collector call site can store an error block instead of a result. This names
    them, so a page with no numbers can say which collection failed instead of
    presenting zeros, and a client can tell "the fleet is quiet" from "we could not
    look".

    Blocks whose name starts with `_` are the worker's own metadata, not collectors.
    """
    if not isinstance(scan, dict):
        return []
    errors = []
    for name, block in scan.items():
        if name.startswith("_") or not collector_failed(block):
            continue
        errors.append({"block": name, "error": block.get("error") or "no data"})
    return errors


def instances_by_lab(scan: Dict, *names: str) -> Dict[str, List[Dict]]:
    """The lab-code → instance-list mapping, with a failed read as no data.

    `collect_all_instance_mapping` returns `{}` when its `oc get anarchysubjects`
    fails, so the mapping is either absent, empty, or — in older snapshots — an error
    block. Four endpoints iterated it directly, which made an error-shaped mapping
    either invent a lab named "error" or raise on `inst.get` of a string character.
    Non-dict entries are dropped for the same reason: a page should degrade, not 500.

    `names` defaults to instance-then-summit, the order the call sites used. The next
    name is only consulted when the previous one is *absent*: a block that is present
    but failed is not a reason to silently swap in a different dataset.
    """
    if not isinstance(scan, dict):
        return {}
    for name in names or ("instance_mapping", "summit_mapping"):
        if name not in scan:
            continue
        block = scan.get(name)
        if not isinstance(block, dict) or collector_failed(block):
            return {}
        return {
            str(lab): [inst for inst in instances if isinstance(inst, dict)]
            for lab, instances in block.items()
            if isinstance(instances, list)
        }
    return {}


# --- External API call helpers (TTL cached) ---

def _make_ssl_context():
    import ssl
    ctx = ssl.create_default_context()
    if os.environ.get("STARGATE_SSL_VERIFY", "true").lower() == "false":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _fetch_launchpad_catalog() -> List[Dict]:
    """Fetch catalog items from Launchpad API. Cached 60s. Used when Labagator unavailable."""
    cache_key = "_launchpad_catalog"
    if hasattr(_fetch_launchpad_catalog, cache_key):
        cached = getattr(_fetch_launchpad_catalog, cache_key)
        if cached["data"] is not None and time.time() - cached["ts"] < _EXTERNAL_CACHE_TTL:
            return cached["data"]

    launchpad_url = os.environ.get("STARGATE_LAUNCHPAD_URL", "")
    launchpad_key = os.environ.get("STARGATE_LAUNCHPAD_API_KEY", "")
    if not launchpad_url:
        return []
    import urllib.request as urllib_req
    import urllib.error
    try:
        req = urllib_req.Request(launchpad_url + "/catalog")
        if launchpad_key:
            req.add_header("X-API-Key", launchpad_key)
        resp = urllib_req.urlopen(req, timeout=15, context=_make_ssl_context())
        data = json.loads(resp.read())
        items = data if isinstance(data, list) else data.get("items", [])
        # Map to Labagator-compatible shape so frontend works
        labs = []
        for item in items:
            labs.append({
                "lab_code": item.get("catalog_item_id", ""),
                "title": item.get("display_name", item.get("catalog_item_id", "")),
                "status": item.get("status", "active"),
                "cloud": "openshift",
                "deploy_mode": item.get("provision_method", "direct"),
                "ci_name": item.get("catalog_item_id", ""),
            })
        setattr(_fetch_launchpad_catalog, cache_key, {"data": labs, "ts": time.time()})
        return labs
    except Exception as e:
        logging.getLogger("stargate").warning(f"Launchpad catalog fetch failed: {e}")
        return []


def _fetch_launchpad_sessions() -> List[Dict]:
    """Fetch active sessions from Launchpad API. Cached 60s."""
    cache_key = "_launchpad_sessions"
    if hasattr(_fetch_launchpad_sessions, cache_key):
        cached = getattr(_fetch_launchpad_sessions, cache_key)
        if cached["data"] is not None and time.time() - cached["ts"] < _EXTERNAL_CACHE_TTL:
            return cached["data"]

    launchpad_url = os.environ.get("STARGATE_LAUNCHPAD_URL", "")
    launchpad_key = os.environ.get("STARGATE_LAUNCHPAD_API_KEY", "")
    if not launchpad_url:
        return []
    import urllib.request as urllib_req
    import urllib.error
    try:
        req = urllib_req.Request(launchpad_url + "/lab-sessions")
        if launchpad_key:
            req.add_header("X-API-Key", launchpad_key)
        resp = urllib_req.urlopen(req, timeout=15, context=_make_ssl_context())
        data = json.loads(resp.read())
        sessions = data if isinstance(data, list) else data.get("sessions", [])
        # Map to Labagator-compatible session shape
        mapped = []
        for s in sessions:
            mapped.append({
                "lab_code": s.get("catalog_item_id", ""),
                "session_date": s.get("created_at", "")[:10] if s.get("created_at") else "",
                "status": s.get("state", "active"),
                "attendees": 1,
                "namespace": s.get("namespace", ""),
                "session_id": s.get("session_id", ""),
            })
        setattr(_fetch_launchpad_sessions, cache_key, {"data": mapped, "ts": time.time()})
        return mapped
    except Exception as e:
        logging.getLogger("stargate").warning(f"Launchpad sessions fetch failed: {e}")
        return []


def _fetch_labagator_labs() -> List[Dict]:
    """Fetch labs from Labagator API. Cached 60s. Falls back to Launchpad."""
    if _labagator_cache["labs"] is not None and time.time() - _labagator_cache["ts"] < _EXTERNAL_CACHE_TTL:
        return _labagator_cache["labs"]
    labagator_url = os.environ.get("STARGATE_LABAGATOR_URL", "")
    if not labagator_url:
        labs = _fetch_launchpad_catalog()
        _labagator_cache["labs"] = labs
        _labagator_cache["ts"] = time.time()
        return labs
    import urllib.request as urllib_req
    import urllib.error
    try:
        req = urllib_req.Request(
            labagator_url + "/labs/?limit=200"
        )
        resp = urllib_req.urlopen(req, timeout=15, context=_make_ssl_context())
        data = json.loads(resp.read())
        if isinstance(data, list):
            labs = data
        elif isinstance(data, dict):
            labs = data.get("results", data.get("labs", []))
        else:
            labs = []
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        logging.getLogger("stargate").warning(f"Labagator labs fetch failed: {e}")
        labs = []
    from api.contracts import record_source_fetch
    record_source_fetch("labagator")
    _labagator_cache["labs"] = labs
    _labagator_cache["ts"] = time.time()
    return labs


def _fetch_labagator_sessions() -> List[Dict]:
    """Fetch sessions from Labagator API. Cached 60s. Falls back to Launchpad."""
    if _labagator_cache["sessions"] is not None and time.time() - _labagator_cache["ts"] < _EXTERNAL_CACHE_TTL:
        return _labagator_cache["sessions"]
    labagator_url = os.environ.get("STARGATE_LABAGATOR_URL", "")
    if not labagator_url:
        sessions = _fetch_launchpad_sessions()
        _labagator_cache["sessions"] = sessions
        return sessions
    import urllib.request as urllib_req
    import urllib.error
    try:
        req = urllib_req.Request(
            labagator_url + "/room-sessions/?limit=500"
        )
        resp = urllib_req.urlopen(req, timeout=15, context=_make_ssl_context())
        data = json.loads(resp.read())
        if isinstance(data, list):
            sessions = data
        elif isinstance(data, dict):
            sessions = data.get("results", data.get("sessions", []))
        else:
            sessions = []
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        logging.getLogger("stargate").warning(f"Labagator sessions fetch failed: {e}")
        sessions = []
    _labagator_cache["sessions"] = sessions
    return sessions


def _fetch_demolition_sessions() -> List[Dict]:
    """Fetch sessions from Demolition API. Cached 60s."""
    if _demolition_cache["data"] is not None and time.time() - _demolition_cache["ts"] < _EXTERNAL_CACHE_TTL:
        return _demolition_cache["data"]
    demolition_url = os.environ.get("STARGATE_DEMOLITION_URL", "")
    if not demolition_url:
        _demolition_cache["data"] = []
        _demolition_cache["ts"] = time.time()
        return []
    import urllib.request as urllib_req
    import urllib.error
    try:
        req = urllib_req.Request(
            demolition_url + "/integration/sessions"
        )
        resp = urllib_req.urlopen(req, timeout=15, context=_make_ssl_context())
        data = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        logging.getLogger("stargate").warning(f"Demolition fetch failed: {e}")
        data = []
    _demolition_cache["data"] = data
    _demolition_cache["ts"] = time.time()
    from api.contracts import record_source_fetch
    record_source_fetch("demolition")
    return data


# --- Converters ---

def _scan_to_worker_format(s: Dict) -> Dict:
    """Convert a scan-history JSON entry to the same shape as wt.last_result."""
    return {
        "cluster": s.get("cluster", ""),
        "nodes": {
            "total_nodes": s.get("nodes", 0),
            "compute_nodes": s.get("compute_nodes", 0),
            "avg_cpu": s.get("avg_cpu_pct", 0),
            "hot_nodes": s.get("hot_nodes", 0),
            "status": s.get("status", "unknown"),
        },
        "pods": {
            "total_vms": s.get("total_vms", 0),
            "sandbox_active": s.get("sandbox_active", 0),
            "sandbox_failing": s.get("sandbox_failing", 0),
            "crashloops": s.get("sandbox_crashloop", 0),
            "ocp4_labs": s.get("ocp4_cluster_labs", 0),
            "vms_per_node": s.get("vms_per_node", 0),
            "new_failures": s.get("new_failures", []),
            "recovered": s.get("recovered", []),
        },
        "all_sandbox_namespaces": s.get("all_sandbox_namespaces", []),
    }


# --- Constraint + Rubric loaders ---

def _get_lab_namespaces(lab_code: str) -> List[str]:
    """Find sandbox namespaces for a lab from babylon data."""
    babylon = _load_latest_babylon()
    mapping = babylon.get("summit_mapping", {})
    instances = mapping.get(lab_code, [])
    return [i.get("namespace", "") for i in instances if i.get("namespace")]


AGNOSTICV_DIR = os.environ.get("STARGATE_AGNOSTICV_DIR", "")
_AGNOSTICV_SCAN_DIRS = [
    "summit-2026", "zt_rhel", "ansiblebu", "agd_v2", "ai-quickstarts",
    "openshift_cnv", "published", "rhdp", "sandboxes-gpte",
]


def _cached_constraints(key):
    with _constraints_cache_lock:
        entry = _constraints_cache.get(key)
        if entry is None:
            return None
        expires, value = entry
        if time.monotonic() >= expires:
            del _constraints_cache[key]
            return None
        _constraints_cache.move_to_end(key)
        return value


def _cache_constraints(key, value):
    now = time.monotonic()
    with _constraints_cache_lock:
        for expired in [k for k, (expiry, _) in _constraints_cache.items() if expiry <= now]:
            del _constraints_cache[expired]
        _constraints_cache[key] = (now + _CONSTRAINTS_CACHE_TTL, value)
        _constraints_cache.move_to_end(key)
        while len(_constraints_cache) > _CONSTRAINTS_CACHE_MAX_ENTRIES:
            _constraints_cache.popitem(last=False)


def _load_agnosticv_constraints(lab_code: Optional[str], ci_name: Optional[str] = None) -> Optional[Dict]:
    """Load AgnosticV constraints for a lab. Uses ci_name slug for exact match, falls back to prefix.  Cached 10 min."""
    if not lab_code:
        return None
    key = (lab_code, ci_name)
    cached = _cached_constraints(key)
    if cached is not None:
        return cached

    from pathlib import Path
    agnosticv_dir = Path(AGNOSTICV_DIR) if AGNOSTICV_DIR else None
    if not agnosticv_dir or not agnosticv_dir.is_dir():
        for candidate in [
            Path(__file__).parent.parent.parent.parent / "agnosticv",
            Path.home() / "Documents" / "github review" / "agnosticv",
            Path.home() / "agnosticv",
        ]:
            if candidate.is_dir():
                agnosticv_dir = candidate
                break
    if not agnosticv_dir or not agnosticv_dir.is_dir():
        return None

    ci_slug = ""
    ci_event = ""
    if ci_name and "." in ci_name:
        parts = ci_name.split(".", 1)
        ci_event = parts[0]
        ci_slug = parts[1]

    lab_prefix = lab_code.lower().replace(" ", "")
    try:
        from constraints.agnosticv_loader import load_lab_constraints

        if ci_slug and ci_event:
            exact_path = agnosticv_dir / ci_event / ci_slug / "common.yaml"
            if exact_path.exists():
                constraints = load_lab_constraints(exact_path)
                _cache_constraints(key, constraints)
                return constraints

        for scan_dir_name in _AGNOSTICV_SCAN_DIRS:
            scan_dir = agnosticv_dir / scan_dir_name
            if not scan_dir.is_dir():
                continue
            if ci_slug:
                exact = scan_dir / ci_slug
                if exact.is_dir() and (exact / "common.yaml").exists():
                    constraints = load_lab_constraints(exact / "common.yaml")
                    _cache_constraints(key, constraints)
                    return constraints
            for lab_dir in scan_dir.iterdir():
                if lab_dir.is_dir() and lab_dir.name.startswith(lab_prefix):
                    common = lab_dir / "common.yaml"
                    if common.exists():
                        constraints = load_lab_constraints(common)
                        _cache_constraints(key, constraints)
                        return constraints
    except Exception:
        pass
    return None


def _load_rubric_for_stage(stage_id: str) -> Optional[Rubric]:
    """Load a rubric for a stage. Cached 5 min."""
    if stage_id in _rubric_cache and time.time() - _rubric_cache_ts < _RUBRIC_CACHE_TTL:
        return _rubric_cache[stage_id]
    with _cache_lock:
        if stage_id in _rubric_cache and time.time() - _rubric_cache_ts < _RUBRIC_CACHE_TTL:
            return _rubric_cache[stage_id]
        _load_all_rubrics()
    return _rubric_cache.get(stage_id)


def _load_all_rubrics():
    """Load all rubrics from disk. Caller must hold _cache_lock."""
    global _rubric_cache_ts
    from engine.rubric_loader import load_rubrics_from_directory
    try:
        rubrics = load_rubrics_from_directory(RUBRIC_DIR)
        for r in rubrics:
            _rubric_cache[r.id] = r
        _rubric_cache_ts = time.time()
    except Exception as e:
        logging.getLogger("stargate").warning(f"Failed to load rubrics: {e}")
