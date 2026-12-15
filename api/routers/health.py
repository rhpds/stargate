"""Health and metrics endpoints.

There are two, and they answer different questions on purpose:

* `/healthz` — is this process alive? No database, no subprocess, no outbound
  HTTP. It is what the kubelet probes, because a probe budget is measured in
  seconds and must not be spent on dependencies.
* `/health` — what does the platform see? Database, scanner snapshot age, LLM
  circuit, executor kubeconfig, sandbox API, Tier-3 freshness. This one is
  allowed to be slow and is read by humans and dashboards.

The split exists because `/health` never sets a status code: it reports
`degraded` and `error` in the body and returns 200 either way, so a probe
pointed at it was a liveness check paying for a `SELECT 1`, an `oc whoami`
subprocess and an HTTP call to the sandbox API. On 2026-12-11 both api pods
logged `context deadline exceeded` from the readiness probe (3 s timeout)
while healthy, because the subprocess alone reached 0.84 s and the sandbox
call carries a 3 s timeout of its own.
"""

import logging
import os
import subprocess
from datetime import datetime, timezone

logger = logging.getLogger("stargate.health")

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from db.database import get_db
from api.routers._shared import _load_latest_scan

router = APIRouter()

#: The refresh loop republishes Tier-3 freshness every 60s. Past this age the
#: cached payload no longer describes the cluster, so report it as stale
#: rather than repeating an old "ok".
TIER3_MEASUREMENT_STALE_SECONDS = 900

#: The Babylon worker writes one aap_job_metrics row per interval (180 s on
#: infra01) and the collector caches for 300 s, so an hour is several missed
#: cycles rather than a slow one. Without this bound a dead writer is invisible:
#: the table read empty, the dashboard timeline rendered a quiet window, and
#: nothing distinguished "no failures" from "no collection" for four months.
AAP_METRIC_STALE_SECONDS = 3600


@router.get("/healthz")
def healthz():
    """Process liveness, and nothing else.

    Deliberately dependency-free: no `Depends(get_db)`, no `subprocess`, no
    `urllib`. Anything that can block belongs in `/health`, which is not a
    probe target. Returning a plain dict means this cannot answer non-200 while
    the process is up, which is exactly the contract a liveness probe needs.
    """
    return {"status": "ok", "service": "stargate"}


@router.get("/metrics")
def metrics():
    from api.metrics import generate_latest, CONTENT_TYPE_LATEST
    from fastapi.responses import Response
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


def _check_llm_status() -> str:
    from api.llm import LLM_URL, LLM_API_KEY, _circuit
    if not LLM_URL:
        return "not_configured"
    if not LLM_API_KEY:
        return "no_api_key"
    if not _circuit.check():
        return "circuit_open"
    return "ok"


def _check_executor_kubeconfig() -> str:
    kc = os.environ.get("STARGATE_EXECUTOR_KUBECONFIG", "")
    if not kc:
        return "not_configured"
    if not os.path.exists(kc):
        return "file_missing"
    try:
        r = subprocess.run(
            ["oc", "whoami"], capture_output=True, text=True, timeout=5,
            env={**os.environ, "KUBECONFIG": kc},
        )
        return "ok" if r.returncode == 0 else "unauthorized"
    except Exception as e:
        logger.debug("Executor kubeconfig check: %s", e)
        return "unreachable"


def _check_sandbox_api() -> str:
    from collectors.sandbox_api.collect_sandbox_api import SANDBOX_API_METRICS_URL
    if not SANDBOX_API_METRICS_URL:
        return "not_configured"
    if ".svc:" in SANDBOX_API_METRICS_URL or ".svc/" in SANDBOX_API_METRICS_URL:
        import urllib.request
        try:
            urllib.request.urlopen(SANDBOX_API_METRICS_URL, timeout=3)
            return "ok"
        except Exception as e:
            logger.debug("Sandbox API check: %s", e)
            return "unreachable_svc"
    return "ok"


@router.get("/health")
def health(db: Session = Depends(get_db)):
    components = {"api": "ok", "database": "unknown", "scanners": "unknown"}
    try:
        db.execute(__import__("sqlalchemy").text("SELECT 1"))
        components["database"] = "ok"
    except Exception as e:
        logger.warning("Database health check failed: %s", e)
        components["database"] = "error"

    scan_data = _load_latest_scan()
    if scan_data:
        ts = scan_data[0].get("timestamp", "")
        if ts:
            try:
                scan_age = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds()
                components["scanners"] = "ok" if scan_age < 600 else "stale"
                components["scanner_age_minutes"] = round(scan_age / 60, 1)
            except Exception as e:
                logger.debug("Scanner status check: %s", e)
                components["scanners"] = "unknown"

    components["llm"] = _check_llm_status()
    components["executor_kubeconfig"] = _check_executor_kubeconfig()
    components["sandbox_api"] = _check_sandbox_api()

    # AAP metric freshness. `missing` is not "ok": an empty table means the
    # collector has never persisted a row here, which is a coverage gap, not a
    # healthy zero-failure fleet. `unknown` is reserved for a query failure so a
    # database blip does not masquerade as a broken writer.
    try:
        from db import repository as _repository
        aap_age = _repository.latest_aap_metric_age(db)
        if aap_age is None:
            components["aap"] = "missing"
        else:
            components["aap"] = "ok" if aap_age < AAP_METRIC_STALE_SECONDS else "stale"
            components["aap_age_minutes"] = round(aap_age / 60, 1)
    except Exception as e:
        logger.warning("AAP metric freshness unavailable: %s", e)
        components["aap"] = "unknown"

    # Tier-3 freshness, from the last measurement in api/tier3_freshness.py.
    # Omitted until the first refresh so a rollout does not report "degraded"
    # for the minute before the loop runs.
    try:
        from api.tier3_freshness import cached as _tier3_cached
        tier3 = _tier3_cached()
        clusters = tier3.get("clusters") or []
        if clusters:
            target = tier3.get("target_seconds") or 0
            stale = [
                c["cluster"] for c in clusters
                if c.get("sweep_age_seconds") is None
                or c["sweep_age_seconds"] > target
            ]
            # The payload is a cache, so its freshness is only as good as the
            # loop that fills it. A dead loop leaves this answering with the
            # last reading forever; Nov 30 2026 one replica served a
            # three-day-old snapshot as "ok". Age the measurement out.
            measured_age = None
            computed_at = tier3.get("computed_at")
            if computed_at:
                try:
                    measured_age = (
                        datetime.now(timezone.utc) - datetime.fromisoformat(computed_at)
                    ).total_seconds()
                except Exception:
                    measured_age = None
            components["tier3"] = "stale" if stale else "ok"
            if measured_age is not None and measured_age > TIER3_MEASUREMENT_STALE_SECONDS:
                components["tier3"] = "stale"
            components["tier3_detail"] = {
                "target_seconds": target,
                "computed_at": computed_at,
                "measurement_age_seconds": (
                    round(measured_age) if measured_age is not None else None
                ),
                "stale_clusters": stale,
                "clusters": clusters,
            }
    except Exception as e:
        logger.warning("Tier-3 freshness status unavailable: %s", e)

    critical = ("api", "database")
    has_critical_error = any(components.get(k) == "error" for k in critical)
    # `tier3_detail` and the other non-status entries are payload, not health;
    # only string components can be "ok".
    all_ok = all(
        v == "ok"
        for k, v in components.items()
        if isinstance(v, str) and k != "scanner_age_minutes"
    )
    overall = "error" if has_critical_error else "ok" if all_ok else "degraded"
    return {"status": overall, "service": "stargate", "components": components}
