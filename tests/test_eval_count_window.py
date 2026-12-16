"""The lab header's evaluation count is a window, and it says which one.

The card used to be an all-time count. That is exact, but on the production
ledger (9.4M rows, 30 s ``statement_timeout``) it is unbounded work per page
view: measured 2026-12-14 at 15.8 s for ``agd-v2`` (whose 471 identities make
the count a 471-entry ``IN`` list) and 2.56 s for ``zt-rhel`` (272). The
trailing 24 h is 10 ms and 8 ms over the same identities, and 24 h is the window
every other dashboard figure already uses (``db/summary_refresh._window``).
15.8 s against a 30 s timeout is one identity away from the statement timeout
that produced the Lab Detail 500 in the first place.

So the count is windowed and the response carries the window, which is what the
UI labels the card with. Two failures this file pins:

* The count must not be padded with ``len(history)``. It used to be
  ``max(eval_count, len(history))``, because the history query caps at 50 and a
  count could otherwise look smaller than the list beside it. That trade is
  only safe while *both* are all-time; with a window it turns "nothing ran in
  the last day" into "50 ran in the last day", from rows that are days old.
* The demo-scoped fallback finds its history by run, not by lab code, so it
  needs its own window — otherwise the same padding returns through the other
  branch.
"""

from datetime import datetime, timedelta, timezone

from db import repository
from db.models import EvaluationRecord, RunRecord

SLUG = "zt-rhel"
ALIAS = "zt-rhelbu.zt-command-line-assistant-problem-solving.prod"


def _add(db, lab_code=SLUG, *, age_hours=1.0, outcome="pass", run_id=None):
    """One evaluation, ``age_hours`` old."""
    record = EvaluationRecord(
        run_id=run_id or f"run-{lab_code}-{age_hours}-{outcome}",
        stage_id=f"stage-{lab_code}-{age_hours}-{outcome}",
        outcome=outcome,
        failure_class=None,
        message="",
        criteria_results=[],
        evaluated_at=datetime.now(timezone.utc) - timedelta(hours=age_hours),
        lab_code=lab_code,
        cluster_name="ocpv02",
    )
    db.add(record)
    db.commit()
    return record


def _since(hours=24):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


class TestCountEvaluationsWindow:
    def test_since_excludes_evaluations_older_than_the_window(self, db):
        _add(db, age_hours=25)
        _add(db, age_hours=1, outcome="fail")

        assert repository.count_evaluations(db, lab_code=SLUG) == 2
        assert repository.count_evaluations(db, lab_code=SLUG, since=_since()) == 1

    def test_since_applies_to_every_identity_in_the_list(self, db):
        _add(db, ALIAS, age_hours=30)
        _add(db, ALIAS, age_hours=2)
        _add(db, SLUG, age_hours=3)

        assert repository.count_evaluations(
            db, lab_code=SLUG, lab_codes=[SLUG, ALIAS]) == 3
        assert repository.count_evaluations(
            db, lab_code=SLUG, lab_codes=[SLUG, ALIAS], since=_since()) == 2

    def test_no_since_still_counts_all_time(self, db):
        """Callers that need the exact all-time number are not broken by this."""
        _add(db, age_hours=25)
        _add(db, age_hours=1)

        assert repository.count_evaluations(db, lab_code=SLUG) == 2


class TestLabDetailHeader:
    def test_response_names_the_window_it_counted(self, client, db):
        _add(db, age_hours=1)

        data = client.get(f"/dashboard/lab/{SLUG}").json()

        assert data["stargate"]["evaluation_window_hours"] == 24
        assert data["stargate"]["evaluation_since"]
        assert data["stargate"]["evaluation_count"] == 1

    def test_count_is_not_padded_with_all_time_history(self, client, db):
        """The list beside the card is all-time; the card must still read 0."""
        _add(db, age_hours=72, outcome="fail")
        _add(db, age_hours=96, outcome="fail")

        data = client.get(f"/dashboard/lab/{SLUG}").json()

        assert len(data["stargate"]["history"]) == 2
        assert data["stargate"]["evaluation_count"] == 0

    def test_demo_fallback_counts_over_the_same_window(self, client, db, monkeypatch):
        """No lab_codes match, so history comes from the demo's runs instead."""
        demo_id = "demo-7"
        db.add(RunRecord(
            run_id="run-from-demo",
            demo_id=demo_id,
            namespace="sandbox-abc12-zt-rhelbu",
            requested_by="test",
            status="completed",
            rubric_version="v0.1.0",
            started_at=datetime.now(timezone.utc) - timedelta(days=3),
        ))
        db.commit()
        _add(db, run_id="run-from-demo", age_hours=72)
        _add(db, run_id="run-from-demo", age_hours=4)

        from api.routers.dashboard import views

        monkeypatch.setattr(views, "_get_lab_namespaces", lambda code: [f"demo:{demo_id}"])

        data = client.get(f"/dashboard/lab/{SLUG}").json()

        assert len(data["stargate"]["history"]) == 2
        assert data["stargate"]["evaluation_count"] == 1
