"""The Investigations page must report what is actually happening.

Four failures motivated this file, all found on 2026-12-10 against the live
cluster:

1. `/dashboard/investigations/stats` returned `anomalous_max: max_per_day`
   (400) while `engine/attention_classifier.py` step 7b was refusing at
   `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY` (25). The page therefore read
   "25 of 400" at the exact moment the anomalous budget had closed for the day,
   and 538 distinct failing labs went uninvestigated in ten hours.
2. `frontend/src/pages/Investigations.tsx` read `auto_investigate`,
   `investigations_today` and `daily_limit` — three names the handler has never
   returned — so `??` fallbacks rendered "ON · 0 of 200" regardless of reality.
3. `unreviewed` did not exist; `queue_depth` (queued/dispatched) was labelled
   "queue" and read 0 while 25 investigations waited for review.
4. `/dashboard/investigations?include_total=true` returned `total: len(page)`,
   so a page of 25 rendered "Showing 25 of 25" against a 3,218-row backlog.

The field-contract test below reads the page source and asserts every stats
field it reads is in the payload, so a handler rename fails the build instead
of degrading into a silent fallback.
"""

import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

STATS_ENV = {
    "STARGATE_AUTO_INVESTIGATE": "true",
    "STARGATE_INVESTIGATE_MAX_PER_DAY": "400",
    "STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY": "200",
}


def _seed(rows):
    """Insert investigations straight into the test DB.

    `rows` items are (status, review_state) or (status, review_state, minutes_ago).
    """
    from tests.conftest import TestSession
    from db.models import InvestigationRecord

    db = TestSession()
    try:
        from datetime import timedelta
        for i, row in enumerate(rows):
            status, review_state = row[0], row[1]
            minutes_ago = row[2] if len(row) > 2 else 0
            db.add(InvestigationRecord(
                job_id=f"stats-contract-{status}-{i}",
                lab_code=f"lab-{i}",
                cluster="ocpv06",
                trigger_type="auto_anomalous",
                status=status,
                review_state=review_state,
                fallback=False,
                diagnosis_version=1,
                created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
            ))
        db.commit()
    finally:
        db.close()


@pytest.fixture
def stats_env(monkeypatch):
    for key, value in STATS_ENV.items():
        monkeypatch.setenv(key, value)
    return STATS_ENV


def test_anomalous_max_is_the_cap_that_refuses(client, stats_env):
    """Not max_per_day. Step 7b refuses on the anomalous env var, so the page
    must report that one."""
    _seed([("complete", "reviewed")])

    payload = client.get("/dashboard/investigations/stats").json()

    assert payload["max_per_day"] == 400
    assert payload["anomalous_max"] == 200, (
        "anomalous_max must be STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY; "
        "reporting max_per_day hides the binding ceiling"
    )
    assert payload["anomalous_max"] != payload["max_per_day"]


def test_anomalous_max_zero_means_no_sub_cap(client, monkeypatch):
    """`0` disables step 7b, and the page needs to be able to say so."""
    monkeypatch.setenv("STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY", "0")
    monkeypatch.setenv("STARGATE_INVESTIGATE_MAX_PER_DAY", "400")

    payload = client.get("/dashboard/investigations/stats").json()

    assert payload["anomalous_max"] == 0
    assert payload["max_per_day"] == 400


def test_unreviewed_is_the_review_queue_not_the_dispatch_queue(client, stats_env):
    """`queue_depth` counts queued/dispatched and read 0 while 25 investigations
    waited for review. The page now shows `unreviewed`."""
    _seed([
        ("queued", "unreviewed"),
        ("complete", "unreviewed"),
        ("complete", "reviewed"),
    ])

    payload = client.get("/dashboard/investigations/stats").json()

    assert payload["unreviewed"] == 2
    assert payload["queue_depth"] == 1


def test_every_field_the_page_reads_exists_in_the_payload(client, stats_env):
    """Drift guard: the page's payload type is hand-written, so a rename in the
    handler used to degrade into a `??` fallback instead of a build error."""
    _seed([("complete", "unreviewed")])

    payload = client.get("/dashboard/investigations/stats").json()
    page = Path(__file__).resolve().parents[1] / "frontend/src/pages/Investigations.tsx"
    source = page.read_text()

    referenced = set(re.findall(r"stats(?:\.data|\?)\.(\w+)", source))
    assert referenced, "the page no longer reads the stats payload; update this test"
    missing = sorted(name for name in referenced if name not in payload)

    assert not missing, (
        f"Investigations.tsx reads fields the stats payload does not return: "
        f"{missing}. Payload has: {sorted(payload)}"
    )


def test_total_is_a_count_not_the_page_length(client):
    """The page renders `Showing {visible} of {total}`. When total was the page
    length it said "25 of 25" against 3,218 unreviewed rows."""
    _seed([("complete", "unreviewed", i) for i in range(30)])

    payload = client.get(
        "/dashboard/investigations?limit=5&include_total=true&review_state=unreviewed"
    ).json()

    assert len(payload["investigations"]) == 5
    assert payload["total"] == 30, "total must count the filtered rows, not the page"


def test_review_state_filter_narrows_the_page(client):
    """Server-side filtering is what makes `total` and the visible rows agree."""
    _seed([
        ("complete", "unreviewed", 1),
        ("complete", "unreviewed", 2),
        ("complete", "reviewed", 3),
    ])

    payload = client.get(
        "/dashboard/investigations?include_total=true&review_state=unreviewed"
    ).json()

    assert payload["total"] == 2
    assert {r["review_state"] for r in payload["investigations"]} == {"unreviewed"}


def test_an_empty_queue_still_reports_zero(client):
    """`if not records: return []` leaked past `include_total`, so an empty
    queue returned a bare list and the page fell back to its `?? 0` path."""
    payload = client.get(
        "/dashboard/investigations?include_total=true&review_state=unreviewed"
    ).json()

    assert payload == {"investigations": [], "total": 0}
