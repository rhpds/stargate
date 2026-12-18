"""Catalogue entity health — is each published item working right now?

The question is not "is the platform healthy" but "which catalogue items are
currently failing", asked in the vocabulary a course owner recognises
(``program.item``) rather than in namespace names. An entity here is a
catalogue item at ``program.item`` granularity: the deployment stage
(``.prod``/``.dev``) is deliberately dropped so that a stage flip does not
split one item into two histories.

Source of truth is ``mv_lab_eval_summary``, never ``evaluations``.

  * ``mv_lab_eval_summary`` is rebuilt every 60 s by
    ``db.summary_refresh.refresh_labs`` over a **24-hour rolling window**
    (``db/summary_refresh.py::_window``). It is 5,439 rows, so reading it is
    free and the "right now" claim is exactly what the table means.
  * A live aggregate over ``evaluations`` is not an option: measured
    2026-12-16 on 10 M rows, the windowed catalogue join takes ~81 s at 30
    days and sid-only aggregation still ~47 s, because the sid lives inside
    ``lab_code`` and there is no expression index for it.

So the only join this endpoint performs is in Python, between the summary rows
and a cached ``sid -> ci_slug`` map built from ``lab_mappings``. That also
keeps the regex work out of SQL, which is what makes the endpoint testable on
SQLite.

Two honesty lines matter more than the ranking:

  * **Attribution is imperfect.** ``lab_mappings`` is refreshed separately, so a
    live namespace can exist before its mapping does. Those rows are still named
    from the namespace suffix (source ``suffix``) rather than dropped, and
    ``coverage`` reports how much of the window was attributed by mapping
    versus by name only versus not at all.
  * **Not every lab code is a catalogue item.** The 24 h window also contains
    StarGate's own instrumentation: LLM endpoints (``gpt-oss-120b``, and model
    probes that record the model id as the lab code, ``us.anthropic.claude-*``),
    ``babylon-prod``, ``(credential)``. Ranking by failures puts those at the top
    of the page, because a 25-evaluation probe that fails every time is the
    *most* broken thing present, and that is not what a catalogue owner is
    looking at. They are classified as ``infrastructure`` and reported in
    ``coverage``, not ranked, unless explicitly requested. The same rule catches
    a catalogue slug whose mapping has not landed yet: a dotted lab code is only
    trusted as a catalogue entity when the catalogue already knows that slug,
    and the count is exposed so that case cannot hide.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from db.database import get_db

logger = logging.getLogger("stargate.dashboard.catalogue")

router = APIRouter()

# Kept in step with db/summary_refresh.py::_window, which builds the summary
# over exactly this horizon. If that window changes, this label is a lie.
WINDOW_HOURS = 24

DEFAULT_ERROR_RATE = 0.10
DEFAULT_MAPPING_TTL_SECONDS = 300.0
DEFAULT_STALE_SECONDS = 600.0

# A sandbox lab code is sandbox-<sid>-<namespace suffix>.
_SID = re.compile(r"^sandbox-([a-z0-9]+)-")
_NAMESPACE = re.compile(r"^sandbox-([a-z0-9]+)-(.+)$")
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
# AgnosticV/Babylon lab codes: LB1066, LB2142.
_LAB_CODE = re.compile(r"^[A-Za-z]{1,4}[0-9]+$")
_STAGES = frozenset({"prod", "dev", "stage", "staging", "test", "event"})

# When one entity is reached by more than one route, prefer the more
# authoritative one. A mapping row is written by the lab-mapping collector; a
# suffix is only the tail of a namespace name.
_SOURCE_RANK = {"mapping": 0, "slug": 1, "suffix": 2, "unmapped": 3, "infrastructure": 4}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("%s is not a number (%r); using %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("%s must be positive (%r); using %s", name, raw, default)
        return default
    return value


def _error_rate() -> float:
    rate = _float_env("STARGATE_CATALOGUE_ERROR_RATE", DEFAULT_ERROR_RATE)
    if rate > 1:
        logger.warning("STARGATE_CATALOGUE_ERROR_RATE is a fraction, not a "
                       "percentage (%s); using %s", rate, DEFAULT_ERROR_RATE)
        return DEFAULT_ERROR_RATE
    return rate


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

def _normalise_slug(raw: Optional[str]) -> Optional[str]:
    """Return a usable catalogue slug, or None.

    Rejects the junk that ``ci_slug`` actually contains in production:
    unrendered ``{{ config }}`` Jinja, boolean strings, and duration strings
    such as ``6d23h`` (22,531 and ~22 rows respectively). Those live in
    wildcard mapping rows; rejecting them here is why this endpoint does not
    depend on that data being repaired.
    """
    slug = (raw or "").strip()
    if not slug or not _SLUG.match(slug) or "." not in slug:
        return None
    parts = slug.split(".")
    if len(parts) >= 3 and parts[-1].lower() in _STAGES:
        parts = parts[:-1]
    if len(parts) < 2 or not all(parts):
        return None
    return ".".join(parts)


def _resolve(lab_code: Optional[str], mappings: Dict[str, str],
             registry: Set[str], known_slugs: Set[str]) -> Tuple[str, str, Optional[str]]:
    """Map a lab code to (entity, source, sid).

    ``registry`` is every ``lab_mappings.lab_code`` — the catalogue's own list of
    lab codes. ``known_slugs`` is every ``ci_slug`` it knows. A lab code that is
    neither sandbox-shaped, lab-code shaped, nor a *known* slug is StarGate's own
    instrumentation, not a catalogue item: model probes record their model id as
    the lab code (``us.anthropic.claude-sonnet-4-6``), and those are dotted.
    """
    code = (lab_code or "").strip()
    if not code:
        return "", "infrastructure", None

    slug = _normalise_slug(code)
    if slug:
        # A dotted lab code only counts as a catalogue entity if the catalogue
        # knows that slug. Otherwise it is a model id, not a lab.
        return (slug, "slug", None) if slug in known_slugs else (code, "infrastructure", None)

    match = _NAMESPACE.match(code)
    if match:
        sid, suffix = match.group(1), match.group(2).strip()
        mapped = mappings.get(sid)
        if mapped:
            return mapped, "mapping", sid
        if suffix and _SLUG.match(suffix) and not suffix.isdigit():
            # The suffix names the catalogue item even when the mapping
            # is missing, so do not lose it.
            return suffix, "suffix", sid
        return code, "unmapped", sid

    catalogue_shaped = code in registry or _LAB_CODE.match(code)
    return code, ("unmapped" if catalogue_shaped else "infrastructure"), None


# ---------------------------------------------------------------------------
# Mapping cache
# ---------------------------------------------------------------------------

_MAPPING_LOCK = threading.Lock()
_MAPPING_CACHE: Dict[str, Any] = {
    "expires": 0.0,
    "mappings": {},
    "registry": set(),
    "slugs": set(),
    "rows_scanned": 0,
    "collisions": 0,
}


def reset_mapping_cache() -> None:
    """Drop the cached sid mapping. Tests need this; so would an operator."""
    with _MAPPING_LOCK:
        _MAPPING_CACHE.update(expires=0.0, mappings={}, registry=set(), slugs=set(),
                              rows_scanned=0, collisions=0)


def _mappings(db: Session, ttl: float, now: float
              ) -> Tuple[Dict[str, str], Set[str], Set[str], int, int, bool]:
    """Return (sid -> slug, lab-code registry, known slugs, rows, collisions, cached).

    Loading the mapping table is a 91 ms sequential scan (measured 2026-12-16),
    which is affordable once per TTL and wasteful once per page load. The cache
    is per-process, so two API replicas each pay one scan per TTL.
    """
    from db.models import LabMapping

    cache = _MAPPING_CACHE
    if now < cache["expires"] and cache["mappings"]:
        return (cache["mappings"], cache["registry"], cache["slugs"],
                cache["rows_scanned"], cache["collisions"], True)

    with _MAPPING_LOCK:
        # Re-check: another request may have filled it while we waited.
        if now < cache["expires"] and cache["mappings"]:
            return (cache["mappings"], cache["registry"], cache["slugs"],
                    cache["rows_scanned"], cache["collisions"], True)

        mappings: Dict[str, str] = {}
        registry: Set[str] = set()
        slugs: Set[str] = set()
        rows_scanned = 0
        collisions = 0
        query = (
            db.query(LabMapping.lab_code, LabMapping.namespace_pattern, LabMapping.ci_slug)
            .filter(
                LabMapping.namespace_pattern.isnot(None),
                LabMapping.namespace_pattern.like("sandbox-%"),
                LabMapping.ci_slug.isnot(None),
            )
        )
        for lab_code, pattern, raw_slug in query:
            rows_scanned += 1
            if lab_code:
                registry.add(lab_code)
            slug = _normalise_slug(raw_slug)
            if slug is None:
                continue
            slugs.add(slug)
            matched = _SID.match(pattern or "")
            if not matched:
                continue
            sid = matched.group(1)
            known = mappings.get(sid)
            if known is None:
                mappings[sid] = slug
            elif known != slug:
                # 123,728 of 123,729 sids map 1:1; a collision is a defect we
                # report rather than hide. Pick the stable, lexical winner so
                # repeated calls agree with each other.
                collisions += 1
                mappings[sid] = min(known, slug)

        cache.update(
            expires=now + ttl,
            mappings=mappings,
            registry=registry,
            slugs=slugs,
            rows_scanned=rows_scanned,
            collisions=collisions,
        )
        return mappings, registry, slugs, rows_scanned, collisions, False


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _split_entity(entity: str) -> Tuple[Optional[str], Optional[str]]:
    program, _, item = entity.partition(".")
    return (program, item) if item else (None, entity or None)


def _status(total: int, failed: int, error_rate: float) -> str:
    # Error and warning are about failures only. ``health_rate`` below keeps the
    # rest of the app's convention, where a warning still counts as healthy, so
    # the two numbers can look inconsistent on purpose: it is the difference
    # between "did it pass" and "should an owner look at it".
    if total and failed / total >= error_rate:
        return "error"
    if failed > 0:
        return "warning"
    return "success"


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

@router.get("/dashboard/catalogue-entities")
def dashboard_catalogue_entities(
    limit: int = Query(50, ge=1, le=500),
    status: Optional[str] = Query(None, pattern="^(success|warning|error)$"),
    program: Optional[str] = None,
    include_unmapped: bool = True,
    include_infrastructure: bool = False,
    db: Session = Depends(get_db),
):
    """Catalogue entity health over the summary window, worst first.

    ``summary`` describes the whole window's catalogue universe; ``returned``
    and ``truncated`` describe the filtered page. Filtering is presentation
    only — it never changes the totals, so a filtered view cannot pretend the
    fleet is smaller than it is. Infrastructure rows are the one exception:
    they are outside the catalogue universe and counted separately in
    ``coverage`` unless ``include_infrastructure`` is set.
    """
    started = time.monotonic()
    error_rate = _error_rate()
    ttl = _float_env("STARGATE_CATALOGUE_MAPPING_TTL_SECONDS", DEFAULT_MAPPING_TTL_SECONDS)
    stale_after = _float_env("STARGATE_CATALOGUE_STALE_SECONDS", DEFAULT_STALE_SECONDS)
    mappings, registry, slugs, rows_scanned, collisions, cache_hit = _mappings(
        db, ttl, started)

    from db.models import MVLabEvalSummary

    rows = (
        db.query(
            MVLabEvalSummary.lab_code,
            MVLabEvalSummary.cluster_name,
            MVLabEvalSummary.total_evals,
            MVLabEvalSummary.passed,
            MVLabEvalSummary.failed,
            MVLabEvalSummary.warned,
            MVLabEvalSummary.top_failure_class,
            MVLabEvalSummary.last_evaluated_at,
            MVLabEvalSummary.updated_at,
        )
        .all()
    )

    entities: Dict[str, Dict[str, Any]] = {}
    lab_codes: Set[str] = set()
    labs_by_source: Dict[str, Set[str]] = {
        source: set()
        for source in ("mapping", "suffix", "slug", "unmapped", "infrastructure")
    }
    evals_by_source: Dict[str, int] = {source: 0 for source in labs_by_source}
    evaluations = 0
    infrastructure_evaluations = 0
    infrastructure_entities: Set[str] = set()
    infrastructure_failed = 0
    as_of: Optional[datetime] = None

    for row in rows:
        lab_code = row.lab_code or ""
        entity, source, sid = _resolve(lab_code, mappings, registry, slugs)

        total = row.total_evals or 0
        failed = row.failed or 0
        passed = row.passed or 0
        warned = row.warned or 0

        lab_codes.add(lab_code)
        labs_by_source[source].add(lab_code)
        evaluations += total
        evals_by_source[source] += total
        if source == "infrastructure":
            # Counted here rather than from the buckets so the summary is the
            # same whether or not those rows were rendered.
            infrastructure_evaluations += total
            infrastructure_failed += failed
            infrastructure_entities.add(entity)

        # Freshness is a property of the summary, not of what this page chose
        # to render, so it is recorded even for rows that are skipped below.
        if row.updated_at is not None and (as_of is None or row.updated_at > as_of):
            as_of = row.updated_at

        if source == "infrastructure" and not include_infrastructure:
            continue

        bucket = entities.get(entity)
        if bucket is None:
            bucket = entities[entity] = {
                "entity": entity,
                "source": source,
                "sid": sid,
                "evaluations": 0,
                "passed": 0,
                "failed": 0,
                "warned": 0,
                "clusters": set(),
                "lab_codes": set(),
                "failure_weights": {},
                "last_evaluated_at": None,
            }
        elif _SOURCE_RANK[source] < _SOURCE_RANK[bucket["source"]]:
            bucket["source"] = source
            bucket["sid"] = sid

        bucket["evaluations"] += total
        bucket["passed"] += passed
        bucket["failed"] += failed
        bucket["warned"] += warned
        bucket["lab_codes"].add(lab_code)
        if row.cluster_name:
            bucket["clusters"].add(row.cluster_name)
        if row.top_failure_class and failed:
            # The summary carries only each lab's top class, not exact counts,
            # so this is a plurality weighted by that lab's failures — an
            # ordering hint, not a sum.
            weights = bucket["failure_weights"]
            weights[row.top_failure_class] = weights.get(row.top_failure_class, 0) + failed
        if row.last_evaluated_at is not None:
            if (bucket["last_evaluated_at"] is None
                    or row.last_evaluated_at > bucket["last_evaluated_at"]):
                bucket["last_evaluated_at"] = row.last_evaluated_at

    records: List[Dict[str, Any]] = []
    totals = {"passed": 0, "failed": 0, "warned": 0}
    status_counts = {"success": 0, "warning": 0, "error": 0}
    catalogue_entity_count = 0

    for bucket in entities.values():
        total = bucket["evaluations"]
        failed = bucket["failed"]
        passed = bucket["passed"]
        warned = bucket["warned"]
        state = _status(total, failed, error_rate)

        # ``summary`` describes the catalogue universe whether or not
        # infrastructure was rendered alongside it, so the two never mix.
        if bucket["source"] != "infrastructure":
            catalogue_entity_count += 1
            status_counts[state] += 1
            totals["passed"] += passed
            totals["failed"] += failed
            totals["warned"] += warned

        weights = bucket["failure_weights"]
        top_failure = max(weights, key=lambda name: (weights[name], name)) if weights else None
        program_name, item = _split_entity(bucket["entity"])

        records.append({
            "entity": bucket["entity"],
            "program": program_name,
            "item": item,
            "source": bucket["source"],
            "status": state,
            "sid": bucket["sid"],
            "evaluations": total,
            "passed": passed,
            "failed": failed,
            "warned": warned,
            # Same convention as every other StarGate summary: a warning is not
            # a failure. ``status`` is the failure gate; this is the score.
            "health_rate": round((passed + warned) / total * 100, 1) if total else 0.0,
            "failure_rate": round(100.0 * failed / total, 1) if total else 0.0,
            "top_failure_class": top_failure,
            "clusters": sorted(bucket["clusters"]),
            "lab_codes": len(bucket["lab_codes"]),
            "last_evaluated_at": _iso(bucket["last_evaluated_at"]),
        })

    # Worst first: the reason to open this page is a red row, not a busy one.
    records.sort(key=lambda row: (-row["failed"], -row["evaluations"], row["entity"]))

    selected = records
    if not include_unmapped:
        selected = [row for row in selected if row["source"] != "unmapped"]
    if status:
        selected = [row for row in selected if row["status"] == status]
    if program:
        selected = [row for row in selected if row["program"] == program]
    matched = len(selected)
    selected = selected[:limit]

    evaluated_total = totals["passed"] + totals["failed"] + totals["warned"]
    catalogue_evaluations = evaluations - infrastructure_evaluations
    mapped_evaluations = evals_by_source["mapping"]
    named_evaluations = (mapped_evaluations + evals_by_source["suffix"]
                         + evals_by_source["slug"])
    now = datetime.now(timezone.utc)
    age = None
    if as_of is not None:
        reference = as_of if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
        age = max(0.0, (now - reference).total_seconds())

    return {
        "generated_at": now.isoformat(),
        "window_hours": WINDOW_HOURS,
        "as_of": _iso(as_of),
        "age_seconds": round(age, 1) if age is not None else None,
        "stale": age is None or age > stale_after,
        "stale_after_seconds": stale_after,
        "error_rate": error_rate,
        "summary": {
            "entities": catalogue_entity_count,
            "evaluations": catalogue_evaluations,
            "passed": totals["passed"],
            "failed": totals["failed"],
            "warned": totals["warned"],
            "health_rate": (round((totals["passed"] + totals["warned"]) / evaluated_total * 100, 1)
                            if evaluated_total else 0.0),
            "success": status_counts["success"],
            "warning": status_counts["warning"],
            "error": status_counts["error"],
            # Outside the catalogue universe: reported so that a page rendered
            # with ``include_infrastructure`` still reconciles with ``coverage``.
            "infrastructure": {
                "entities": len(infrastructure_entities),
                "evaluations": infrastructure_evaluations,
                "failed": infrastructure_failed,
            },
        },
        "coverage": {
            "lab_codes": len(lab_codes),
            "lab_codes_mapped": len(labs_by_source["mapping"]),
            "lab_codes_named_only": len(labs_by_source["suffix"]),
            "lab_codes_slug": len(labs_by_source["slug"]),
            "lab_codes_unmapped": len(labs_by_source["unmapped"]),
            "lab_codes_infrastructure": len(labs_by_source["infrastructure"]),
            "evaluations": evaluations,
            "evaluations_catalogue": catalogue_evaluations,
            "evaluations_infrastructure": infrastructure_evaluations,
            "evaluations_mapped_pct": (round(100.0 * mapped_evaluations / catalogue_evaluations, 1)
                                       if catalogue_evaluations else 0.0),
            "evaluations_resolved_pct": (round(100.0 * named_evaluations / catalogue_evaluations, 1)
                                         if catalogue_evaluations else 0.0),
            "mapping_rows_scanned": rows_scanned,
            "mapping_sids": len(mappings),
            "mapping_collisions": collisions,
            "mapping_cache": "hit" if cache_hit else "miss",
        },
        "returned": len(selected),
        "matched": matched,
        "truncated": matched > len(selected),
        "entities": selected,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
