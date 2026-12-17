"""Ranked, explainable selection of the one action a proposal carries.

`db.repository._queue_investigation_action` used to pick the queued action
with `sorted(candidates)[0]` — the alphabetically first string. On the
2026-12-17 ledger, 421 of 537 queued investigation actions had both an
observation and a mutation among their candidates, and string order alone
decided: 378 times the observation won (`inspect_` sorts before `restart_`),
43 times the mutation won (`cleanup_` and `create_` sort before `inspect_`).
Neither outcome came from a rule anyone chose, so the split could not be
tuned, explained, or defended to an approver.

The majority of the accidental split is the conservative one, so this module
keeps observation-first — but as a stated rule (`PREFER_READ_ONLY`) with the
reason recorded on every row, instead of a side effect of sorting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional

from engine.catalog_loader import RISK_ORDER

#: Prefer a non-mutating observation when one is available. Flip to False to
#: prefer the action that changes state; the ranking below then reverses and
#: every row still records why it chose.
PREFER_READ_ONLY = True

#: Actions that only observe cluster state. The catalog does not declare this
#: property per entry, so the prefix convention is the only signal available.
#: A rename changes the answer — which is why every selection stores its
#: reasoning instead of relying on the name alone.
READ_ONLY_PREFIXES = ("inspect_", "check_")

#: Ranked after every entry the catalog knows, because an unknown action has
#: no declared risk and no command list to execute.
_UNKNOWN_RISK = 99

POLICY = "read-only-first, then lowest risk, then no-approval, then id"

#: `pending_actions.confidence` is NOT NULL, so an investigation that carries
#: no measured score cannot record "unknown" as NULL. 0.0 is a sentinel for
#: unmeasured, never a measurement; `confidence_basis` on the row tells the
#: two apart. A nullable column is the real fix and is not in this change.
UNMEASURED_CONFIDENCE = 0.0


@dataclass(frozen=True)
class Selection:
    """The chosen action, the full ranking, and why the first one won."""

    chosen: Optional[str]
    ranked: List[str] = field(default_factory=list)
    reason: str = ""
    policy: str = POLICY


def is_read_only(action_type: str) -> bool:
    """True when the action name follows the observation prefix convention."""
    return action_type.startswith(READ_ONLY_PREFIXES)


def select_action(
    candidates: Iterable[str],
    catalog: Optional[Iterable[object]] = None,
) -> Selection:
    """Rank `candidates` and return the chosen one with its reasoning.

    Ties are broken lexically only as a last resort, so the result does not
    depend on the order the caller happened to build the set in.
    """
    ids = sorted({c for c in candidates if c})
    if not ids:
        return Selection(chosen=None, ranked=[], reason="no candidates")

    entries = _entries_by_id(catalog)
    prefer_read_only = 0 if PREFER_READ_ONLY else 1

    def rank(action_type: str) -> tuple:
        entry = entries.get(action_type)
        read_only_rank = prefer_read_only if is_read_only(action_type) else 1 - prefer_read_only
        risk = RISK_ORDER.get(entry.risk, _UNKNOWN_RISK) if entry is not None else _UNKNOWN_RISK
        approval = 0 if (entry is not None and not entry.requires_approval) else 1
        return (read_only_rank, risk, approval, action_type)

    ranked = sorted(ids, key=rank)
    return Selection(chosen=ranked[0], ranked=ranked, reason=_explain(ranked[0], ranked))


def _entries_by_id(catalog: Optional[Iterable[object]]) -> Dict[str, object]:
    if not catalog:
        return {}
    return {getattr(entry, "id", ""): entry for entry in catalog if getattr(entry, "id", "")}


def _explain(chosen: str, ranked: List[str]) -> str:
    """Name the candidates that lost, so an approver can see what was declined."""
    read_only = [a for a in ranked if is_read_only(a)]
    mutating = [a for a in ranked if not is_read_only(a)]
    if read_only and mutating:
        if chosen in read_only:
            return "read-only preferred over an available mutation: declined " + ", ".join(mutating)
        return "mutation preferred over an available inspection: declined " + ", ".join(read_only)
    if mutating:
        return "no read-only candidate; ranked mutations by risk, approval, then id"
    return "only read-only candidates"


def investigation_confidence(trust_dimensions: Optional[dict]) -> tuple:
    """Return (value, basis) for a proposal's confidence.

    The investigation records its own measured confidence in
    `trust_dimensions.confidence`. That number was previously discarded while
    every queued row was stamped 0.8, which flattened the ranking signal the
    field exists to carry.
    """
    try:
        value = float((trust_dimensions or {}).get("confidence"))
    except (TypeError, ValueError):
        return UNMEASURED_CONFIDENCE, "unmeasured"
    if not 0.0 <= value <= 1.0:
        return UNMEASURED_CONFIDENCE, "unmeasured"
    return value, "investigation_trust"
