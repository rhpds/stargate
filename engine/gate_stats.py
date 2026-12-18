"""In-process tally of auto-investigation gate decisions.

The gate's skip reasons only ever existed as log lines. On 2026-12-18 the
Investigations page read "0 of 400 today · anomalous 0 of 200 (the binding
cap)" while one api pod had taken 2,728 decisions in 30 hours and queued none:
2,700 of them were ``learned: <class> on <catalog> was TRANSIENT`` and the
budget counters were empty. The label named the wrong mechanism. Counting
decisions where they are made makes the real reason reportable without a new
table or a write per decision.

Deliberately pod-local and bounded. The api runs more than one replica and
each scans independently, so a snapshot describes one process — the stats
endpoint says so rather than implying a fleet total.
"""

from __future__ import annotations

import threading
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from typing import Optional

#: Ordered matchers, first hit wins. Mirrors the skip vocabulary in
#: ``should_auto_investigate``; ``attention=`` is checked last because it also
#: prefixes the two *proceed* reasons.
_REASON_KEYS = (
    ("not an RHDP namespace", "not-rhdp"),
    ("learned:", "learned-transient"),
    ("override learned suppression", "learned-overridden"),
    ("already investigated", "recent"),
    ("known-diagnosis recurrence", "known-diagnosis"),
    ("pattern covered", "pattern-covered"),
    ("rate limit", "catalog-hour-limit"),
    ("daily anomalous investigation budget", "anomalous-budget"),
    ("daily investigation budget", "daily-budget"),
    ("watch_and_wait", "self-resolves"),
    ("attention=provisioning", "provisioning"),
    ("attention=expected", "expected"),
)

_MAX_DECISIONS = 20000

_lock = threading.Lock()
_decisions: deque = deque(maxlen=_MAX_DECISIONS)


def reason_key(reason: str) -> str:
    """Collapse a free-form gate reason into a stable, countable label."""
    text = reason or ""
    for needle, key in _REASON_KEYS:
        if needle in text:
            return key
    if text.startswith("attention=stuck") or text.startswith("attention=anomalous"):
        return "eligible"
    return "other"


def record_decision(proceed: bool, reason: str, at: Optional[datetime] = None) -> None:
    """Tally one gate decision. Never raises — instrumentation must not gate."""
    try:
        when = at or datetime.now(timezone.utc)
        with _lock:
            _decisions.append((when, bool(proceed), reason_key(reason)))
    except Exception:  # pragma: no cover - defensive
        pass


def snapshot(hours: int = 24, now: Optional[datetime] = None) -> dict:
    """Summarise this process's decisions inside the last ``hours``."""
    window = max(int(hours or 24), 1)
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=window)
    with _lock:
        recent = [d for d in _decisions if d[0] >= cutoff]
    skipped = Counter(key for _, proceed, key in recent if not proceed)
    queued = sum(1 for _, proceed, _ in recent if proceed)
    top = skipped.most_common(1)
    return {
        "window_hours": window,
        "scope": "this api process",
        "decisions": len(recent),
        "queued": queued,
        "skipped": len(recent) - queued,
        "by_reason": dict(skipped.most_common()),
        "top_skip": {"reason": top[0][0], "count": top[0][1]} if top else None,
        "oldest_decision_at": min((d[0].isoformat() for d in recent), default=None),
    }


def reset() -> None:
    """Clear the tally (tests only)."""
    with _lock:
        _decisions.clear()
