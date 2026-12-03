"""Event bus — emits events and routes them through the nanoagent pipeline."""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait as _wait_futures
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set

from events.models import Event

logger = logging.getLogger(__name__)

# Consumer delivery runs off the caller's thread. Consumers talk to other
# systems over the network with their own retries — GeoLux (3 attempts, 10 s
# timeout, 1 s + 2 s backoff = 33 s worst case) — and `emit()` is called
# inline from request handlers. That blocked the write path: on 2 Dec 2026
# three `cluster-health` evaluations were lost because `/runs/.../evaluate`
# held for the scanner's 10 s × 3 client timeout while a GeoLux 429 retried.
# The event itself is persisted synchronously; forwarding is best-effort.
DISPATCH_WORKERS = int(os.environ.get("STARGATE_EVENT_DISPATCH_WORKERS", "2"))
DISPATCH_MAX_PENDING = int(
    os.environ.get("STARGATE_EVENT_DISPATCH_MAX_PENDING", "500")
)
# Escape hatch: STARGATE_EVENT_DISPATCH=sync restores the old in-line delivery.
_SYNC_DISPATCH = os.environ.get("STARGATE_EVENT_DISPATCH", "async").strip().lower() == "sync"

_pool: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def _get_pool() -> ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(
                max_workers=max(1, DISPATCH_WORKERS),
                thread_name_prefix="event-consumer",
            )
        return _pool


class EventBus:
    """Central event bus. Events flow through nanoagents then to consumers."""

    def __init__(self):
        self.nanoagents: List[Nanoagent] = []
        self.consumers: List[EventConsumer] = []
        self.history: List[Event] = []
        self.max_history: int = 1000
        self._db_persist: bool = True
        # In-flight consumer deliveries, so flush() and the backlog cap have
        # something to count. Cleared as futures complete.
        self._pending: Set = set()
        self._pending_lock = threading.Lock()
        self.dispatch_dropped: int = 0

    def register_nanoagent(self, agent: Nanoagent):
        self.nanoagents.append(agent)

    def register_consumer(self, consumer: EventConsumer):
        self.consumers.append(consumer)

    def emit(self, event: Event):
        """Process event through nanoagent pipeline, then deliver to consumers."""
        # Store in memory history
        self.history.append(event)
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]

        # Run through nanoagent pipeline
        for agent in self.nanoagents:
            if agent.should_process(event):
                event = agent.process(event, self)
                if event.filtered:
                    self._persist_event(event)
                    return

        # Persist to DB
        self._persist_event(event)

        # Publish to Kafka
        try:
            from integrations.kafka_publisher import publish_event as kafka_publish
            kafka_publish(event.event_type, {
                "event_type": event.event_type,
                "run_id": event.run_id,
                "stage_id": event.stage_id,
                "lab_code": event.lab_code,
                "cluster_name": event.cluster_name,
                "outcome": event.outcome,
                "failure_class": event.failure_class,
                "message": event.message,
            })
        except Exception as e:
            logger.warning(f"Kafka publish failed for event {event.event_id}: {e}")

        # TARSy escalation check
        try:
            from integrations.tarsy_escalation import _escalation_tracker
            if event.event_type in ("evaluation.failed", "failure.unclassified", "remediation.failed"):
                _escalation_tracker.record_failure(event)
                if _escalation_tracker.should_escalate(event):
                    _escalation_tracker.escalate(event)
        except Exception:
            pass

        # Deliver to consumers — off the caller's thread, so a slow or
        # rate-limited downstream cannot stall the request that emitted.
        receivers = [c for c in self.consumers if c.should_receive(event)]
        if receivers:
            self._dispatch(event, receivers)

    def _dispatch(self, event: Event, receivers: List["EventConsumer"]):
        if _SYNC_DISPATCH:
            self._deliver(event, receivers)
            return

        with self._pending_lock:
            if len(self._pending) >= DISPATCH_MAX_PENDING:
                self.dispatch_dropped += 1
                logger.warning(
                    "Event consumer backlog at %d; dropped delivery for %s %s "
                    "(%d dropped since start). Event is persisted; forwarding is "
                    "best-effort.",
                    DISPATCH_MAX_PENDING, event.event_type, event.event_id,
                    self.dispatch_dropped,
                )
                return
            future = _get_pool().submit(self._deliver, event, receivers)
            self._pending.add(future)

        future.add_done_callback(self._forget)

    def _forget(self, future):
        with self._pending_lock:
            self._pending.discard(future)

    def _deliver(self, event: Event, receivers: List["EventConsumer"]):
        for consumer in receivers:
            try:
                consumer.deliver(event)
            except Exception as e:
                logger.error(f"Consumer {consumer.name} failed: {e}")

    def flush(self, timeout: float = 30.0) -> bool:
        """Block until in-flight consumer deliveries finish (tests, shutdown).

        Returns False if they did not finish within `timeout`.
        """
        import time as _t
        deadline = _t.monotonic() + timeout
        while True:
            with self._pending_lock:
                pending = list(self._pending)
            if not pending:
                return True
            remaining = deadline - _t.monotonic()
            if remaining <= 0:
                return False
            _wait_futures(pending, timeout=remaining)

    def _persist_event(self, event: Event):
        """Persist event to SQLite for durability across restarts."""
        if not self._db_persist:
            return
        db = None
        try:
            from db.database import get_session_factory
            from db.models import EventLog
            factory = get_session_factory()
            db = factory()
            log = EventLog(
                event_id=event.event_id,
                event_type=event.event_type,
                timestamp=datetime.fromisoformat(event.timestamp),
                run_id=event.run_id,
                stage_id=event.stage_id,
                lab_code=event.lab_code,
                cluster_name=event.cluster_name,
                outcome=event.outcome,
                failure_class=event.failure_class,
                message=event.message,
                priority=event.priority,
                systemic=event.systemic,
                filtered=event.filtered,
                blast_radius=event.blast_radius,
                metadata_json=event.metadata,
            )
            db.add(log)
            db.commit()
        except Exception as e:
            if db is not None:
                db.rollback()
            logger.warning(f"Event persist failed: {e}")
        finally:
            if db is not None:
                db.close()

    def get_recent(self, event_type: Optional[str] = None, limit: int = 50) -> List[Dict]:
        events = self.history
        if event_type:
            events = [e for e in events if e.event_type == event_type]
        return [e.to_dict() for e in events[-limit:]]

    def get_recent_for_cluster(self, cluster: str, limit: int = 20) -> List[Event]:
        return [e for e in self.history if e.cluster_name == cluster][-limit:]

    def get_recent_by_failure_class(self, failure_class: str, window_minutes: int = 15) -> List[Event]:
        cutoff = datetime.now(timezone.utc).timestamp() - (window_minutes * 60)
        return [
            e for e in self.history
            if e.failure_class == failure_class
            and datetime.fromisoformat(e.timestamp).timestamp() > cutoff
        ]


class Nanoagent:
    """Base class for nanoagents in the event processing pipeline."""
    name: str = "base"

    def should_process(self, event: Event) -> bool:
        return True

    def process(self, event: Event, bus: EventBus) -> Event:
        return event


class EventConsumer:
    """Base class for event consumers."""
    name: str = "base"

    def should_receive(self, event: Event) -> bool:
        return not event.filtered

    def deliver(self, event: Event):
        pass
