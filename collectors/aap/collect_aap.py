"""AAP collector — fetches provisioning job data from Ansible Automation Platform controllers.

Queries event0 (dal12) and event1 (wdc07) for failed and successful jobs,
extracts lab codes, clusters, failing tasks, and error messages.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import ssl
import time
import threading
from pathlib import Path

import yaml
from contextlib import closing


_ssl_contexts = {}
_ssl_context_lock = threading.Lock()


def _make_ssl_ctx():
    # Trust stores are large native allocations. Reuse immutable contexts rather
    # than rebuilding one for every failed job (thousands per collection).
    verify = os.environ.get("STARGATE_SSL_VERIFY", "true").lower() != "false"
    with _ssl_context_lock:
        if verify not in _ssl_contexts:
            ctx = ssl.create_default_context()
            if not verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            _ssl_contexts[verify] = ctx
        return _ssl_contexts[verify]
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("stargate.aap")

_DEFAULT_INVENTORY_PATH = "/var/run/secrets/stargate-aap/controllers.yaml"


def load_aap_controllers() -> List[Dict[str, str]]:
    """Load controller inventory, preferring the mounted production Secret.

    Inventory entries support ``token`` (preferred) or legacy ``username`` and
    ``password``. Fixed event controller environment variables remain as a
    compatibility fallback, but are not mixed into an explicit inventory.
    """
    path = Path(os.environ.get("STARGATE_AAP_CONTROLLERS_FILE", _DEFAULT_INVENTORY_PATH))
    if path.is_file():
        raw = yaml.safe_load(path.read_text()) or {}
        entries = raw.get("controllers", raw.get("clusters", raw))
        if isinstance(entries, dict):
            entries = [{"name": name, **(config or {})} for name, config in entries.items()]
        if not isinstance(entries, list):
            raise ValueError("AAP controller inventory must contain a controllers list or mapping")
        controllers = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            controller = {
                "name": str(entry.get("name", "")).strip(),
                "url": str(entry.get("url", "")).rstrip("/"),
                "token": str(entry.get("token", "")),
                "user": str(entry.get("username", entry.get("user", ""))),
                "password": str(entry.get("password", "")),
                "scope": str(entry.get("scope", "production")),
            }
            if controller["name"] and controller["url"] and (controller["token"] or controller["password"]):
                controllers.append(controller)
        return controllers

    controllers = []
    for name in ("event0", "event1"):
        prefix = f"STARGATE_AAP_{name.upper()}"
        url = os.environ.get(f"{prefix}_URL", "")
        token = os.environ.get(f"{prefix}_TOKEN", "")
        password = os.environ.get(f"{prefix}_PASS", "")
        if url and (token or password):
            controllers.append({
                "name": name, "url": url.rstrip("/"), "token": token,
                "user": os.environ.get(f"{prefix}_USER", "monitor"),
                "password": password, "scope": "event",
            })
    return controllers


def _authorization_header(controller: Dict) -> str:
    if controller.get("token"):
        return f"Bearer {controller['token']}"
    auth = base64.b64encode(
        f"{controller.get('user', '')}:{controller.get('password', '')}".encode()
    ).decode()
    return f"Basic {auth}"

_cache: Dict[str, Any] = {"data": None, "ts": 0}
_CACHE_TTL = 300
_collection_lock = threading.Lock()

_EVENT_PREFIX = os.environ.get("STARGATE_EVENT_PREFIX", "")
_LAB_CODE_PATTERN = re.compile(
    rf'(?:{re.escape(_EVENT_PREFIX)}\.)?(lb\d{{4}}|zt-[a-z]+|launchpad-[a-z]+)',
    re.IGNORECASE,
) if _EVENT_PREFIX else re.compile(r'(?:\w+\.)(lb\d{4}|zt-[a-z-]+|launchpad-[a-z-]+)', re.IGNORECASE)


#: AAP module messages that name no cause. They are the wrapper text of a
#: failed shell, command or loop task, and they are why `unclassified` has a
#: tail at all: in the week to 11 Dec 2026, 702 of 2,068 unclassified failures
#: carried "Unknown error", 419 carried the non-zero-return-code line, and 305
#: carried "One or more items failed". None of the three can be classified
#: from the message alone, because the message is not evidence.
GENERIC_AAP_MESSAGES = frozenset({
    "unknown error",
    "the command exited with a non-zero return code.",
    "one or more items failed",
    "non-zero return code",
    "failed",
})

#: key=value pairs that must not reach the database verbatim. Job output is
#: user-controlled and routinely contains credentials.
_SECRET_IN_TEXT = re.compile(
    r"(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)\b(\s*[:=]\s*)\S+"
)


def _failure_detail(res: Dict, already: str = "", depth: int = 0) -> str:
    """The part of a failed task's result that says what actually broke.

    ``res.msg`` is whatever the module chose to summarise with; for shell,
    command and loop failures that summary is boilerplate. The cause is in the
    same dict — ``rc``, ``stderr``, ``stdout`` — and without it the classifier
    is asked to name a fault from the sentence "Unknown error", which it
    cannot do honestly. That is an evidence gap, not a model gap.

    A looped task fails once per item and says only "One or more items failed";
    the per-item results live in ``res.results``, so the failed entries are
    described by their own ``item`` label and their own detail.
    """
    if not isinstance(res, dict):
        return ""
    parts = []
    if depth > 0:
        text = str(res.get("msg") or "").strip()
        if text and not (already and text[:60] in already):
            text = _SECRET_IN_TEXT.sub(r"\1\2<redacted>", " ".join(text.split()))
            parts.append(f"msg={text[:300]}")
    rc = res.get("rc")
    if isinstance(rc, int) and rc != 0:
        parts.append(f"rc={rc}")
    for key in ("stderr", "stdout"):
        text = str(res.get(key) or "").strip()
        if not text:
            continue
        text = " ".join(text.split())
        if already and text[:60] in already:
            continue
        text = _SECRET_IN_TEXT.sub(r"\1\2<redacted>", text)
        parts.append(f"{key}={text[:400]}")

    if depth == 0:
        for item in (res.get("results") or [])[:3]:
            if not isinstance(item, dict) or item.get("failed") is False:
                continue
            inner = _failure_detail(item, already=already, depth=1)
            label = item.get("item")
            if label is not None:
                label_text = _SECRET_IN_TEXT.sub(r"\1\2<redacted>", str(label)[:80])
                inner = f"item={label_text}" + (f" {inner}" if inner else "")
            if inner:
                parts.append(inner)

    return " | ".join(parts)[:900]


def _is_generic_failure_message(message: str) -> bool:
    return (message or "").strip().lower() in GENERIC_AAP_MESSAGES


def extract_lab_code(job_name: str) -> Optional[str]:
    """Extract lab code from AAP job name."""
    m = _LAB_CODE_PATTERN.search(job_name)
    if m:
        return m.group(1).upper()
    return None


# A destroy job's sandbox namespace is the lifecycle identity: it is the only
# field that joins a teardown to the lab row investigations evaluate. Catalog
# item names never joined (measured 2026-12-14: 16 of 69 teardown-shaped
# TRANSIENT rows had a successful destroy job naming their exact namespace,
# none matched through the catalog key).
_SANDBOX_NAMESPACE_PREFIXES = ("sandbox-", "showroom-")


def extract_sandbox_namespaces(extra_vars: Any) -> List[str]:
    """Return the sandbox namespaces an AAP job targets, primary first.

    ``extra_vars`` carries the namespace directly as
    ``sandbox_openshift_namespace`` and, for multi-sandbox catalog items,
    once per entry in ``sandboxes[*].namespace``. Both are accepted, but only
    values that look like a sandbox namespace: a stray hostname, catalog
    string, or LLM-visible credential value must never become a lifecycle key.
    Duplicates are dropped and order preserved so the primary namespace stays
    first.

    The rest of ``extra_vars`` is credential-bearing (bastion passwords,
    sandbox API keys) and is deliberately not retained by ``_fetch_jobs``.
    """
    if isinstance(extra_vars, str):
        try:
            extra_vars = json.loads(extra_vars)
        except (ValueError, TypeError):
            return []
    if not isinstance(extra_vars, dict):
        return []

    candidates: List[Any] = [extra_vars.get("sandbox_openshift_namespace")]
    sandboxes = extra_vars.get("sandboxes")
    if isinstance(sandboxes, list):
        for entry in sandboxes:
            if isinstance(entry, dict):
                candidates.append(entry.get("namespace"))
            else:
                candidates.append(entry)

    namespaces: List[str] = []
    for value in candidates:
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not value.startswith(_SANDBOX_NAMESPACE_PREFIXES):
            continue
        if value not in namespaces:
            namespaces.append(value)
    return namespaces


def group_failures(failures: List[Dict]) -> List[Dict]:
    """Group failures by failing task + error."""
    groups: Dict[str, Dict] = {}
    for f in failures:
        key = f.get("failing_task", "unknown")
        if key not in groups:
            groups[key] = {
                "failing_task": key,
                "error": f.get("error", ""),
                "type": f.get("type", ""),
                "count": 0,
                "clusters": set(),
                "labs": set(),
            }
        groups[key]["count"] += 1
        if f.get("cluster"):
            groups[key]["clusters"].add(f["cluster"])
        lab = f.get("lab_code")
        if lab:
            groups[key]["labs"].add(lab)

    result = []
    for g in sorted(groups.values(), key=lambda x: -x["count"]):
        g["clusters"] = sorted(g["clusters"])
        g["labs"] = sorted(g["labs"])
        result.append(g)
    return result


def collect_aap_jobs(hours: int = 24) -> Dict:
    """Fetch provisioning job data from AAP controllers. Cached 5 min."""
    with _collection_lock:
        return _collect_aap_jobs(hours)


def _collect_aap_jobs(hours: int) -> Dict:
    now = time.time()
    if _cache["data"] and now - _cache["ts"] < _CACHE_TTL:
        return _cache["data"]

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    all_failures = []
    recent_events = []
    total_jobs = 0
    successful = 0
    failed = 0
    running = 0
    provision_total = 0
    provision_success = 0

    collection_status = []
    controllers = load_aap_controllers()
    if not controllers:
        # An empty controller inventory is a monitoring outage, not a healthy
        # zero-result collection. Keep this explicit so the durable ingestion
        # pipeline and Operations UI can surface the coverage gap.
        collection_status.append({
            "controller": "production-inventory",
            "scope": "production",
            "status": "collection-unavailable",
            "error_type": "configuration",
        })
        logger.warning("AAP collection unavailable: no production controllers configured")

    for controller in controllers:
        try:
            failed_jobs = _fetch_jobs(controller, f"status=failed&finished__gt={cutoff}&page_size=200")
            # Fetch each job's evidence separately; catalog-level reuse can
            # attribute a different job's task and error to this source event.
            with ThreadPoolExecutor(max_workers=8) as pool:
                job_events = dict(zip(
                    [job["id"] for job in failed_jobs],
                    pool.map(lambda job: _fetch_job_events(controller, job["id"]), failed_jobs),
                ))
            for job in failed_jobs:
                name = job.get("name", "")
                lab_code = extract_lab_code(name)
                catalog_parts = name.split(".")
                catalog_item = ".".join(catalog_parts[:2]) if len(catalog_parts) >= 2 else name

                job_type = "provision" if "provision" in name else "destroy" if "destroy" in name else "other"

                failing_task = ""
                error_msg = ""
                job_event_id = None
                failing_play = ""
                failing_role = ""
                result_traceback = job.get("result_traceback", "") or ""
                if result_traceback:
                    lines = result_traceback.strip().split("\n")
                    error_msg = lines[-1][:200] if lines else ""
                    for line in lines:
                        if "TASK [" in line:
                            failing_task = line.split("TASK [")[1].split("]")[0] if "TASK [" in line else ""

                if not failing_task:
                    failing_task = job.get("job_explanation", "")[:100] or ""
                if not error_msg:
                    error_msg = job.get("job_explanation", "")[:200] or ""

                events = job_events.get(job["id"], [])
                if events:
                    event = events[0]
                    job_event_id = event.get("id")
                    event_data = event.get("event_data", {})
                    failing_task = event.get("task") or event_data.get("task") or failing_task
                    failing_play = event.get("play") or event_data.get("play") or ""
                    failing_role = event.get("role") or event_data.get("role") or ""
                    error_msg = str(event_data.get("res", {}).get("msg") or error_msg)[:65536]
                if not failing_task:
                    failing_task = "Unknown task"
                if not error_msg:
                    error_msg = "Unknown error"

                cluster = ""
                extra_vars = job.get("extra_vars", "")
                if isinstance(extra_vars, str) and extra_vars != "{}":
                    try:
                        ev = json.loads(extra_vars)
                        host = ev.get("bastion_ansible_host", "") or ev.get("target_host", "")
                        if host:
                            # "ssh.<cluster>.<domain>" → "<cluster>"
                            parts = host.replace("ssh.", "").split(".")
                            cluster = parts[0] if parts else host
                        if not cluster:
                            for k, v in ev.items():
                                if isinstance(v, str) and re.search(r'ocpv\d+|ocp-', v):
                                    m = re.search(r'(ocpv\d+|ocp-[\w-]+)', v)
                                    if m:
                                        cluster = m.group(1)
                                        break
                    except Exception as e:
                        logger.debug("extra_vars parse failed: %s", e)

                failure_event = {
                    "job_id": job.get("id"),
                    "event_id": job_event_id,
                    "controller": controller["name"],
                    "controller_url": controller["url"],
                    "type": job_type,
                    "name": name,
                    "lab_code": lab_code,
                    "catalog_item": catalog_item,
                    "cluster": cluster,
                    "namespaces": job.get("namespaces") or [],
                    "failing_task": failing_task,
                    "play": failing_play,
                    "role": failing_role,
                    "outcome": "fail",
                    "failure_class": "unclassified",
                    "error": error_msg,
                    "finished": job.get("finished"),
                    "duration_minutes": round((job.get("elapsed", 0) or 0) / 60, 1),
                    "job_url": f"{controller['url']}/#/jobs/{job.get('id')}/output",
                    "raw": {
                        "job_id": job.get("id"), "event_id": job_event_id,
                        "name": name, "status": job.get("status"),
                        "finished": job.get("finished"), "task": failing_task,
                        "play": failing_play, "role": failing_role, "error": error_msg,
                    },
                }
                all_failures.append(failure_event)
                recent_events.append(failure_event)

            successful_jobs = _fetch_jobs(controller, f"status=successful&finished__gt={cutoff}&page_size=200")
            for job in successful_jobs:
                name = job.get("name", "")
                catalog_parts = name.split(".")
                recent_events.append({
                    "job_id": job.get("id"), "controller": controller["name"],
                    "controller_url": controller["url"],
                    "job_url": f"{controller['url']}/#/jobs/{job.get('id')}/output",
                    "name": name, "lab_code": extract_lab_code(name),
                    "catalog_item": ".".join(catalog_parts[:2]) if len(catalog_parts) >= 2 else name,
                    "namespaces": job.get("namespaces") or [],
                    "type": "provision" if "provision" in name else "destroy" if "destroy" in name else "other",
                    "outcome": "success", "status": "successful", "failure_class": None,
                    "error": "", "finished": job.get("finished"),
                })

            counts = _fetch_job_counts(controller, cutoff)
            total_jobs += counts.get("total", 0)
            successful += counts.get("successful", 0)
            failed += counts.get("failed", 0)
            running += counts.get("running", 0)
            provision_total += counts.get("provision_total", 0)
            provision_success += counts.get("provision_success", 0)
            collection_status.append({"controller": controller["name"], "scope": controller.get("scope"),
                                      "status": "ok", "error_type": None})

        except Exception as e:
            logger.warning(f"AAP collection failed for {controller['name']}: {e}")
            error_type = "authentication" if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403) else \
                "timeout" if isinstance(e, (TimeoutError, urllib.error.URLError)) else "api"
            collection_status.append({"controller": controller["name"], "scope": controller.get("scope"),
                                      "status": "collection-unavailable", "error_type": error_type})

    by_error = group_failures(all_failures)

    by_cluster: Dict[str, Dict] = {}
    for f in all_failures:
        c = f.get("cluster") or "unknown"
        if c not in by_cluster:
            by_cluster[c] = {"total": 0, "provision": 0, "destroy": 0}
        by_cluster[c]["total"] += 1
        if f["type"] == "provision":
            by_cluster[c]["provision"] += 1
        elif f["type"] == "destroy":
            by_cluster[c]["destroy"] += 1

    by_lab: Dict[str, Dict] = {}
    for f in all_failures:
        lc = f.get("lab_code")
        if not lc:
            continue
        if lc not in by_lab:
            by_lab[lc] = {"total": 0, "provision": 0, "destroy": 0, "top_error": ""}
        by_lab[lc]["total"] += 1
        if f["type"] == "provision":
            by_lab[lc]["provision"] += 1
        else:
            by_lab[lc]["destroy"] += 1
        if not by_lab[lc]["top_error"]:
            by_lab[lc]["top_error"] = f.get("failing_task", "")

    success_rate = round(successful / max(total_jobs, 1) * 100, 1)
    prov_rate = round(provision_success / max(provision_total, 1) * 100, 1) if provision_total > 0 else 0

    result = {
        "summary": {
            "total_jobs": total_jobs,
            "successful": successful,
            "failed": failed,
            "running": running,
            "success_rate": success_rate,
            "provision_sli": prov_rate,
            "provision_sli_target": 93.0,
            "sli_met": prov_rate >= 93.0,
            "failed_24h": len(all_failures),
        },
        "top_errors": by_error[:20],
        "by_cluster": by_cluster,
        "by_lab": by_lab,
        "recent_failures": sorted(all_failures, key=lambda x: x.get("finished") or "", reverse=True)[:50],
        "recent_events": sorted(recent_events, key=lambda x: x.get("finished") or "", reverse=True),
        "collection_status": collection_status,
        "collected_at": datetime.now(timezone.utc).isoformat(),
    }

    _cache["data"] = result
    _cache["ts"] = time.time()
    try:
        from api.contracts import record_source_fetch
        record_source_fetch("aap")
    except Exception as e:
        logger.debug("record_source_fetch failed: %s", e)
    return result


def _fetch_jobs(controller: Dict, query: str) -> List[Dict]:
    """Fetch jobs from AAP API."""
    ctx = _make_ssl_ctx()

    # AAP job objects can contain very large artifacts and credential-bearing
    # extra_vars. Keep page memory bounded and retain only collection fields.
    query = query.replace("page_size=200", "page_size=50")
    url = f"{controller['url']}/api/v2/jobs/?{query}"
    from urllib.parse import urlparse
    orig_host = urlparse(controller['url']).hostname

    all_results = []
    while url:
        req = urllib.request.Request(url, headers={"Authorization": _authorization_header(controller)})
        with closing(urllib.request.urlopen(req, timeout=30, context=ctx)) as resp:
            data = json.loads(resp.read())
        for job in data.get("results", []):
            compact = {key: job.get(key) for key in (
                "id", "name", "status", "finished", "elapsed", "job_explanation", "result_traceback",
            )}
            compact["result_traceback"] = str(compact.get("result_traceback") or "")[:65536]
            extra_vars = job.get("extra_vars") or {}
            if isinstance(extra_vars, str):
                try:
                    extra_vars = json.loads(extra_vars)
                except (ValueError, TypeError):
                    extra_vars = {}
            if not isinstance(extra_vars, dict):
                extra_vars = {}
            compact["extra_vars"] = json.dumps({
                key: extra_vars[key] for key in ("bastion_ansible_host", "target_host") if key in extra_vars
            })
            # Lifecycle identity only — the namespace(s) this job tore down.
            # Computed here while extra_vars is still in hand, then the
            # credential-bearing remainder is dropped.
            compact["namespaces"] = extract_sandbox_namespaces(extra_vars)
            all_results.append(compact)
        url = data.get("next")
        del data
        if url and not url.startswith("http"):
            url = f"{controller['url']}{url}"
        elif url:
            if urlparse(url).hostname != orig_host:
                logger.warning("AAP pagination URL host mismatch: %s vs %s, stopping", urlparse(url).hostname, orig_host)
                break

    return all_results


def _fetch_job_events(controller: Dict, job_id: int) -> List[Dict]:
    """Fetch failed task events for a specific job.

    The ``failed=true`` filter matches the playbook recap event too, and
    ``order_by=-counter`` puts that recap first — so taking the first
    result handed back the stats event, which has no task and no message,
    and the job ingested as the no-signal pair ``Unknown error`` /
    ``Unknown task`` (measured at 674 events in the week to 8 Dec 2026;
    the largest single shape inside ``unclassified``). The recap keeps its
    place as the identity of the source event — swapping the id to the
    runner event's would re-ingest every recently-failed job as a
    duplicate — while the task, play, role and message now come from the
    first ``runner_*`` failure event on the same page.
    """
    ctx = _make_ssl_ctx()
    url = f"{controller['url']}/api/v2/jobs/{job_id}/job_events/?failed=true&page_size=10&order_by=-counter"
    try:
        req = urllib.request.Request(url, headers={"Authorization": _authorization_header(controller)})
        with closing(urllib.request.urlopen(req, timeout=10, context=ctx)) as resp:
            data = json.loads(resp.read())
        events = data.get("results", [])
        if not events:
            return []
        identity = events[0]
        # The recap is the only non-runner event that carries failed=true;
        # every other match is a task-level failure (runner_on_failed,
        # runner_on_unreachable, runner_item_on_failed, ...).
        signal = next(
            (e for e in events if str(e.get("event") or "").startswith("runner")),
            identity,
        )
        details = signal.get("event_data") or {}
        res = details.get("res") or {}
        # res.msg is the usual signal; shell/command tasks put it in stderr,
        # some modules raise an exception instead.
        msg = str(res.get("msg") or res.get("stderr") or res.get("exception") or "")
        detail = _failure_detail(res, already=msg)
        # A generic summary — or none at all — plus the real rc/stderr is the
        # difference between a classifiable failure and "Unknown error".
        if detail and (not msg.strip() or _is_generic_failure_message(msg)):
            msg = f"{msg.strip()} ({detail})" if msg.strip() else detail
        msg = msg[:65536]
        return [{
            "id": identity.get("id"),
            "task": signal.get("task") or details.get("task"),
            "play": signal.get("play") or details.get("play"),
            "role": signal.get("role") or details.get("role"),
            "event_data": {"res": {"msg": msg}},
        }]
    except Exception as e:
        logger.warning("Job events fetch failed: %s", e)
        return []


def _fetch_job_counts(controller: Dict, cutoff: str) -> Dict:
    """Fetch job count summaries from AAP API."""
    ctx = _make_ssl_ctx()

    counts = {"total": 0, "successful": 0, "failed": 0, "running": 0, "provision_total": 0, "provision_success": 0}
    for status in ["successful", "failed", "running"]:
        try:
            url = f"{controller['url']}/api/v2/jobs/?status={status}&finished__gt={cutoff}&page_size=1"
            if status == "running":
                url = f"{controller['url']}/api/v2/jobs/?status=running&page_size=1"
            req = urllib.request.Request(url, headers={"Authorization": _authorization_header(controller)})
            with closing(urllib.request.urlopen(req, timeout=15, context=ctx)) as resp:
                data = json.loads(resp.read())
            count = data.get("count", 0)
            counts[status] = count
            counts["total"] += count
        except Exception as e:
            logger.debug("Job count fetch failed: %s", e)

    try:
        url = f"{controller['url']}/api/v2/jobs/?finished__gt={cutoff}&name__contains=provision&page_size=1"
        req = urllib.request.Request(url, headers={"Authorization": _authorization_header(controller)})
        with closing(urllib.request.urlopen(req, timeout=15, context=ctx)) as resp:
            data = json.loads(resp.read())
        counts["provision_total"] = data.get("count", 0)

        url = f"{controller['url']}/api/v2/jobs/?finished__gt={cutoff}&name__contains=provision&status=successful&page_size=1"
        req = urllib.request.Request(url, headers={"Authorization": _authorization_header(controller)})
        with closing(urllib.request.urlopen(req, timeout=15, context=ctx)) as resp:
            data = json.loads(resp.read())
        counts["provision_success"] = data.get("count", 0)
    except Exception as e:
        logger.debug("Job count fetch failed: %s", e)

    return counts
