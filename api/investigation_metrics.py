"""Classification-quality metrics for investigations and the lifecycle feed.

Published from the API's 60 s refresh loop rather than computed at scrape
time: each signal is an aggregate over ``investigations`` or
``resolution_records``, and ``/metrics`` is scraped every 15 s (and is in the
probe path). Recomputing on scrape would put COUNTs in front of every probe.

Three signals, each answering a question the platform could not answer before
2026-12-07:

``stargate_investigations_by_verdict``
    Of the investigations created in the recent window, how many ended
    ACTIONABLE / TRANSIENT / UNKNOWN, and how many have no verdict at all
    (``none``). A completed report that never states a verdict is a
    prompt-compliance failure, not a diagnosis of "unknown", and the two were
    previously indistinguishable — both rendered as an empty cell.

    Deliberately windowed, not lifetime: a lifetime count only ever grows, so
    it can never show that the unclassified share is falling. The window
    defaults to 7 days (``STARGATE_INVESTIGATION_METRIC_WINDOW_DAYS``), which
    is long enough to be a rate and short enough to react within a week.

``stargate_investigation_review_backlog``
    Completed investigations nobody has reviewed, all-time. Review is the
    durable classification channel: an approval writes a ``KnowledgeEntry``
    keyed ``catalog_item:failure_class``, which retrieval matches when
    ``STARGATE_GATE_KNOWLEDGE_RETRIEVAL`` is on, and a
    TRANSIENT verdict also feeds learned suppression. Neither happens for a
    row sitting in the queue. A backlog is inherently a stock, so this one is
    not windowed.

``stargate_lifecycle_outcome_age_seconds``
    Age of the newest *newly written* reclamation record. This is the one
    signal that a stalled feed cannot fake: gap detections refresh existing
    episodes' timestamps every cycle, so their age stays small while no new
    teardown is ever observed. The feed in fact stopped on 2026-12-03 (the
    AAP cache was only refreshed by a dashboard page load) and four days of
    investigations ran without lifecycle evidence. If no record has ever
    been written the gauge is left unset rather than given a made-up age;
    absence is visible with ``absent()``.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional

VERDICTS = ("ACTIONABLE", "TRANSIENT", "UNKNOWN", "none")

WINDOW_DAYS_ENV = "STARGATE_INVESTIGATION_METRIC_WINDOW_DAYS"
DEFAULT_WINDOW_DAYS = 7


def window_days() -> int:
    try:
        value = int(os.environ.get(WINDOW_DAYS_ENV, DEFAULT_WINDOW_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_DAYS
    return value if value > 0 else DEFAULT_WINDOW_DAYS


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """SQLite returns naive datetimes; everything here is UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def refresh(db, now: Optional[datetime] = None) -> None:
    """Recompute the investigation/lifecycle gauges. Never raises."""
    from sqlalchemy import func

    from api.metrics import (
        investigation_review_backlog,
        investigations_by_verdict,
        lifecycle_outcome_age,
    )
    from db.models import InvestigationRecord, ResolutionRecord

    stamp = now or datetime.now(timezone.utc)
    since = stamp - timedelta(days=window_days())

    # `as_string()` compiles to ->> on PostgreSQL and JSON_EXTRACT on SQLite,
    # so the same expression works in production and in the unit tests.
    verdict = func.coalesce(
        InvestigationRecord.trust_dimensions["verdict"].as_string(), "none"
    )
    try:
        rows = (
            db.query(verdict, func.count())
            .filter(InvestigationRecord.created_at >= since)
            .group_by(verdict)
            .all()
        )
        seen = set()
        for value, count in rows:
            label = str(value or "none")
            seen.add(label)
            investigations_by_verdict.labels(verdict=label).set(int(count))
        # A verdict that used to occur and no longer does must go to zero, not
        # keep its last value: this is a snapshot of a window, not a counter.
        for label in VERDICTS:
            if label not in seen:
                investigations_by_verdict.labels(verdict=label).set(0)
    except Exception:
        db.rollback()

    try:
        backlog = db.query(func.count(InvestigationRecord.id)).filter(
            InvestigationRecord.status == "complete",
            InvestigationRecord.review_state == "unreviewed",
        ).scalar()
        investigation_review_backlog.set(int(backlog or 0))
    except Exception:
        db.rollback()

    try:
        newest = db.query(func.max(ResolutionRecord.resolved_at)).filter(
            ResolutionRecord.failure_class == "lifecycle_complete"
        ).scalar()
        newest = _as_utc(newest)
        if newest is not None:
            lifecycle_outcome_age.set(
                max(0.0, (stamp - newest).total_seconds())
            )
    except Exception:
        db.rollback()
