"""StarGate API — FastAPI service for evidence submission, evaluation, and reporting.

Thin shell that configures middleware, lifecycle hooks, and includes domain routers.
All endpoint implementations live in api/routers/*.py.
"""

import json
import logging
import os
import time as _time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from db.database import get_db, init_db
from db.lab_identity import lab_code_filter
from db import repository
from contracts.outcome_contracts import ReclamationOutcome, resolve_reclamation_outcome
from engine.runtime_diagnostics import diagnostic_stage

from api.routers._shared import _event_bus, _shutdown_event, limiter

app = FastAPI(
    title="StarGate",
    description="Centralized validation layer for RHDP — evidence collection, rubric evaluation, failure classification, and event processing",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# --- Rate limiting + Middleware ---

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# --- MCP server: read-only platform intelligence for any agent ---
# Mounted stateless (any replica serves any request); authenticated by the
# platform API key on /mcp paths via the middleware below. Read-only tools
# only — no remediation, no execution.
try:
    import asyncio as _asyncio

    from api.mcp_server import mcp as _mcp_server
    from fastapi.responses import JSONResponse
    from mcp.server.transport_security import TransportSecuritySettings

    def _build_mcp_transport():
        return _mcp_server.streamable_http_app(
            streamable_http_path="/", stateless_http=True, json_response=True,
            # DNS-rebinding protection is disabled: the endpoint sits behind
            # the OpenShift oauth-proxy route and requires the platform API
            # key, which is the authoritative auth for agent access.
            transport_security=TransportSecuritySettings(
                enable_dns_rebinding_protection=False,
            ),
        )

    app.mount("/mcp", _build_mcp_transport())

    def _mcp_mount_route():
        for route in app.routes:
            if getattr(route, "path", "") == "/mcp":
                return route
        return None

    _mcp_task = None
    _mcp_rate_state: dict = {}

    async def _run_mcp_session_manager():
        async with _mcp_server.session_manager.run():
            await _asyncio.Event().wait()  # keep the manager alive

    async def _ensure_mcp_running():
        """Lazily run the MCP session manager, rebuilding the transport when
        the previous lifecycle ended (the manager cannot re-run after its
        task group closed — relevant across app restarts and test clients)."""
        global _mcp_task
        if _mcp_task is not None and not _mcp_task.done():
            return
        route = _mcp_mount_route()
        if route is not None:
            route.app = _build_mcp_transport()  # fresh session manager
        _mcp_task = _asyncio.get_running_loop().create_task(_run_mcp_session_manager())
        await _asyncio.sleep(0.1)  # let the manager initialize

    @app.middleware("http")
    async def mcp_api_key_auth(request, call_next):
        """Require the platform API key for /mcp (the mounted MCP app sits
        outside FastAPI's dependency system, so auth is enforced here) and
        lazily start the MCP session manager.

        Security posture: constant-time key comparison, per-key rate limit,
        and an audit log line for every MCP request (agents are external
        actors — their access must be traceable)."""
        if request.url.path.startswith("/mcp"):
            import time as _time
            from api.caller_context import reset_mcp_caller_key, set_mcp_caller_key
            from api.routers._shared import _is_valid_api_key
            provided = request.headers.get("X-API-Key", "")
            if not _is_valid_api_key(provided):
                return JSONResponse({"detail": "Invalid or missing API key"}, status_code=401)

            # Attribute this request's tool calls to this caller for the life
            # of the request only. A ContextVar copies per request task; the
            # process-wide os.environ did not, so concurrent callers used to
            # overwrite each other and the value outlived the request (P0.2).
            caller_token = set_mcp_caller_key(provided)
            try:
                # Per-key sliding-window rate limit (defense in depth; the key
                # is already required, but a leaked key should not allow
                # unbounded scraping).
                now = _time.monotonic()
                window = _mcp_rate_state.setdefault(provided, [])
                while window and now - window[0] > 60:
                    window.pop(0)
                # Per-key ceiling. MCP clients open a session and list tools before
                # doing work, so 60/min was easy to hit with one agent. Configurable
                # because the right number depends on the client's polling pattern.
                limit = int(os.environ.get("STARGATE_MCP_RATE_LIMIT_PER_MINUTE", "240"))
                if len(window) >= limit:
                    return JSONResponse(
                        {"detail": f"MCP rate limit exceeded ({limit} requests/minute)"},
                        status_code=429,
                    )
                window.append(now)

                # Audit: every agent request is traceable in the platform logs.
                try:
                    body = await request.body()
                    method = ""
                    tool = ""
                    try:
                        payload = json.loads(body) if body else {}
                        method = str(payload.get("method", ""))[:40]
                        tool = str((payload.get("params") or {}).get("name", ""))[:60]
                    except Exception:
                        pass
                    emit_mcp_audit(provided, method, tool, request.url.path)
                except Exception:
                    logging.getLogger("stargate.mcp").exception(
                        "mcp audit logging failed"
                    )

                try:
                    await _ensure_mcp_running()
                except Exception as _start_error:  # pragma: no cover
                    import logging as _logging
                    _logging.getLogger("stargate").warning("MCP start failed: %s", _start_error)

                return await call_next(request)
            finally:
                reset_mcp_caller_key(caller_token)
        return await call_next(request)
except Exception as _mcp_error:  # pragma: no cover - mcp is optional at import
    import logging as _logging
    _logging.getLogger("stargate").warning("MCP server not mounted: %s", _mcp_error)

def emit_mcp_audit(api_key: str, method: str, tool: str, path: str) -> None:
    """Emit the /mcp audit line with key attribution.

    Extracted from the middleware so it is unit-testable in isolation.
    (The inline version was silently dead until Nov 3 2026 — TWO
    NameErrors on unimported names, _logging and json, each hidden by
    except: pass. Found when a real client connected and the audit
    trail showed nothing.)
    """
    import hashlib
    key_id = hashlib.sha256((api_key or "").encode()).hexdigest()[:8]
    logging.getLogger("stargate.mcp").info(
        "mcp request: method=%s tool=%s key_id=%s path=%s",
        method or "-", tool or "-", key_id, path,
    )
    # Durable record: logs rotate within hours, so usage questions ("which
    # tools are people using?") had no answer. Best-effort — never fail a
    # request because the audit insert failed.
    try:
        from datetime import datetime, timezone

        from db.database import get_session_factory
        from db.models import MCPCall

        session = get_session_factory()()
        try:
            session.add(MCPCall(
                called_at=datetime.now(timezone.utc),
                key_id=key_id,
                method=(method or "")[:40] or "-",
                tool=(tool or None) if tool else None,
                path=(path or "")[:80],
            ))
            session.commit()
        finally:
            session.close()
    except Exception:
        pass


_cors_origins = os.environ.get("STARGATE_CORS_ORIGINS", "http://localhost:3000,http://localhost:8090").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"],
)


#: Endpoints hit on a timer by the kubelet and by Prometheus. Excluded from the
#: request log and the latency metrics, so a 10-second readiness check does not
#: dominate both.
_QUIET_PATHS = frozenset({
    "/health", "/healthz", "/docs", "/redoc", "/openapi.json", "/metrics",
})


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    import uuid
    from api.metrics import http_requests_total, http_request_duration, request_metric_labels
    request_id = request.headers.get("X-Request-ID", str(uuid.uuid4())[:8])
    request.state.request_id = request_id
    start = _time.time()
    response = await call_next(request)
    duration = _time.time() - start
    duration_ms = int(duration * 1000)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "0"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    path = request.url.path
    if path not in _QUIET_PATHS:
        logging.getLogger("stargate.http").info(
            f"{request.method} {path} → {response.status_code} ({duration_ms}ms) [{request_id}]"
        )
        metric_method, metric_path = request_metric_labels(request)
        http_requests_total.labels(method=metric_method, path=metric_path, status=response.status_code).inc()
        http_request_duration.labels(method=metric_method, path=metric_path).observe(duration)
    return response


# --- Lifecycle ---

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
_stargate_logger = logging.getLogger("stargate")
_stargate_logger.setLevel(logging.INFO)
if not _stargate_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter('%(levelname).5s [%(name)s] %(message)s'))
    _stargate_logger.addHandler(_handler)


def _clone_agnosticv():
    """Clone or update the AgnosticV repo if token is configured."""
    token = os.environ.get("STARGATE_AGNOSTICV_TOKEN", "")
    repo = os.environ.get("STARGATE_AGNOSTICV_REPO", "https://github.com/rhpds/agnosticv.git")
    target = os.environ.get("STARGATE_AGNOSTICV_DIR", "")
    if not token:
        return
    if not target:
        target = "/opt/app-root/src/agnosticv"
        os.environ["STARGATE_AGNOSTICV_DIR"] = target
    logger = logging.getLogger("stargate")
    import subprocess
    from pathlib import Path
    target_path = Path(target)
    import tempfile
    cred_file = None
    try:
        cred_fd, cred_path = tempfile.mkstemp(prefix="stargate-git-cred-")
        os.write(cred_fd, f"https://{token}:x-oauth-basic@github.com\n".encode())
        os.close(cred_fd)
        os.chmod(cred_path, 0o600)
        cred_file = cred_path

        env = {**os.environ, "GIT_ASKPASS": "/bin/echo"}
        clone_env = {
            **env,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": f"store --file={cred_path}",
        }
        if target_path.exists() and (target_path / ".git").exists():
            subprocess.run(["git", "-C", str(target_path), "pull", "--ff-only"], capture_output=True, timeout=60, env=clone_env)
            logger.info(f"AgnosticV repo updated at {target}")
        else:
            target_path.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "--depth", "1", repo, str(target_path)], capture_output=True, timeout=120, env=clone_env)
            logger.info(f"AgnosticV repo cloned to {target}")
    except Exception as e:
        logger.warning(f"AgnosticV clone failed: {e}")
    finally:
        if cred_file and os.path.exists(cred_file):
            os.unlink(cred_file)


def _register_event_consumers():
    """Register cross-product event consumers on the event bus."""
    logger = logging.getLogger("stargate")
    try:
        from api.routers._shared import _event_bus
        # DeepField consumer removed Nov 16 — internal product, out of
        # the system. Evaluation events no longer forwarded to it.
        from events.consumers import GeoLuxConsumer, InvestigationConsumer
        geolux = GeoLuxConsumer()
        if geolux.url:
            _event_bus.register_consumer(geolux)
            logger.info("GeoLux event consumer registered → %s", geolux.url)
        else:
            logger.info("GeoLux consumer skipped — STARGATE_GEOLUX_URL not set")
        inv_consumer = InvestigationConsumer()
        if inv_consumer._enabled:
            _event_bus.register_consumer(inv_consumer)
            logger.info("Investigation consumer registered — auto-investigation enabled")
        else:
            logger.info("Investigation consumer skipped — STARGATE_AUTO_INVESTIGATE not set")
    except Exception as e:
        logger.warning("Failed to register event consumers: %s", e)


@app.on_event("startup")
def on_startup():
    with diagnostic_stage("startup.database"):
        init_db()
    # Alembic configures logging during init_db; register diagnostics afterward
    # so its logger is not disabled by that configuration.
    from engine.memory_diagnostics import start_memory_diagnostics
    start_memory_diagnostics(_shutdown_event)
    with diagnostic_stage("startup.catalog"):
        _clone_agnosticv()
    with diagnostic_stage("startup.consumers"):
        _register_event_consumers()
    import threading
    t = threading.Thread(target=_mv_refresh_loop, daemon=True)
    t.start()
    tw = threading.Thread(target=_warm_caches, daemon=True)
    tw.start()
    if os.environ.get("STARGATE_INLINE_SCANNER", "false").lower() == "true":
        ts = threading.Thread(target=_auto_start_scanner, daemon=True)
        ts.start()
    if os.environ.get("STARGATE_API_CORPUS_MINING", "false").lower() == "true":
        tc = threading.Thread(target=_corpus_mining_loop, daemon=True)
        tc.start()
    if os.environ.get("STARGATE_API_BABYLON_COLLECTION", "false").lower() == "true":
        tb = threading.Thread(target=_babylon_collection_loop, daemon=True)
        tb.start()
    tllm = threading.Thread(target=_llm_health_loop, daemon=True)
    tllm.start()
    tdep = threading.Thread(target=_dependency_health_loop, daemon=True)
    tdep.start()
    tcred = threading.Thread(target=_credential_health_loop, daemon=True)
    tcred.start()
    trot = threading.Thread(target=_rotation_sync_loop, daemon=True)
    trot.start()
    tsh = threading.Thread(target=_shadow_mode_loop, daemon=True)
    tsh.start()
    tf = threading.Thread(target=_functional_alignment_loop, daemon=True)
    tf.start()
    tki = threading.Thread(target=_known_issues_loop, daemon=True)
    tki.start()
    if os.environ.get("STARGATE_AUTO_INVESTIGATE", "false").lower() == "true":
        ti = threading.Thread(target=_investigation_queue_loop, daemon=True)
        ti.start()


def _shadow_mode_loop():
    """Run shadow mode every 5 minutes — track failures + incidents, no execution.
    Also auto-resolves incidents when underlying failures clear.
    Also creates evaluation records for monitoring gap detections."""
    if _shutdown_event.wait(60):  # Wait for startup, unless shutting down.
        return
    while not _shutdown_event.is_set():
        try:
            from db.database import background_session
            from engine.historical_miner import run_shadow_cycle
            with background_session() as db:
                run_shadow_cycle(db, max_failures=100)
                _auto_resolve_incidents(db)
                _refresh_aap_cache()
                _record_gap_detections(db)
                try:
                    from db.repository import link_remediation_verification
                    link_remediation_verification(db)
                except Exception as e:
                    # NB: 'logging' is function-local (imported in the outer
                    # except below) — use an alias to avoid UnboundLocalError.
                    import logging as _logging
                    _logging.getLogger("stargate").debug("verification link skipped: %s", e)
        except Exception as e:
            import logging
            logging.getLogger("stargate").debug("Shadow cycle error: %s", e)
        _shutdown_event.wait(300)


def _functional_alignment_loop():
    """Run feature-gated durable ingestion, delivery, and trend processing."""
    import time as _fa_time
    _fa_time.sleep(75)
    while not _shutdown_event.is_set():
        db = None
        try:
            from datetime import datetime, timezone
            from collectors.aap.collect_aap import collect_aap_jobs
            from db.database import get_session_factory
            from db.models import NotificationDelivery
            from engine.functional_alignment import (
                deliver_slack, detect_trends, gate_enabled, ingest_aap_collection_status, ingest_aap_failures,
            )
            db = get_session_factory()()
            if gate_enabled("source_ingestion"):
                data = collect_aap_jobs(hours=24)
                result = ingest_aap_failures(db, data.get("recent_events", data.get("recent_failures", [])))
                ingest_aap_collection_status(db, data.get("collection_status", []))
                logging.getLogger("stargate.functional").info("AAP source ingestion: %s", result)
            if gate_enabled("slack_delivery"):
                due = db.query(NotificationDelivery).filter(
                    NotificationDelivery.status.in_(("pending", "retry", "sending")),
                    (NotificationDelivery.next_attempt_at.is_(None)) |
                    (NotificationDelivery.next_attempt_at <= datetime.now(timezone.utc)),
                ).order_by(NotificationDelivery.id).limit(10).all()
                for delivery in due:
                    deliver_slack(db, delivery.id)
            if gate_enabled("trend_detection"):
                detect_trends(db)
        except Exception as exc:
            if db:
                db.rollback()
            logging.getLogger("stargate.functional").warning("Functional alignment cycle failed: %s", exc)
        finally:
            if db:
                db.close()
        _shutdown_event.wait(300)


def _known_issues_loop():
    """Detect and persist fleet-level known issues every 5 minutes.

    Groups completed investigations that share one root cause into
    known_issues rows (platform / platform_self / lab_family buckets) so
    "ten investigations, one chart bug" is visible as one issue. Read +
    upsert only — no execution authority. Runs on every replica; the
    signature upsert is idempotent so concurrent runs are harmless.
    """
    import time as _ki_time
    _ki_time.sleep(90)
    while not _shutdown_event.is_set():
        db = None
        try:
            from db.database import get_session_factory
            from engine.functional_alignment import gate_enabled
            from engine.known_issues import detect_known_issues, upsert_known_issues
            if gate_enabled("known_issues", default=True):
                db = get_session_factory()()
                report = detect_known_issues(db)
                result = upsert_known_issues(db, report)
                if result.get("upserted"):
                    logging.getLogger("stargate.known_issues").info(
                        "Known issues refreshed: %s issue(s), %s retired",
                        result.get("upserted"), result.get("retired"))
        except Exception as exc:
            if db:
                db.rollback()
            logging.getLogger("stargate.known_issues").warning("Known issues cycle failed: %s", exc)
        finally:
            if db:
                db.close()
        _shutdown_event.wait(300)


def _gap_episode_run_id(kind: str, *identity_parts) -> str:
    """Stable run_id for one ongoing gap condition (idempotency key).

    Replaces the per-cycle timestamped run_id: a condition that persists
    across cycles maps to one episode run_id so it can be refreshed rather
    than duplicated.
    """
    import hashlib
    digest = hashlib.sha256("|".join(str(p).lower() for p in identity_parts if p).encode()).hexdigest()[:12]
    return f"gap-{kind}-{digest}"


def _gap_dedup_seconds() -> float:
    """Episode window: refresh an existing record inside it, start a new episode after."""
    return float(os.environ.get("STARGATE_GAP_DEDUP_HOURS", "24")) * 3600


def _upsert_gap_record(db, *, run_id, stage_id, lab_code, cluster_name,
                       failure_class, message, now, criteria_results=None,
                       outcome="fail") -> str:
    """Insert a gap evaluation once per episode; refresh while it persists.

    Without this, a stuck teardown or orphaned PV produced a duplicate
    EvaluationRecord every cycle under a fresh timestamped run_id, inflating
    aggregates (mv_* summaries) and the evaluations table. Within the
    episode window the existing record's message and evaluated_at are
    refreshed; a recurrence after the window starts a new episode.
    """
    from db.models import EvaluationRecord
    from datetime import timezone

    existing = (
        db.query(EvaluationRecord)
        .filter(EvaluationRecord.run_id == run_id)
        .order_by(EvaluationRecord.evaluated_at.desc())
        .first()
    )
    if existing:
        evaluated = existing.evaluated_at
        if evaluated.tzinfo is None:
            evaluated = evaluated.replace(tzinfo=timezone.utc)
        if (now - evaluated).total_seconds() < _gap_dedup_seconds():
            existing.message = message
            existing.evaluated_at = now
            if criteria_results is not None:
                existing.criteria_results = criteria_results
            return "refreshed"
    db.add(EvaluationRecord(
        run_id=run_id,
        stage_id=stage_id,
        lab_code=lab_code,
        cluster_name=cluster_name,
        outcome=outcome,
        failure_class=failure_class,
        message=message,
        evaluated_at=now,
        criteria_results=criteria_results,
    ))
    return "created"


# Advisory-lock key for the gap-detection pass. Same STGS namespace as
# db/summary_refresh.py (keys 1-3 and 5) and the lab_identities migration
# (key 6, its DDL lock); key 4 is the gap detector.
_GAP_LOCK = (0x53544753, 4)


def _acquire_gap_lock(db) -> bool:
    """Try to own this gap-detection pass (PostgreSQL advisory xact lock).

    Two API replicas run the refresh loop concurrently; without the lock,
    both observe "no existing episode" and insert duplicates (observed
    2026-10-29: identical episode run_ids 6ms apart). Contention returns
    False so the caller skips the pass — the next cycle on either replica
    picks it up. SQLite (single-writer dev/test backend) always acquires.
    """
    try:
        if db.get_bind().dialect.name != "postgresql":
            return True
        from sqlalchemy import func, select
        return bool(db.execute(select(func.pg_try_advisory_xact_lock(*_GAP_LOCK))).scalar_one())
    except Exception as exc:
        logging.getLogger("stargate").warning("gap lock probe failed: %s", exc)
        return True  # fail open: correct for single-replica, duplicate-safe enough otherwise


#: Do not re-fetch AAP more often than this from the shadow loop. The collector
#: caches for five minutes on its own; this only stops the loop's own cadence
#: from deciding it is always stale.
_AAP_CACHE_MIN_REFRESH_SECONDS = 240.0


def _refresh_aap_cache():
    """Keep the in-process AAP cache current for lifecycle gap detection.

    ``_record_gap_detections`` reads ``_shared._aap_cache`` to learn which
    destroy jobs finished. That cache used to be written only by
    ``_warm_caches`` — which runs once, at startup — and by the deployments
    dashboard, which refreshes it only when someone loads the page. So the
    reclamation ground truth advanced whenever a human happened to look at
    the dashboard, and stopped when nobody did: 10 zero-days in the three
    weeks before 2026-12-07, and no new ``lifecycle_complete`` record after
    the 3 Dec deploy. Every investigation since then reported "no lifecycle
    outcome recorded" and had to answer UNKNOWN about teardowns that had in
    fact succeeded.

    Called from the shadow loop, which already runs every five minutes. The
    collector has its own TTL cache, so a call here is usually a dict lookup;
    the freshness check below keeps even that off the hot path.
    """
    # Swallow here rather than at the call site: the caller is a maintenance
    # loop whose remaining work (gap detection, incident resolution) must not
    # be skipped because AAP was briefly unreachable.
    try:
        from api.routers import _shared
        from collectors.aap.collect_aap import collect_aap_jobs

        cache = getattr(_shared, "_aap_cache", None) or {}
        try:
            age = _time.time() - float(cache.get("ts") or 0.0)
        except (TypeError, ValueError):
            age = None
        if age is not None and age < _AAP_CACHE_MIN_REFRESH_SECONDS:
            return

        data = collect_aap_jobs()
        if not data:
            return
        _shared._aap_cache = {"data": data, "ts": _time.time()}
    except Exception as e:
        logging.getLogger("stargate").debug("AAP cache refresh skipped: %s", e)


def _record_gap_detections(db):
    """Create EvaluationRecords for monitoring gap detections found by babylon worker.

    Idempotent per condition: each detection derives a stable episode
    run_id, so a persisting condition refreshes one record instead of
    accumulating duplicates every cycle. Single-writer across replicas via
    an advisory lock (see _acquire_gap_lock).
    """
    if not _acquire_gap_lock(db):
        logging.getLogger("stargate").info("gap detections status=skipped_busy")
        return

    from api.routers._shared import _load_latest_babylon
    from datetime import datetime, timezone
    from events.models import Event as BusEvent

    babylon = _load_latest_babylon()
    created = 0
    refreshed = 0
    now = datetime.now(timezone.utc)
    pending_events = []

    def _record(kind, identity_parts, *, outcome="fail", failure_class=None,
                emit=True, **kwargs):
        """Create/refresh one episode; queue a bus event on first creation.

        One event per episode (not per cycle) keeps the bus, Kafka, and the
        DeepField forwarder spam-free while making every lifecycle episode
        visible downstream as evaluation.passed / evaluation.failed.
        """
        nonlocal created, refreshed
        run_id = _gap_episode_run_id(kind, *identity_parts)
        result = _upsert_gap_record(
            db, run_id=run_id, now=now, outcome=outcome,
            failure_class=failure_class, **kwargs
        )
        if result == "created":
            created += 1
            if emit:
                pending_events.append(BusEvent(
                    event_type="evaluation.passed" if outcome == "pass" else "evaluation.failed",
                    run_id=run_id,
                    stage_id=kwargs.get("stage_id"),
                    lab_code=kwargs.get("lab_code"),
                    cluster_name=kwargs.get("cluster_name"),
                    outcome=outcome,
                    failure_class=failure_class,
                    message=kwargs.get("message", ""),
                ))
        else:
            refreshed += 1

    # Stuck teardowns — resolve via the reclamation outcome contract so an
    # explicit destroy failure (destroy-failed/destroy-error) is classified
    # as destroy_failed, not conflated with a destroy that is merely stuck.
    RECLAMATION_CLASSES = {
        ReclamationOutcome.DESTROY_FAILED: "destroy_failed",
        ReclamationOutcome.DESTROY_STALLED: "teardown_stuck",
    }
    stuck = babylon.get("stuck_teardowns", {}).get("stuck", [])
    for s in stuck:
        ns = s.get("namespace", s.get("anarchy_subject", ""))
        if not ns:
            continue
        outcome = resolve_reclamation_outcome({
            # Presence in the stuck list means collection succeeded and the
            # subject has been in a destroy state at least the threshold.
            "collection_ok": True,
            "state_is_destroy_failed": s.get("state") in ("destroy-failed", "destroy-error"),
            "destroy_stalled": True,
        })
        _record(
            "teardown",
            (s.get("anarchy_subject", ""), ns, s.get("cluster", ""), s.get("state", "")),
            stage_id="destroy-complete",
            lab_code=ns,
            cluster_name=s.get("cluster", ""),
            failure_class=RECLAMATION_CLASSES.get(outcome, "teardown_stuck"),
            message=f"AnarchySubject {s.get('anarchy_subject', '')} stuck in {s.get('state', '')} for {s.get('age_hours', 0)}h",
        )

    # AAP destroy-job successes — reclamation completions with explicit job
    # outcomes. Previously successful destroy jobs were counted in AAP metrics
    # only, never recorded; the warm AAP cache already carries them.
    try:
        import api.routers._shared as _shared_mod
        aap_events = ((getattr(_shared_mod, "_aap_cache", None) or {}).get("data") or {}).get("recent_events", [])
    except Exception:
        aap_events = []
    for event in aap_events:
        if event.get("type") != "destroy" or event.get("outcome") != "success":
            continue
        # Route through the contract so the success definition stays in one
        # place (destroy_job_succeeded is the primary RECLAIMED evidence).
        if resolve_reclamation_outcome(
            {"collection_ok": True, "destroy_job_succeeded": True}
        ) != ReclamationOutcome.RECLAIMED:
            continue
        job_id = str(event.get("job_id") or "")
        lab_code = event.get("lab_code") or event.get("catalog_item") or ""
        namespaces = [ns for ns in (event.get("namespaces") or []) if ns]
        # Lifecycle identity: the destroy job names the namespace(s) it tore
        # down, and that namespace is the key the investigations evaluate
        # (measured 2026-12-14: 16 of 69 teardown-shaped TRANSIENT rows had a
        # successful destroy job naming their exact namespace, while none
        # joined through the catalog-item key). Record one episode and one
        # resolution per namespace. Fall back to the catalog key only when
        # the job names no namespace, so one job never counts twice.
        #
        # A job with neither keeps the row it already produced under
        # "unknown" — that is pre-existing behaviour and outside this change.
        lifecycle_keys = namespaces or [lab_code or "unknown"]
        if not job_id and not lab_code and not namespaces:
            continue
        for ns in lifecycle_keys:
            _record(
                "reclaim",
                (job_id, ns, event.get("catalog_item", "")),
                stage_id="destroy-complete",
                lab_code=ns,
                cluster_name="",
                outcome="pass",
                failure_class=None,
                message=f"AAP destroy job {job_id} for {ns} succeeded (reclamation-outcome/v1: reclaimed)",
            )
            # The lifecycle ground truth (investigation 2612's named remedy):
            # every RECLAIMED observation writes a resolution record so the
            # evaluator can distinguish absence-by-teardown from
            # absence-by-breakage, and the feedback loops get the closure.
            try:
                repository.record_reclamation_resolution(
                    db,
                    lab_code=ns,
                    cluster=event.get("cluster") or "",
                    source="aap_destroy_job",
                    source_ref=(
                        f"{job_id}:{ns}" if namespaces else (job_id or event.get("source_event_id") or "")
                    ),
                )
            except Exception as exc:
                logging.getLogger("stargate").warning(
                    "reclamation resolution record failed: %s", exc)

    # Resource leaks — orphaned PVs bound to deleted namespaces are
    # reclamation outcomes (destroy-complete stage per the rubric).
    leaks = babylon.get("resource_leaks", {}).get("orphaned_pvs", [])
    for lk in leaks:
        ns = lk.get("bound_to_namespace", "")
        if not ns:
            continue
        _record(
            "pvleak",
            (lk.get("pv_name", ""), ns),
            stage_id="destroy-complete",
            lab_code=ns,
            cluster_name="",
            failure_class="resource_leak_pv",
            message=f"Orphaned PV {lk.get('pv_name', '')} ({lk.get('capacity', '?')}) bound to deleted namespace",
        )

    # Operator health
    unhealthy = babylon.get("operator_health", {}).get("unhealthy", [])
    for op in unhealthy:
        ns = op.get("namespace", "")
        if not ns:
            continue
        issues_str = ", ".join(op.get("issues", []))
        _record(
            "operator",
            (op.get("pod", ""), ns),
            stage_id="cluster-health",
            lab_code=ns,
            cluster_name="",
            failure_class="operator_unhealthy",
            message=f"Pod {op.get('pod', '')} in {ns}: {issues_str}",
        )

    # WorkshopProvision health. Query failures are findings too: zero is only
    # healthy when the Babylon API explicitly returned a successful empty list.
    provisions = babylon.get("workshops", {}).get("workshop_provisions", {})
    query = provisions.get("query", {})
    if query and not query.get("ok", False):
        _record(
            "wpcrd",
            ("workshop_provision",),
            stage_id="provisioning",
            lab_code="babylon-prod",
            cluster_name="babylon",
            failure_class="workshop_provision_crd_unavailable",
            message=f"WorkshopProvision collection failed: {query.get('error', 'unknown error')}",
        )
    # WorkshopProvision successes — first-class provisioning success records
    # (previously only counted in state_counts, never persisted or evented).
    for item in provisions.get("succeeded", []):
        name = item.get("name", "")
        namespace = item.get("namespace", "")
        if not name and not namespace:
            continue
        _record(
            "wp-success",
            (namespace, name),
            stage_id="provisioning",
            lab_code=item.get("catalog_item") or item.get("owner") or name or "babylon-prod",
            cluster_name="babylon",
            outcome="pass",
            failure_class=None,
            message=f"WorkshopProvision {namespace}/{name} Ready=True (provisioning-outcome/v1: succeeded)",
        )
    for finding in provisions.get("findings", []):
        name = finding.get("name", "")
        namespace = finding.get("namespace", "")
        reason = finding.get("reason", "")
        detail = finding.get("message", "")
        _record(
            "wp",
            (finding.get("failure_class", "workshop_provision_failed"), namespace, name),
            stage_id="provisioning",
            lab_code=finding.get("catalog_item") or finding.get("owner") or name or "babylon-prod",
            cluster_name="babylon",
            failure_class=finding.get("failure_class", "workshop_provision_failed"),
            message=(
                f"WorkshopProvision {namespace}/{name}: {reason} {detail} "
                f"(generation={finding.get('generation')}, "
                f"observedGeneration={finding.get('observed_generation')}, "
                f"age={finding.get('age_hours')}h)"
            ).strip(),
            criteria_results={"workshop_provision": finding},
        )

    if created or refreshed:
        db.commit()
        logging.getLogger("stargate").info(
            "Gap detections: %d evaluation records created, %d refreshed", created, refreshed
        )
        # Emit one bus event per newly created episode — records are durable
        # first, then the bus fans out to nanoagents, Kafka, and DeepField.
        for event in pending_events:
            try:
                _event_bus.emit(event)
            except Exception as exc:
                logging.getLogger("stargate").warning("Gap event emission failed: %s", exc)
    else:
        # Release the advisory transaction lock when nothing was written.
        db.rollback()


def _auto_resolve_incidents(db):
    """Auto-resolve Deepfield incidents when the underlying failure is no longer present."""
    from db.models import PendingAction, EvaluationRecord
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import func

    pending = db.query(PendingAction).filter(
        PendingAction.proposed_by == "deepfield",
        PendingAction.status == "pending",
    ).all()

    resolved_count = 0
    for inc in pending:
        ns = inc.target
        fc = (inc.parameters or {}).get("failure_class", "")
        if not ns:
            continue

        one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        thirty_min_ago = datetime.now(timezone.utc) - timedelta(minutes=30)

        # Check 1: has this namespace had a passing evaluation recently?
        recent_pass = db.query(EvaluationRecord.id).filter(
            EvaluationRecord.lab_code == ns,
            EvaluationRecord.outcome == "pass",
            EvaluationRecord.evaluated_at > one_hour_ago,
        ).first()

        # Check 2: has the failure class stopped appearing?
        recent_fail = db.query(EvaluationRecord.id).filter(
            EvaluationRecord.lab_code == ns,
            EvaluationRecord.failure_class == fc,
            EvaluationRecord.outcome == "fail",
            EvaluationRecord.evaluated_at > one_hour_ago,
        ).first()

        # Check 3: namespace disappeared (no evals in 30 min = recycled).
        # Outcome-conditional (phase 5.2): a FAILED reclamation episode
        # (destroy_failed, teardown_stuck, resource_leak_pv) means the
        # teardown did not complete — disappearance does not resolve the
        # incident; it points at the failed teardown. Only a workload with
        # no failed-destroy record counts as recycled.
        ns_gone = False
        if not recent_pass and not recent_fail:
            latest = db.query(func.max(EvaluationRecord.evaluated_at)).filter(
                EvaluationRecord.lab_code == ns,
            ).scalar()
            if latest:
                latest_tz = latest.replace(tzinfo=timezone.utc) if latest.tzinfo is None else latest
                if latest_tz < thirty_min_ago:
                    failed_reclamation = db.query(EvaluationRecord.id).filter(
                        EvaluationRecord.lab_code == ns,
                        EvaluationRecord.stage_id == "destroy-complete",
                        EvaluationRecord.outcome == "fail",
                        EvaluationRecord.evaluated_at > datetime.now(timezone.utc) - timedelta(days=7),
                    ).first()
                    if failed_reclamation:
                        # Namespace gone but the destroy failed: keep the
                        # incident open — the reclamation is the finding.
                        continue
                    ns_gone = True

        should_resolve = (recent_pass and not recent_fail) or ns_gone
        if should_resolve:
            inc.status = "auto_resolved"
            inc.reviewed_at = datetime.now(timezone.utc)
            inc.reviewed_by = "shadow_mode"
            reason = "namespace_recycled — no longer producing evaluations" if ns_gone else "failure no longer present"
            params = dict(inc.parameters or {})
            params["dismiss_reason"] = f"auto_resolved — {reason}"
            inc.parameters = params
            resolved_count += 1

            if fc:
                try:
                    from db.repository import record_resolution
                    proposed_at = inc.proposed_at or inc.reviewed_at
                    record_resolution(
                        db=db,
                        lab_code=ns,
                        cluster=(inc.parameters or {}).get("cluster", ""),
                        failure_class=fc,
                        failing_eval_id=None,
                        resolved_eval_id=None,
                        detected_at=proposed_at,
                        resolved_at=datetime.now(timezone.utc),
                    )
                except Exception:
                    pass

    if resolved_count > 0:
        db.commit()
        import logging
        logging.getLogger("stargate").info("Auto-resolved %d Deepfield incidents", resolved_count)


_INVESTIGATION_SCAN_LOCK_ID = 1398032201
_INVESTIGATION_WORKER_LOCK_ID = 1398032202


def _try_acquire_investigation_scan_lock(db):
    """Acquire a PostgreSQL lock on a dedicated connection for the scan."""
    if db.bind.dialect.name != "postgresql":
        return True
    from sqlalchemy import text
    connection = db.get_bind().connect()
    acquired = bool(connection.execute(
        text("SELECT pg_try_advisory_lock(:lock_id)"),
        {"lock_id": _INVESTIGATION_SCAN_LOCK_ID},
    ).scalar())
    if not acquired:
        connection.close()
        return None
    return connection


def _release_investigation_lock(lock_connection, lock_id: int) -> None:
    if lock_connection is True:
        return
    from sqlalchemy import text
    try:
        lock_connection.execute(
            text("SELECT pg_advisory_unlock(:lock_id)"),
            {"lock_id": lock_id},
        )
    finally:
        lock_connection.close()


def _release_investigation_scan_lock(db, lock_connection) -> None:
    _release_investigation_lock(lock_connection, _INVESTIGATION_SCAN_LOCK_ID)


def _release_investigation_worker_lock(db, lock_connection) -> None:
    _release_investigation_lock(lock_connection, _INVESTIGATION_WORKER_LOCK_ID)


def _try_acquire_investigation_worker_lock(db):
    """Elect one API replica to process the investigation queue for this tick."""
    if db.bind.dialect.name != "postgresql":
        return True
    from sqlalchemy import text
    connection = db.get_bind().connect()
    acquired = bool(connection.execute(
        text("SELECT pg_try_advisory_lock(:lock_id)"),
        {"lock_id": _INVESTIGATION_WORKER_LOCK_ID},
    ).scalar())
    if not acquired:
        connection.close()
        return None
    return connection


def _investigation_queue_loop():
    """Scan for stuck/anomalous RHDP namespaces and run queued investigations."""
    import time as _ti
    import uuid
    logger = logging.getLogger("stargate.investigations")
    _ti.sleep(45)
    logger.info("Investigation queue loop starting")
    _scan_counter = 0
    while not _shutdown_event.is_set():
        try:
            from db.database import get_session_factory
            from db import repository
            factory = get_session_factory()
            db = factory()
            worker_lock = _try_acquire_investigation_worker_lock(db)
            if not worker_lock:
                db.close()
                _shutdown_event.wait(60)
                continue
            try:
                # Every 5th tick (~5 min): scan for sandbox namespaces that need investigation
                _scan_counter += 1
                if _scan_counter % 5 == 0:
                    lock_connection = _try_acquire_investigation_scan_lock(db)
                    if lock_connection:
                        try:
                            _scan_for_investigations(db, logger)
                        finally:
                            _release_investigation_scan_lock(db, lock_connection)
                    else:
                        logger.info("Investigation scan skipped: another replica holds the scan lock")

                # Every 360th tick (~6 hours): run one proof cycle for the stalest failure class
                if _scan_counter % 360 == 0:
                    _run_proof_sweep(db, logger)

                # Fail any investigations stuck in 'running' for > 5 minutes
                from db.models import InvestigationRecord as _IR
                from datetime import datetime, timedelta, timezone
                stuck_cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
                stuck = db.query(_IR).filter(_IR.status == "running", _IR.started_at < stuck_cutoff).all()
                for s in stuck:
                    repository.fail_investigation(db, s.job_id, "Stuck: exceeded 5 minute wall time")
                    logger.warning("Failed stuck investigation %s", s.job_id)

                # Process queued investigations in parallel
                queued = repository.get_queued_investigations(db, limit=5)
                if queued:
                    import concurrent.futures
                    def _run_one(rec):
                        from db.database import get_session_factory as _gsf
                        _db = _gsf()()
                        try:
                            from tasks.maintenance import _run_single_investigation
                            _run_single_investigation(rec, _db)
                            return rec.job_id, "ok", None
                        except Exception as e:
                            return rec.job_id, "error", str(e)
                        finally:
                            _db.close()
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(len(queued), 4))
                    try:
                        futures = {pool.submit(_run_one, r): r for r in queued}
                        try:
                            for f in concurrent.futures.as_completed(futures, timeout=300):
                                rec = futures[f]
                                try:
                                    job_id, status, err = f.result()
                                    if status == "ok":
                                        logger.info("Investigation %s completed", job_id)
                                    else:
                                        repository.fail_investigation(db, job_id, err or "unknown error")
                                        logger.warning("Investigation %s failed: %s", job_id, err)
                                except Exception as e:
                                    repository.fail_investigation(db, rec.job_id, str(e))
                                    logger.warning("Investigation %s exception: %s", rec.job_id, e)
                        except concurrent.futures.TimeoutError:
                            # as_completed raises this from the iterator, not from
                            # f.result(), so the per-future handler above can never
                            # catch it. The old code let it fall through to the
                            # outer `except Exception`, which logged at DEBUG and
                            # left the batch's status ambiguous. Say plainly what is
                            # still running; the stuck sweeper fails it on a later
                            # tick if it never finishes.
                            still_running = [r.job_id for f, r in futures.items() if not f.done()]
                            logger.warning(
                                "Investigation batch exceeded 300s; %d still running (%s) — "
                                "leaving them to the stuck sweeper",
                                len(still_running), ", ".join(still_running[:5]),
                            )
                    finally:
                        # Never block the queue loop on threads that outlived the
                        # batch timeout. They finish into complete_investigation,
                        # which refuses to overwrite a row already failed.
                        pool.shutdown(wait=False)
            finally:
                _release_investigation_worker_lock(db, worker_lock)
                db.close()
        except Exception as e:
            logger.debug("Investigation queue tick failed: %s", e)
        _ti.sleep(60)


#: Row cap for one investigation scan tick. A safety valve, not a sample.
_SCAN_ROW_LIMIT = 5000


def _scan_for_investigations(db, logger):
    """Find currently-failing sandbox namespaces and queue one investigation per lab."""
    import uuid
    from collections import Counter
    from datetime import datetime, timedelta, timezone
    from db.models import EvaluationRecord
    from db import repository
    from engine.attention_classifier import should_auto_investigate

    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
        max_per_scan = int(os.environ.get("STARGATE_INVESTIGATE_MAX_PER_SCAN", "10"))

        # Read rows, aggregate here. `string_agg(DISTINCT failure_class, ',')`
        # with no ORDER BY sorts by value, so `failure_classes[0]` was the
        # alphabetically first class, not the dominant one — a namespace failing
        # mostly `service_has_no_endpoints` was judged as `datavolume_failed`,
        # and that class keyed the entire gate. Counting in Python also yields
        # the stage each class came from, which the same-criterion pass
        # override needs; neither is expressible in the old aggregate.
        # The 2h failure window held 155 rows across 46 namespaces when measured
        # on 2026-12-18, so the row cap is a safety valve, not sampling.
        window_rows = db.query(
            EvaluationRecord.lab_code,
            EvaluationRecord.cluster_name,
            EvaluationRecord.stage_id,
            EvaluationRecord.failure_class,
            EvaluationRecord.id,
        ).filter(
            EvaluationRecord.outcome == "fail",
            EvaluationRecord.failure_class.isnot(None),
            EvaluationRecord.lab_code.isnot(None),
            lab_code_filter(EvaluationRecord.lab_code),
            EvaluationRecord.evaluated_at >= cutoff,
        ).order_by(EvaluationRecord.id.desc()).limit(_SCAN_ROW_LIMIT).all()

        grouped = {}
        for lab_code, cluster, stage_id, failure_class, eval_id in window_rows:
            entry = grouped.setdefault(
                (lab_code, cluster or ""),
                {"counts": Counter(), "stage": {}, "eval_id": {}},
            )
            entry["counts"][failure_class] += 1
            # Newest row wins: that is the class the namespace is failing now,
            # and the evaluation the investigation should attach to.
            if eval_id > entry["eval_id"].get(failure_class, 0):
                entry["eval_id"][failure_class] = eval_id
                entry["stage"][failure_class] = stage_id

        # Most-failing namespaces first. The old order was whatever the group-by
        # produced, so with max_per_scan=10 the ten considered were arbitrary.
        candidates = sorted(
            grouped.items(),
            key=lambda kv: (-sum(kv[1]["counts"].values()), kv[0][0], kv[0][1]),
        )

        queued = 0
        for (lab_code, cluster), entry in candidates:
            ranked = sorted(entry["counts"].items(), key=lambda kv: (-kv[1], kv[0]))
            top_fc = ranked[0][0]
            stage_id = entry["stage"].get(top_fc) or ""

            # Check attention + dedup (should_auto_investigate handles namespace-level dedup)
            should, reason, att = should_auto_investigate(
                db, lab_code, top_fc, cluster, stage_id=stage_id,
            )
            if not should:
                logger.info("Scan skip %s/%s: %s", lab_code, top_fc, reason)
                continue

            job_id = f"auto-{uuid.uuid4().hex[:8]}"
            all_fcs = ", ".join(fc for fc, _ in ranked[:5])
            repository.create_investigation(
                db, job_id=job_id, lab_code=lab_code,
                cluster=cluster, failure_class=all_fcs,
                trigger_type=f"auto_{att}" if att else "auto",
                triggering_eval_id=entry["eval_id"].get(top_fc),
            )
            queued += 1
            logger.info("Auto-investigation queued: %s for %s [%s] (%s)", job_id, lab_code, all_fcs, reason)
            if queued >= max_per_scan:
                break
        if queued:
            logger.info("Scan queued %d investigations", queued)
    except Exception as e:
        logger.warning("Investigation scan failed: %s", e)


def _run_proof_sweep(db, logger):
    """Run one proof cycle for the stalest untested/oldest failure class."""
    try:
        from engine.proof_tracker import ProofTracker
        from engine.failure_injector import INJECTORS
        from engine.proof_orchestrator import run_proof_cycle
        from api.routers._shared import EXECUTOR_KUBECONFIG

        if not EXECUTOR_KUBECONFIG:
            return

        tracker = ProofTracker()
        matrix = tracker.get_matrix()
        fc_map = matrix.get("failure_classes", {})

        untested = [fc for fc in INJECTORS if fc_map.get(fc, {}).get("status", "UNTESTED") == "UNTESTED"]
        if untested:
            target = untested[0]
        else:
            by_age = sorted(
                ((fc, fc_map.get(fc, {}).get("last_run")) for fc in INJECTORS),
                key=lambda x: x[1] or "",
            )
            target = by_age[0][0] if by_age else None

        if not target:
            return

        logger.info("Proof sweep: running cycle for %s", target)
        run_proof_cycle(failure_class=target, kubeconfig=EXECUTOR_KUBECONFIG, mode="manual", db=db)
        logger.info("Proof sweep: %s completed", target)
    except Exception as e:
        logger.warning("Proof sweep failed: %s", e)


def _babylon_collection_loop():
    """Collect Babylon control plane data every 3 minutes."""
    import time as _tb
    import concurrent.futures
    _tb.sleep(30)
    logger = logging.getLogger("stargate")
    while not _shutdown_event.is_set():
        try:
            from cli.babylon_worker import run_collection
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(run_collection)
                results = future.result(timeout=150)
            prov = results.get("provisioning", {})
            pools = results.get("pools", {})
            logger.info(
                "Babylon collect: %d subjects, %d pools, %d lab mappings",
                prov.get("total", 0), pools.get("total_pools", 0),
                len(results.get("summit_mapping", results.get("lab_mapping", {})))
            )
        except concurrent.futures.TimeoutError:
            logger.warning("Babylon collection timed out after 150s")
        except Exception as e:
            logger.warning("Babylon collection failed: %s", e)
        _shutdown_event.wait(180)


def _corpus_mining_loop():
    """Run corpus miners every 30 minutes to build the failure knowledge base."""
    if _shutdown_event.wait(60):
        return
    logger = logging.getLogger("stargate")
    while not _shutdown_event.is_set():
        try:
            from engine.corpus_runner import run_all_miners
            from db.database import background_session
            with background_session() as db:
                result = run_all_miners(db=db)
            logger.info(
                "Corpus mining: %d findings from %d sources, %d total classes",
                result["total_findings"], len(result["by_source"]), result["total_failure_classes"],
            )
        except Exception as e:
            logger.warning("Corpus mining failed: %s", e)
        _shutdown_event.wait(1800)


def _llm_health_loop():
    """Probe LLM gateway health on a schedule (default 15m).

    Activated by the presence of gateway targets (STARGATE_LLM_HEALTH_TARGETS
    or the primary STARGATE_LITELLM_URL/KEY) — no separate flag to forget.
    Evaluations are deduped per gateway-hour, so the history is hourly while
    alert freshness follows the probe interval.
    """
    import time as _tl
    _tl.sleep(60)  # let startup settle before the first probe
    logger = logging.getLogger("stargate")
    interval = int(os.environ.get("STARGATE_LLM_HEALTH_INTERVAL_SECONDS", "900"))
    while not _shutdown_event.is_set():
        try:
            from collectors.llm_health import _targets, run_health_check
            if not _targets():
                logger.debug("llm-health loop: no targets configured, sleeping")
            else:
                from db.database import background_session
                with background_session() as db:
                    report = run_health_check(db, force=True)
                logger.info(
                    "LLM health: %d endpoints, %d failing (%d config-invalid), %d evaluations recorded",
                    report.get("models_probed", 0), report.get("failing", 0),
                    report.get("config_invalid", 0), report.get("evaluations_recorded", 0),
                )
        except Exception as e:  # noqa: BLE001 — the loop must survive probe failures
            logger.warning("LLM health loop failed: %s", e)
        _shutdown_event.wait(interval)


def _dependency_health_loop():
    """Probe external dependencies (SSO, api.openshift.com, registry) every 5m.

    Validated by the Oct 14/21 2026 incidents: SSO 5xx crashed provisions
    downstream while nothing watched the dependency itself. Explicitly
    disabled by setting STARGATE_DEPENDENCY_HEALTH_TARGETS to an empty list.
    """
    import time as _td
    _td.sleep(90)  # settle after the LLM probe to stagger startup load
    logger = logging.getLogger("stargate")
    interval = int(os.environ.get("STARGATE_DEPENDENCY_HEALTH_INTERVAL_SECONDS", "300"))
    while not _shutdown_event.is_set():
        try:
            from collectors.dependency_health import _targets, run_health_check
            if not _targets():
                logger.debug("dependency-health loop: disabled (empty target list)")
            else:
                from db.database import background_session
                with background_session() as db:
                    report = run_health_check(db, force=True)
                logger.info(
                    "Dependency health: %d dependencies, %d failing, %d evaluations recorded",
                    report.get("dependencies_probed", 0), report.get("failing", 0),
                    report.get("evaluations_recorded", 0),
                )
        except Exception as e:  # noqa: BLE001 — the loop must survive probe failures
            logger.warning("Dependency health loop failed: %s", e)
        _shutdown_event.wait(interval)


def _credential_health_loop():
    """Verify StarGate's own credentials every 15 minutes.

    Reachability probes treat a 401 as a pass, so a revoked token looked
    healthy until something downstream broke. This exercises each credential
    against its own service and records evaluations (stage credential-health).
    """
    import time as _tc
    _tc.sleep(120)  # stagger behind the dependency probe
    logger = logging.getLogger("stargate")
    interval = int(os.environ.get("STARGATE_CREDENTIAL_HEALTH_INTERVAL_SECONDS", "900"))
    while not _shutdown_event.is_set():
        try:
            from collectors.credential_health import run_credential_check
            if os.environ.get("STARGATE_CREDENTIAL_HEALTH_ENABLED", "true").lower() != "true":
                logger.debug("credential-health loop: disabled")
            else:
                from db.database import background_session
                with background_session() as db:
                    report = run_credential_check(db=db, force=True)
                logger.info(
                    "Credential health: %d credentials, %d rejected, %d degraded, %d evaluations recorded",
                    report.get("credentials_probed", 0), report.get("failing", 0),
                    report.get("degraded", 0), report.get("evaluations_recorded", 0),
                )
        except Exception as e:  # noqa: BLE001 — the loop must survive probe failures
            logger.warning("Credential health loop failed: %s", e)
        _shutdown_event.wait(interval)


def _rotation_sync_loop():
    """Pull the Turkey Vulture epic from Jira every 30 minutes.

    Jira is the source of truth for the work plan, so the rotation page never
    queries it on a page load — this loop writes one row per provider per day
    and the page reads those rows. No-ops when Jira is unconfigured, so a
    deployment without STARGATE_JIRA_* simply shows the explicit empty state.
    """
    import time as _tr
    _tr.sleep(150)  # stagger behind the credential probe
    logger = logging.getLogger("stargate")
    interval = int(os.environ.get("STARGATE_ROTATION_SYNC_INTERVAL_SECONDS", "1800"))
    while not _shutdown_event.is_set():
        try:
            if os.environ.get("STARGATE_ROTATION_SYNC_ENABLED", "true").lower() != "true":
                logger.debug("rotation-sync loop: disabled")
            else:
                from collectors.rotation_sync import jira_configured, sync
                if not jira_configured():
                    logger.debug("rotation-sync loop: Jira not configured, sleeping")
                else:
                    from db.database import background_session
                    with background_session() as db:
                        report = sync(db)
                    logger.info(
                        "Rotation sync: %d issues, %d providers for %s",
                        report.get("issues", 0), report.get("providers", 0),
                        report.get("date"),
                    )
        except Exception as e:  # noqa: BLE001 — the loop must survive Jira outages
            logger.warning("Rotation sync loop failed: %s", e)
        _shutdown_event.wait(interval)


def _auto_start_scanner():
    """Auto-start scanner after a short delay so the API is ready."""
    import time as _ts
    _ts.sleep(10)
    logger = logging.getLogger("stargate")
    try:
        from api.routers._shared import _scheduler_lock
        import api.routers._shared as _shared
        with _scheduler_lock:
            if _shared._scheduler is not None:
                return
            from cli.scheduler import Scheduler
            from cli.scan import load_clusters
            clusters = load_clusters()
            if not clusters:
                logger.info("Scanner auto-start: no clusters configured")
                return
            api_url = os.environ.get("STARGATE_API_URL", "http://localhost:8090")
            _shared._scheduler = Scheduler(clusters=clusters, api_url=api_url)
            available, unavailable = _shared._scheduler.start()
            logger.info(f"Scanner auto-started: {len(available)} clusters available, {len(unavailable)} unavailable")
    except Exception as e:
        logger.warning(f"Scanner auto-start failed: {e}")


def _warm_caches():
    """Pre-fetch external API caches so first page load is fast."""
    logger = logging.getLogger("stargate")
    try:
        from api.routers._shared import _fetch_labagator_labs, _fetch_labagator_sessions, _fetch_demolition_sessions
        with diagnostic_stage("warm.inventory"):
            _fetch_labagator_labs()
            _fetch_labagator_sessions()
            _fetch_demolition_sessions()
        logger.info("Cache warm: labagator + demolition")
    except Exception as e:
        logger.debug(f"Cache warm failed: {e}")
    try:
        from collectors.aap.collect_aap import collect_aap_jobs
        import api.routers._shared as _shared
        import time as _tc
        if not hasattr(_shared, '_aap_cache'):
            _shared._aap_cache = {"data": {}, "ts": 0.0}
        with diagnostic_stage("warm.aap_collection"):
            _shared._aap_cache["data"] = collect_aap_jobs()
        _shared._aap_cache["ts"] = _tc.time()
        from engine.functional_alignment import gate_enabled, ingest_aap_collection_status, ingest_aap_failures
        if gate_enabled("source_ingestion"):
            from db.database import background_session
            with diagnostic_stage("warm.aap_ingestion"), background_session() as _db:
                ingest_aap_failures(_db, _shared._aap_cache["data"].get("recent_events", _shared._aap_cache["data"].get("recent_failures", [])))
                ingest_aap_collection_status(_db, _shared._aap_cache["data"].get("collection_status", []))
        logger.info("Cache warm: AAP")
    except Exception as e:
        logger.debug(f"Cache warm AAP failed: {e}")
    try:
        from db.database import background_session
        from api.routers.dashboard import dashboard_summit
        with diagnostic_stage("warm.summit"), background_session() as db:
            dashboard_summit(db=db, include_all=False)
        logger.info("Cache warm: summit dashboard pre-built")
    except Exception as e:
        logger.debug(f"Cache warm summit failed: {e}")


@app.on_event("shutdown")
def on_shutdown():
    _shutdown_event.set()
    # Let in-flight consumer deliveries finish (bounded) before the process
    # goes away — they are best-effort but a 3s grace is cheaper than losing
    # a forward whose event is already persisted.
    try:
        if not _event_bus.flush(timeout=3.0):
            _stargate_logger.warning(
                "Event consumer deliveries still in flight at shutdown"
            )
    except Exception as e:  # noqa: BLE001 — shutdown must not raise
        _stargate_logger.warning(f"Event bus flush at shutdown failed: {e}")
    logging.getLogger("stargate").info("Shutting down — stopping MV refresh, closing DB pool")


def _mv_refresh_loop():
    """Background thread to refresh materialized views and check scanner health every 60 seconds."""
    _stargate_logger.info("MV refresh thread starting")
    _time.sleep(5)
    try:
        from api.routers._shared import _load_latest_scan
    except Exception as e:
        _stargate_logger.warning(f"MV refresh: failed to import _load_latest_scan: {e}")
        return
    from datetime import datetime, timezone
    logger = _stargate_logger
    last_snapshot_cleanup = 0.0
    while not _shutdown_event.is_set():
        db = None
        try:
            from db.database import get_session_factory
            factory = get_session_factory()
            db = factory()
            with diagnostic_stage("refresh.clusters"):
                repository.refresh_cluster_summary(db)
            with diagnostic_stage("refresh.pipeline"):
                repository.refresh_pipeline_stages(db)
            with diagnostic_stage("refresh.labs"):
                repository.refresh_lab_eval_summary(db)
            # The lab detail page's identity lookup. Cheaper than the three
            # above and read on every visit, so it refreshes on the same cycle.
            with diagnostic_stage("refresh.lab_identities"):
                repository.refresh_lab_identity_index(db)
            try:
                from api.investigation_metrics import refresh as refresh_investigation_metrics
                with diagnostic_stage("refresh.investigation_metrics"):
                    refresh_investigation_metrics(db)
            except Exception as e:
                logger.debug(f"Investigation metrics refresh skipped: {e}")
            try:
                from api.contracts import record_source_fetch
                record_source_fetch("stargate_db")
            except Exception:
                pass
            try:
                from engine.learner import apply_feedback
                apply_feedback(db)
            except Exception as e:
                logger.debug(f"Calibration refresh skipped: {e}")
            try:
                from engine.auto_llm import run_auto_analysis
                result = run_auto_analysis(db)
                if result.get("classified", 0) > 0:
                    logger.info(f"Auto-LLM: classified {result['classified']} failures")
            except Exception as e:
                logger.debug(f"Auto-LLM skipped: {e}")
            try:
                from engine.lab_mapper import refresh_lab_mappings
                refresh_lab_mappings(db)
            except Exception as e:
                logger.debug(f"Lab mapping refresh skipped: {e}")
            try:
                from engine.notifications import check_and_notify
                check_and_notify(db)
            except Exception as e:
                logger.debug(f"Notifications skipped: {e}")
            if _time.monotonic() - last_snapshot_cleanup >= 3600:
                retention_days = int(os.environ.get("STARGATE_SCAN_SNAPSHOT_RETENTION_DAYS", "7"))
                batch_size = int(os.environ.get("STARGATE_SCAN_SNAPSHOT_CLEANUP_BATCH", "1000"))
                deleted = repository.cleanup_old_scan_snapshots(
                    db, days=retention_days, batch_size=batch_size,
                )
                last_snapshot_cleanup = _time.monotonic()
                if deleted:
                    logger.info("Expired scan snapshots deleted: %d", deleted)
                # Run-detail retention (evidence/evaluations/stages/runs
                # cascade) and GeoLux pipeline retention. Bounded drain so a
                # large backlog (Nov 2026: evidence at 70.5M rows) clears
                # over hours without unbounded transactions.
                run_retention_days = int(os.environ.get("STARGATE_RUN_RETENTION_DAYS", "90"))
                if run_retention_days > 0:
                    max_batches = int(os.environ.get("STARGATE_RETENTION_MAX_BATCHES", "20"))
                    total = 0
                    for _ in range(max_batches):
                        deleted = repository.cleanup_old_runs(db, days=run_retention_days)
                        total += deleted
                        if not deleted:
                            break
                    if total:
                        logger.info("Run detail older than %dd deleted: %d rows", run_retention_days, total)
                glx_retention_days = int(os.environ.get("STARGATE_GLX_RETENTION_DAYS", "60"))
                if glx_retention_days > 0:
                    total = 0
                    for _ in range(int(os.environ.get("STARGATE_RETENTION_MAX_BATCHES", "20"))):
                        deleted = repository.cleanup_old_glx(db, days=glx_retention_days)
                        total += deleted
                        if not deleted:
                            break
                    if total:
                        logger.info("GeoLux pipeline rows older than %dd deleted: %d", glx_retention_days, total)
                # Persist the advisory capacity forecast (authority gate,
                # A-track): every cycle saved so accuracy is measurable.
                try:
                    from api.routers.capacity import (
                        _upcoming_sessions, _resource_profiles, fleet_supply_vm_slots)
                    from contracts.capacity_forecast import build_capacity_forecast
                    from engine.capacity_projector import project_resource_demand
                    sessions = _upcoming_sessions(24)
                    projection = project_resource_demand(
                        sessions, _resource_profiles(), hours=24)
                    supply = fleet_supply_vm_slots(window_hours=48)
                    forecast = build_capacity_forecast(
                        projection,
                        supply_vm_slots=(supply or {}).get("vm_slots"),
                        window_hours=24)
                    coverage = forecast.get("coverage", {})
                    repository.save_capacity_forecast(
                        db,
                        generated_at=datetime.now(timezone.utc),
                        window_hours=24,
                        risk=forecast["risk"].value,
                        authority=forecast["authority"],
                        supply_vm_slots=(supply or {}).get("vm_slots"),
                        supply_basis=(supply or {}).get("basis"),
                        sessions_total=coverage.get("sessions_total", 0),
                        sessions_with_profiles=coverage.get("sessions_with_profiles", 0),
                        sessions_fallback=coverage.get("sessions_fallback", 0),
                        peak_hour=forecast.get("peak_hour"),
                        hourly=forecast.get("hourly"),
                    )
                except Exception as e:
                    logger.warning(f"Capacity forecast persist failed: {e}")
                # Database size budget: the PVC fills silently otherwise
                # (storage-health watches Ceph, not this volume).
                budget_gb = int(os.environ.get("STARGATE_DB_SIZE_BUDGET_GB", "60"))
                if budget_gb > 0 and db.get_bind().dialect.name == "postgresql":
                    from sqlalchemy import text as _sql_text
                    size_bytes = db.execute(
                        _sql_text("select pg_database_size(current_database())")
                    ).scalar() or 0
                    status, pct = repository.check_db_size_budget(size_bytes, budget_gb)
                    if status in ("warn", "critical"):
                        logger.warning(
                            "Database size %.1f%% of %dGB budget (%s)",
                            pct, budget_gb, status,
                        )
                        try:
                            from events.models import Event as _RetentionEvent
                            recent = {
                                (e.metadata or {}).get("check")
                                for e in _event_bus.history
                                if e.event_type == "db_capacity_degraded"
                            }
                            if status not in recent:
                                _event_bus.emit(_RetentionEvent(
                                    event_type="db_capacity_degraded",
                                    cluster_name="postgres",
                                    outcome="fail" if status == "critical" else "warn",
                                    failure_class="db_capacity",
                                    priority=9.0 if status == "critical" else 7.0,
                                    message=(
                                        f"Database at {pct:.0f}% of its {budget_gb}GB budget "
                                        f"({status}); retention windows may need tightening"
                                    ),
                                    metadata={"check": status, "pct": round(pct, 1)},
                                ))
                        except Exception as e:
                            logger.debug(f"DB capacity event emission skipped: {e}")
            # Keep the forecast caches warm on every cycle (both replicas
            # run this loop): the cold first hit cost 30s+ with the
            # AgnosticV clone wired (332 catalog YAMLs + 500 scan files).
            try:
                from api.routers.capacity import (  # noqa: E402
                    _resource_profiles,
                    fleet_supply_vm_slots,
                )
                _resource_profiles()
                fleet_supply_vm_slots(window_hours=48)
            except Exception as e:
                logger.debug("forecast cache warm skipped: %s", e)
            logger.info("MV refresh complete")
        except Exception as e:
            logger.warning(f"MV refresh failed: {e}")
        finally:
            if db is not None:
                try:
                    db.rollback()
                except Exception:
                    pass
                db.close()

        scans: list = []
        try:
            scans = _load_latest_scan()
            if scans:
                ts = scans[0].get("timestamp", "")
                if ts:
                    age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 60
                    if age_min > 15:
                        logger.warning(f"Scanner data is {age_min:.0f} minutes old — scanners may be stalled")
                    from api.metrics import scanner_clusters_healthy
                    healthy = sum(1 for s in scans if s.get("status") == "healthy")
                    scanner_clusters_healthy.set(healthy)
        except Exception as e:
            logger.debug(f"Scanner health check failed: {e}")

        # Outside the block above and outside the `if scans:` guard on purpose.
        # An unreadable or empty snapshot means we do not know any cluster's
        # state, and a gauge frozen at yesterday's verdict is a lie. Clearing
        # drops every series, which is exactly what StarGateClusterMissing
        # counts; its 20m `for` absorbs a transient read failure.
        _publish_cluster_health(scans)

        # Coverage is a snapshot property, not a DB measurement, so it is
        # published here rather than in tier3_freshness._publish: that path
        # only iterates clusters that still have live (pod-backed) namespaces,
        # which is exactly the set this has to see beyond.
        _publish_coverage(scans)

        # Tier-3 freshness is measured from `runs`, not from the snapshot the
        # block above reads: the snapshot only proves tier 1 ticked. Keep this
        # in its own session and its own try — the loop's session is closed.
        try:
            from api import tier3_freshness
            tier3_freshness.refresh(scans)
        except Exception as e:
            logger.warning(f"Tier-3 freshness check failed: {e}")

        # Runs last, against a directory both replicas write to. Anything it
        # raises used to escape the loop and silently end this thread, while
        # /health went on reporting the last measurement as ok.
        try:
            _cleanup_scan_history()
        except Exception:
            logger.exception("Scan-history cleanup failed; refresh loop continues")
        _shutdown_event.wait(60)


def _publish_cluster_health(scans: list) -> None:
    """Expose each cluster's tier-1 verdict as its own gauge series.

    ``scanner_clusters_healthy`` is a single count, so it cannot distinguish a
    cluster under capacity pressure from one that failed its scan — and until
    Nov 30 2026 a failed tick was recorded as "healthy" anyway. Two series per
    replica is the price of an alert that means something: 2=healthy,
    1=warning, 0=critical or error.

    Labels are cleared each cycle. A cluster that stops reporting therefore
    loses its series rather than freezing at its last value, which is what lets
    a count-based rule see it go missing. An empty list clears everything: if
    the snapshot could not be read, no cluster's state is known.
    """
    from api.metrics import cluster_health, cluster_last_scan
    from datetime import datetime, timezone

    verdicts = {"healthy": 2, "warning": 1}
    cluster_health.clear()
    cluster_last_scan.clear()
    for s in scans:
        name = s.get("cluster")
        if not name:
            continue
        cluster_health.labels(cluster=name).set(verdicts.get(s.get("status"), 0))

        # The snapshot's own scan time. `timestamp` is when the file was
        # written and is only a fallback for snapshots from a scanner that
        # predates `scanned_at`; the two diverge precisely when a cluster has
        # stopped scanning and the writer keeps re-emitting its last result.
        stamp = s.get("scanned_at") or s.get("timestamp")
        if not stamp:
            continue
        try:
            when = datetime.fromisoformat(str(stamp))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        cluster_last_scan.labels(cluster=name).set(when.timestamp())


def _publish_coverage(scans: list) -> None:
    """Expose how much of each cluster's lab fleet tier 3 cannot see.

    Tier 3 rotates through the scanner's pod-derived namespace list
    (``all_sandbox_namespaces``), so a lab namespace whose workloads are all
    stopped is never scanned. That is a legitimate state — a reservation
    nobody has started — but until 2026-12-03 it was indistinguishable from a
    healthy lab nobody needed to look at, because neither produced a run. On
    that date 272 of 1,197 lab namespaces fleet-wide were in that state, one
    of them for 15 days: ocpv06's ``sandbox-g84r9-ocp4-cluster`` had no run for
    a fortnight, no warning, and no trace in any log (docs/operating/cluster-fleet.md).

    Series are cleared each cycle and published only from snapshots that
    actually carry the measurement. A scanner that predates the field, or an
    inventory call that failed, must not report zero — that would claim the
    gap is closed exactly when it is unmeasurable.
    """
    from api.metrics import tier3_unobserved_namespaces

    tier3_unobserved_namespaces.clear()
    for s in scans:
        name = s.get("cluster")
        value = s.get("unobserved_namespaces")
        if not name or value is None:
            continue
        try:
            tier3_unobserved_namespaces.labels(cluster=name).set(int(value))
        except (TypeError, ValueError):
            continue


def _cleanup_scan_history(max_files: int = 500):
    """Remove old scan-history files, keeping the most recent.

    Sorts by MTIME. Found Nov 16 2026: the previous alphabetical sort
    deleted every babylon-*.json the moment the scheduler's scan-* files
    pushed the count past 500 — 'b' sorts before 's', so the worker's
    files were always the "oldest". The API's file path was silently
    dead; only the DB fallback kept it alive. Also: never touch files
    younger than an hour, whatever the count.
    """
    import time as _time
    from pathlib import Path as _P
    scan_dir = _P(__file__).parent.parent / "scan-history"
    if not scan_dir.exists():
        return
    _KEEP = {"proof-matrix.json", "shadow-state.json", "pipeline-rubric.json"}
    files = [f for f in scan_dir.glob("*.json") if f.name not in _KEEP]
    now = _time.time()

    def _mtime(f):
        try:
            return f.stat().st_mtime
        except OSError:
            return None

    # Both API replicas run this against the same directory, so a sibling can
    # unlink a file between glob() and stat(). Nov 30 2026 that raised
    # FileNotFoundError straight out of the refresh loop and killed the
    # thread on one replica for three days. A file that has already vanished
    # needs no cleanup, so drop it rather than raising.
    aged = [(f, _mtime(f)) for f in files]
    aged = [(f, m) for f, m in aged if m is not None]
    # age-sorted, oldest first; files younger than 1h are immune
    aged.sort(key=lambda pair: pair[1])
    files = [f for f, _ in aged]
    protected = [f for f, m in aged if now - m < 3600]
    eligible = [f for f, m in aged if now - m >= 3600]
    excess = len(files) - max_files
    if excess > 0:
        for f in eligible[:excess]:
            try:
                f.unlink()
            except Exception:
                pass
        _ = protected  # clarity: protected files are never deleted


# --- Include routers ---

from api.routers.health import router as health_router
from api.routers.admin import router as admin_router
from api.routers.runs import router as runs_router
from api.routers.dashboard import router as dashboard_router
from api.routers.integration import router as integration_router
from api.routers.capacity import router as capacity_router

app.include_router(health_router)
app.include_router(admin_router)
app.include_router(runs_router)
app.include_router(dashboard_router)
app.include_router(integration_router)
app.include_router(capacity_router)

# Serve frontend static files if dist/ exists (combined deployment)
from pathlib import Path as _Path
_frontend_dist = _Path(__file__).parent.parent / "frontend" / "dist"
if _frontend_dist.exists():
    from fastapi.staticfiles import StaticFiles
    from fastapi.responses import FileResponse

    # Mount /assets FIRST so static files bypass the catch-all and get gzip from middleware
    app.mount("/assets", StaticFiles(directory=str(_frontend_dist / "assets")), name="assets")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        file_path = (_frontend_dist / full_path).resolve()
        if file_path.is_file() and str(file_path).startswith(str(_frontend_dist.resolve())):
            return FileResponse(file_path)
        return FileResponse(_frontend_dist / "index.html")
