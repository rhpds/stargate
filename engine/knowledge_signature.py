"""Knowledge signatures name the failure, not the sandbox that produced it.

A knowledge entry is keyed ``{catalog_item}:{failure_class}``. It used to be
keyed ``{lab_code}:{failure_class}``, and ``lab_code`` is an ephemeral sandbox
namespace (``sandbox-66lf5-ocp4-cluster``). Of 2,017 lab codes in the 2026-12
review backlog, 1,725 appear exactly once: a sandbox name never recurs, so an
exact match in ``find_knowledge`` could never fire and the version-bump path
in ``publish_reviewed_knowledge`` could never run. Every approval instead
added another near-duplicate competing for the three slots the retriever
returns, which is why the review act had no payoff.

The catalog item is the stable half of a sandbox name — ``sandbox-66lf5-
ocp4-cluster`` becomes ``ocp4-cluster`` — and is the unit a lab author can
act on. A non-sandbox lab code (``showroom-soundcheck-dev``) is used as its
own catalog item, so it is just as stable.

Failure classes are stored as comma-joined lists in whatever order the
evaluators produced: ``namespace_missing, vmi_not_running`` and
``vmi_not_running,namespace_missing`` are the same failure. The class set is
therefore sorted and de-duplicated before it enters a signature.
"""

from __future__ import annotations

from typing import Set, Tuple

from engine.namespace import strip_sandbox_prefix

UNKNOWN_FAILURE_CLASS = "unknown"
UNKNOWN_CATALOG_ITEM = "unknown"

EXACT_MATCH = 1.0
PARTIAL_MATCH = 0.7


def _class_set(failure_class: str | None) -> Set[str]:
    return {part.strip().lower() for part in (failure_class or "").split(",") if part.strip()}


def normalize_failure_class(failure_class: str | None) -> str:
    """Canonical form of a comma-joined failure-class list: sorted, deduped."""
    return ",".join(sorted(_class_set(failure_class))) or UNKNOWN_FAILURE_CLASS


def catalog_item_for(lab_code: str | None) -> str:
    """The stable half of a lab code: the catalog item slug.

    ``sandbox-ab12c-ocp4-cluster`` -> ``ocp4-cluster``. A code that is not a
    sandbox namespace is returned unchanged.
    """
    return strip_sandbox_prefix((lab_code or "").strip()) or UNKNOWN_CATALOG_ITEM


def knowledge_signature(lab_code: str | None, failure_class: str | None) -> str:
    return f"{catalog_item_for(lab_code)}:{normalize_failure_class(failure_class)}"


def parse_signature(signature: str | None) -> Tuple[str, Tuple[str, ...]]:
    """Split a stored signature into (catalog item, normalized class tuple).

    Also reads the legacy ``{lab_code}:...`` form, so a row published before
    the re-key still parses safely.
    """
    catalog, _, classes = (signature or "").partition(":")
    normalized = normalize_failure_class(classes)
    return catalog, tuple(c for c in normalized.split(",") if c)


def match_score(signature: str | None, lab_code: str | None,
                failure_class: str | None) -> float:
    """How well a stored entry covers this failure.

    ``1.0`` — same catalog item and the same class set. This is the case the
    re-key makes reachable.
    ``0.7`` — the entry covers at least one of this investigation's classes,
    under any catalog item: the same failure usually looks the same in another
    lab. This replaces the old ``failure_class in row.signature`` substring
    test, which matched a class to any signature that merely contained the
    text.
    ``0.0`` — no overlap. An investigation with no failure class matches
    nothing; it must not inherit whatever "unknown" entries happen to exist.
    """
    row_catalog, row_classes = parse_signature(signature)
    wanted = _class_set(failure_class)
    have = set(row_classes) - {UNKNOWN_FAILURE_CLASS}
    if not wanted:
        return 0.0
    if row_catalog == catalog_item_for(lab_code) and wanted == have:
        return EXACT_MATCH
    return PARTIAL_MATCH if wanted & have else 0.0
