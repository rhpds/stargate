"""Event consumers — Slack, webhook, log, cross-product integration."""

from __future__ import annotations

import json
import logging
import os
import random
import time
import urllib.error
import urllib.request
from typing import Optional

from db.lab_identity import is_lab_namespace

from events.bus import EventConsumer
from events.models import Event

logger = logging.getLogger(__name__)

#: One GeoLux delivery may wait at most this long between attempts. The bus
#: runs two dispatch workers with a 500-event pending cap, so a single event
#: honouring an unbounded Retry-After could stall dispatch for everyone:
#: better to lose one event (counted) than the queue.
GEOLUX_RETRY_CAP_SECONDS = 30.0


def _geolux_forwards_passes() -> bool:
    """Whether ``evaluation.passed`` is forwarded at all.

    Measured on 2026-12-18, 100 minutes into revision 24: GeoLux accepted
    exactly 60 requests per minute per pod — one per second, no burst — while
    StarGate emitted ~90. Both replicas lost 32.5% of deliveries to `429`
    after three attempts, and ``pg_stat``-independent counters agreed
    (``stargate_geolux_delivered_total`` 6,028 against
    ``stargate_geolux_delivery_failures_total{status="429"}`` 2,935).

    The traffic mix is what makes that a defect rather than a capacity limit:
    10,822 of 11,937 delivered events were ``evaluation_passed`` — 90.7% of the
    stream is the healthy case, and it is the reason the 35 *failed*
    evaluations in the same window never arrived. Dropping the passes takes the
    offered load from ~90/min to ~8/min per pod, well under the ceiling, so the
    events GeoLux exists to ingest stop being rate-limited out.

    Default is ``true``: an operator who has not asked for the filter keeps the
    behaviour every deployment had before this. infra01 sets it to ``false``.
    """
    raw = os.environ.get("STARGATE_GEOLUX_FORWARD_PASSED")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def _retry_after_seconds(exc: Exception) -> Optional[float]:
    """Seconds from a Retry-After response header, when the server sent one."""
    headers = getattr(exc, "headers", None)
    if not headers:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        # An HTTP-date value is legal but unused by this API; fall back to
        # exponential backoff rather than parsing dates.
        return None


def _geolux_delivered() -> None:
    """Count a successful delivery. A metric must never become a failure."""
    try:
        from api.metrics import geolux_delivered_total
        geolux_delivered_total.inc()
    except Exception:
        pass


def _geolux_failed(status: str) -> None:
    """Count a delivery lost after all retries, by final status."""
    try:
        from api.metrics import geolux_delivery_failures
        geolux_delivery_failures.labels(status=status).inc()
    except Exception:
        pass


class LogConsumer(EventConsumer):
    """Logs events to stdout. Always active."""
    name = "log"

    def should_receive(self, event: Event) -> bool:
        return not event.filtered

    def deliver(self, event: Event):
        triage = event.metadata.get("triage_level", "info")
        icon = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🔵"}.get(triage, "⚪")

        parts = [
            f"{icon} [{event.event_type}]",
            event.cluster_name or "",
            event.lab_code or "",
        ]
        if event.failure_class:
            parts.append(f"class={event.failure_class}")
        if event.systemic:
            parts.append("SYSTEMIC")
        if event.blast_radius:
            br = event.blast_radius
            parts.append(f"blast={br['failing_labs']}/{br['total_labs']} labs")
        if event.priority:
            parts.append(f"pri={event.priority}")

        logger.info(" | ".join(p for p in parts if p))


class SlackConsumer(EventConsumer):
    """Posts events to Slack via webhook. Only fires for non-filtered failures."""
    name = "slack"

    def __init__(self, webhook_url: str, min_priority: float = 4.0):
        self.webhook_url = webhook_url
        self.min_priority = min_priority

    def should_receive(self, event: Event) -> bool:
        if event.filtered:
            return False
        if event.event_type not in ("evaluation.failed", "failure.unclassified", "environment.degraded"):
            return False
        return event.priority >= self.min_priority

    def deliver(self, event: Event):
        triage = event.metadata.get("triage_level", "info")
        emoji = {"critical": "🔴", "high": "🟠", "medium": "🟡"}.get(triage, "⚪")

        blocks = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"{emoji} StarGate: {event.failure_class or event.event_type}"},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Cluster:* {event.cluster_name or '?'}"},
                    {"type": "mrkdwn", "text": f"*Lab:* {event.lab_code or '?'}"},
                    {"type": "mrkdwn", "text": f"*Priority:* {event.priority:.0f} ({triage})"},
                    {"type": "mrkdwn", "text": f"*Stage:* {event.stage_id or '?'}"},
                ],
            },
        ]

        if event.message:
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Message:* {event.message}"},
            })

        if event.systemic:
            correlation = event.metadata.get("correlation", {})
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": (
                    f"⚠️ *Systemic issue detected*\n"
                    f"Pattern: {correlation.get('pattern', '?')}\n"
                    f"Clusters affected: {', '.join(correlation.get('clusters_affected', []))}"
                )},
            })

        if event.blast_radius:
            br = event.blast_radius
            blocks.append({
                "type": "section",
                "text": {"type": "mrkdwn", "text": (
                    f"💥 *Blast radius:* {br['failing_labs']} of {br['total_labs']} labs "
                    f"({br['failure_rate']}%) on {br['cluster']}"
                )},
            })

        payload = {"blocks": blocks}
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.webhook_url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            urllib.request.urlopen(req, timeout=10)
            logger.info(f"Slack notification sent for {event.event_id}")
        except Exception as e:
            logger.error(f"Slack delivery failed: {e}")


class WebhookConsumer(EventConsumer):
    """POSTs events to a registered webhook URL."""
    name = "webhook"

    def __init__(self, url: str, event_types: Optional[list] = None):
        self.url = url
        self.event_types = event_types

    def should_receive(self, event: Event) -> bool:
        if event.filtered:
            return False
        if self.event_types and event.event_type not in self.event_types:
            return False
        return True

    def deliver(self, event: Event):
        data = json.dumps(event.to_dict()).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            logger.error(f"Webhook delivery to {self.url} failed: {e}")



class GeoLuxConsumer(EventConsumer):
    """Forwards evaluation events to GeoLux's integration API.

    Mirrors DeepFieldConsumer pattern. Only active when STARGATE_GEOLUX_URL
    env var is set. Triggers GeoLux classification + hypothesis pipeline.
    """
    name = "geolux"

    _FORWARD_TYPES = {"evaluation.passed", "evaluation.failed", "evaluation.warned", "investigation.completed"}

    _EVENT_TYPE_MAP = {
        "evaluation.passed": "stargate_evaluation_passed",
        "evaluation.failed": "stargate_evaluation_failed",
        "evaluation.warned": "stargate_evaluation_warned",
        "investigation.completed": "stargate_investigation_completed",
    }

    def __init__(self, url: Optional[str] = None):
        self.url = url or os.environ.get("STARGATE_GEOLUX_URL", "")

    def should_receive(self, event: Event) -> bool:
        if not self.url:
            return False
        if event.filtered:
            return False
        if event.event_type == "evaluation.passed" and not _geolux_forwards_passes():
            return False
        if event.event_type not in self._FORWARD_TYPES:
            return False
        ns = getattr(event, 'lab_code', '') or ''
        if not (is_lab_namespace(ns) or ns.startswith("showroom-")):
            return False
        return True

    def deliver(self, event: Event):
        try:
            geolux_event_type = self._EVENT_TYPE_MAP.get(
                event.event_type, "stargate_evaluation_failed"
            )

            event_payload = {
                "run_id": event.run_id,
                "stage_id": event.stage_id,
                "lab_code": event.lab_code,
                "cluster": event.cluster_name or "",
                "outcome": event.outcome,
                "failure_class": event.failure_class,
                "message": getattr(event, 'message', ''),
                "priority": getattr(event, 'priority', 0.0),
                "systemic": getattr(event, 'systemic', False),
            }

            job_id = (event.metadata or {}).get("job_id")
            if job_id and event.event_type == "investigation.completed":
                try:
                    from db.database import get_db
                    gen = get_db()
                    _db = next(gen)
                    try:
                        from db.repository import get_investigation
                        inv = get_investigation(_db, job_id)
                        if inv:
                            event_payload["investigation"] = {
                                "job_id": inv.job_id,
                                "analysis": (inv.analysis or "")[:2000],
                                "root_cause": inv.root_cause,
                                "iterations": inv.iterations,
                                "trigger_type": inv.trigger_type,
                            }
                    finally:
                        gen.close()
                except Exception:
                    pass

            payload = {
                "source": "stargate",
                "event_type": geolux_event_type,
                "event_id": event.event_id,
                "timestamp": event.timestamp,
                "payload": event_payload,
            }

            endpoint = f"{self.url.rstrip('/')}/integration/events"
            data = json.dumps(payload).encode("utf-8")
            api_key = os.environ.get("STARGATE_GEOLUX_API_KEY", os.environ.get("STARGATE_ADMIN_API_KEY", ""))
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["X-API-Key"] = api_key
            req = urllib.request.Request(
                endpoint,
                data=data,
                headers=headers,
            )
            for attempt in range(3):
                try:
                    urllib.request.urlopen(req, timeout=10)
                    logger.info(
                        "GeoLux event delivered: %s run=%s stage=%s cluster=%s",
                        geolux_event_type, event.run_id, event.stage_id, event.cluster_name,
                    )
                    _geolux_delivered()
                    break
                except Exception as e:
                    code = getattr(e, "code", None)
                    status = str(code) if code is not None else (
                        "network" if isinstance(e, urllib.error.URLError) else type(e).__name__
                    )
                    if attempt < 2:
                        # Honour Retry-After when the server sent one: the
                        # measured losses are rate limits (8.4% of deliveries
                        # on 8-9 Dec 2026, all 429), and retrying into a
                        # rate limit without waiting makes it worse. Jitter
                        # keeps the two dispatch workers from retrying in
                        # lockstep.
                        base = _retry_after_seconds(e)
                        if base is None:
                            base = 2 ** attempt
                        time.sleep(min(base, GEOLUX_RETRY_CAP_SECONDS) + random.uniform(0, 0.5))
                    else:
                        _geolux_failed(status)
                        raise
        except Exception as e:
            logger.warning(
                "GeoLux delivery failed after 3 attempts: %s (event_type=%s run=%s stage=%s)",
                e, geolux_event_type, event.run_id, event.stage_id,
            )


class InvestigationConsumer(EventConsumer):
    """Queues auto-investigations for stuck or anomalous failures.

    Only active when STARGATE_AUTO_INVESTIGATE is 'true'. Never runs
    investigations inline — only creates queued InvestigationRecord rows
    for the Celery worker to pick up.
    """
    name = "investigation"

    # Every platform rubric defines `warn` as `optional_criteria_fail`, so a
    # warned evaluation is by construction "no required criterion failed" —
    # tri-state doctrine says there is no fault to diagnose. Triggering on it
    # fed a permanent investigation loop: sandbox-sg8nt-troshka served an
    # HTTP 426 on its console health route, an optional criterion, and was
    # investigated 106 times in a month while passing 576 evaluations a day.
    # Only `evaluation.failed` is a fault. `_scan_for_investigations` already
    # selects on `outcome == "fail"`, so the two creation paths now agree.
    _TRIGGER_TYPES = {"evaluation.failed"}

    def __init__(self):
        self._enabled = os.environ.get(
            "STARGATE_AUTO_INVESTIGATE", "false"
        ).lower() == "true"

    def should_receive(self, event: Event) -> bool:
        if not self._enabled:
            return False
        if event.filtered:
            return False
        if event.event_type not in self._TRIGGER_TYPES:
            return False
        return bool(event.lab_code and event.failure_class)

    def deliver(self, event: Event):
        try:
            from db.database import get_db
            gen = get_db()
            db = next(gen)
            try:
                from engine.attention_classifier import should_auto_investigate
                should, reason, att = should_auto_investigate(
                    db, event.lab_code, event.failure_class,
                    event.cluster_name or "", stage_id=event.stage_id or "",
                )
                if should:
                    from db.repository import create_investigation
                    import uuid
                    job_id = f"auto-{uuid.uuid4().hex[:8]}"
                    create_investigation(
                        db,
                        job_id=job_id,
                        lab_code=event.lab_code,
                        cluster=event.cluster_name or "",
                        failure_class=event.failure_class,
                        trigger_type=f"auto_{att}" if att else "auto",
                    )
                    logger.info(
                        "Auto-investigation queued: %s for %s/%s (%s)",
                        job_id, event.lab_code, event.failure_class, reason,
                    )
                else:
                    logger.info(
                        "Auto-investigate skipped for %s/%s: %s",
                        event.lab_code, event.failure_class, reason,
                    )
            finally:
                gen.close()
        except Exception as e:
            logger.error("InvestigationConsumer error: %s", e)
