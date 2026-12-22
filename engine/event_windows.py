"""Declared event windows: rehearsal and event load must not poison baselines.

RH1 (Jan 18–22 2027) is preceded by ~3 weeks of rehearsal-scale provisioning.
Every rolling baseline that compares against "recent" data inherits that load,
which fails two ways at once: a real event-day problem looks normal *during*
the window (the baseline is inflated), and everything looks spuriously
"recovered" *after* it (the baseline cratered). The fix is not smarter
statistics — it is a declared window the baselines are told to exclude.

The windows are DATA, not code (the W4 decision in the RH1 infra work plan):
the operator declares them wherever config lives, this module reads them, and
the baseline consumers exclude rows that fall inside them. Until a window is
declared this module is inert — every consumer behaves exactly as before.

Source: ``STARGATE_EVENT_WINDOWS`` — a JSON list of objects with ``label``,
``start`` and ``end``. Date-only values are allowed; a date-only ``end`` means
end-of-day UTC. Malformed entries are skipped with a warning and never break
the evaluator: a bad declaration must degrade to "no window", not to a crash.

    STARGATE_EVENT_WINDOWS='[
      {"label": "rh1-rehearsal", "start": "2026-12-01", "end": "2026-12-22"},
      {"label": "rh1-event", "start": "2027-01-18", "end": "2027-01-22"}
    ]'

Honest limits:
* A window that covers the whole baseline range leaves the baseline with no
  data — the consumers' existing insufficient-history guards then decline to
  answer, which is the correct behavior (say nothing rather than guess).
* Exclusion is time-based only: within a declared window, a REAL failure is
  excluded from the baseline too. The windows must therefore be declared
  narrowly — the event week, the rehearsal weeks — never open-ended.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

logger = logging.getLogger("stargate.event_windows")

ENV_VAR = "STARGATE_EVENT_WINDOWS"


@dataclass(frozen=True)
class EventWindow:
    label: str
    start: datetime
    end: datetime

    def contains(self, at: datetime) -> bool:
        return self.start <= at < self.end


def _as_utc(value: Any) -> Optional[datetime]:
    """Parse an ISO date or datetime into an aware UTC datetime.

    A date-only value means midnight UTC; for ``end`` the caller widens it to
    end-of-day, because "the rehearsal ended Dec 22" means the whole day.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    try:
        if "T" not in text and " " not in text and ":" not in text:
            parsed = datetime.fromisoformat(text)
            return parsed.replace(tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse(raw: str) -> List[EventWindow]:
    windows: List[EventWindow] = []
    try:
        entries = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("%s is not valid JSON; no event windows declared", ENV_VAR)
        return windows
    if not isinstance(entries, list):
        logger.warning("%s is not a JSON list; no event windows declared", ENV_VAR)
        return windows
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        start = _as_utc(entry.get("start"))
        end = _as_utc(entry.get("end"))
        date_only = bool(entry.get("end")) and "T" not in str(entry.get("end")) \
            and ":" not in str(entry.get("end"))
        if date_only and end is not None:
            # A date-only end is the whole day, so the window runs to the
            # next midnight — exclusive end, no off-by-one at the boundary.
            end = end + timedelta(days=1)
        label = str(entry.get("label") or "declared-window").strip()
        if start is None or end is None or end <= start:
            logger.warning(
                "Skipping malformed event window %r: start=%r end=%r",
                label, entry.get("start"), entry.get("end"),
            )
            continue
        windows.append(EventWindow(label=label, start=start, end=end))
    return windows


_CACHE: dict = {"raw": None, "windows": []}


def load_event_windows() -> List[EventWindow]:
    """The declared windows, parsed once per distinct env value."""
    raw = os.environ.get(ENV_VAR, "")
    if _CACHE["raw"] != raw:
        _CACHE["raw"] = raw
        _CACHE["windows"] = _parse(raw) if raw else []
    return _CACHE["windows"]


def in_event_window(at: Optional[datetime] = None) -> Optional[str]:
    """The label of the window containing ``at``, or None.

    Returns the first matching label; windows should not overlap, but if they
    do the first declaration wins and that is stated here rather than hidden.
    """
    if at is None:
        at = datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    for window in load_event_windows():
        if window.contains(at):
            return window.label
    return None


def exclusion_condition(column):
    """A SQLAlchemy condition excluding rows inside declared windows.

    Inert when nothing is declared: the caller's query is unchanged. With
    windows declared, a row's timestamp must fall outside every one of them.
    Built as plain between-clauses so the database does the work, not Python.
    """
    windows = load_event_windows()
    if not windows:
        return None
    conditions = []
    for window in windows:
        conditions.append(~column.between(window.start, window.end))
    from sqlalchemy import and_
    return and_(*conditions)


def window_labels_overlapping(start: datetime, end: datetime) -> List[str]:
    """Labels of declared windows overlapping [start, end) — for reporting."""
    return [
        w.label for w in load_event_windows()
        if w.start < end and start < w.end
    ]
