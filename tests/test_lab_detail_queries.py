"""Lab detail ledger queries must stay bounded as the table grows.

Live Dec 14 2026: `/dashboard/lab/ocp-virt-roadshow-2026` returned HTTP 500
while `/dashboard/lab/zt-rhel` returned 200. The workload resolves to 74
identity names, 1,652 evaluations, on a 9.4M-row `evaluations` table.

The queries behind the page asked for whole rows with
`WHERE lab_code IN (...) ORDER BY id DESC LIMIT n`. At that size the planner
picks a backward primary-key scan and filters row by row, which cancelled at
the 30 s `statement_timeout`; the cancelled statement aborted the transaction,
so every query after it in the same request failed too and the page 500'd.

Measured on the production database the same day:

    whole-row history, 74 identities         30 s (statement_timeout)
    id-only history, same identities      1.0-9.8 s (backward pkey scan)
    id-only, one identity at a time         1.1 s total (index range scans)
    id -> row hydrate of 50 rows             38 ms

These tests pin the two properties that produced that gap: the ledger queries
project `id` (and small columns) rather than whole rows, and they ask for one
identity at a time instead of handing the planner a many-value `IN` list.
"""

from datetime import datetime, timedelta, timezone

from db import repository
from db.models import EvaluationRecord

SLUG = "ocp-virt-roadshow-2026"
AAP_TITLE = "RHPDS openshift-cnv.ocp-virt-roadshow-2026"
PROD = "openshift-cnv.ocp-virt-roadshow-2026.prod"
INSTANCE_A = "openshift-cnv.ocp-virt-roadshow-2026.prod-22pdk"
INSTANCE_B = "openshift-cnv.ocp-virt-roadshow-2026.prod-467bh"
ALIASES = [SLUG, AAP_TITLE, PROD, INSTANCE_A, INSTANCE_B]


def _add(db, lab_code, outcome="fail", failure_class="teardown_stuck",
         stage="provisioning", cluster="ocpv06", minutes_ago=0):
    record = EvaluationRecord(
        run_id=f"run-{lab_code}-{stage}-{minutes_ago}",
        stage_id=stage,
        outcome=outcome,
        failure_class=failure_class,
        message="m" * 200,
        criteria_results=[{"id": "c", "passed": outcome == "pass"}],
        evaluated_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        lab_code=lab_code,
        cluster_name=cluster,
    )
    db.add(record)
    db.commit()
    return record


class TestNewestIds:
    def test_merges_newest_across_identities(self, db):
        old = _add(db, INSTANCE_A, minutes_ago=90)
        mid = _add(db, SLUG, minutes_ago=60)
        new = _add(db, AAP_TITLE, minutes_ago=10)

        ids = repository._newest_evaluation_ids(
            db, limit=10, lab_code=SLUG, lab_codes=ALIASES)

        assert ids == [new.id, mid.id, old.id]

    def test_applies_the_limit_to_the_merged_set(self, db):
        for i in range(6):
            _add(db, ALIASES[i % len(ALIASES)], minutes_ago=i)

        ids = repository._newest_evaluation_ids(
            db, limit=3, lab_code=SLUG, lab_codes=ALIASES)

        assert len(ids) == 3
        # Newest three by insert order, spanning two identities.
        assert ids == sorted(ids, reverse=True)

    def test_limit_zero_does_not_query(self, db):
        _add(db, SLUG)

        assert repository._newest_evaluation_ids(
            db, limit=0, lab_code=SLUG, lab_codes=ALIASES) == []

    def test_single_identity_is_the_plain_shape(self, db):
        first = _add(db, SLUG, minutes_ago=30)
        second = _add(db, SLUG, minutes_ago=5)

        ids = repository._newest_evaluation_ids(db, limit=5, lab_code=SLUG)

        assert ids == [second.id, first.id]

    def test_outcome_filter_is_pushed_into_each_query(self, db):
        _add(db, SLUG, outcome="fail", minutes_ago=1)
        passing = _add(db, SLUG, outcome="pass", failure_class=None, minutes_ago=9)

        ids = repository._newest_evaluation_ids(
            db, limit=5, lab_code=SLUG, lab_codes=ALIASES, outcome="pass")

        assert ids == [passing.id]

    def test_stage_and_cluster_filters_are_honoured(self, db):
        wanted = _add(db, SLUG, stage="pods", cluster="ocpv07")
        _add(db, SLUG, stage="pods", cluster="ocpv06")
        _add(db, SLUG, stage="provisioning", cluster="ocpv07")

        ids = repository._newest_evaluation_ids(
            db, limit=5, lab_code=SLUG, lab_codes=ALIASES,
            stage_id="pods", cluster_name="ocpv07")

        assert ids == [wanted.id]

    def test_duplicate_identities_are_not_queried_twice(self, db):
        only = _add(db, SLUG)

        ids = repository._newest_evaluation_ids(
            db, limit=5, lab_code=SLUG, lab_codes=[SLUG, SLUG, SLUG])

        assert ids == [only.id]

    def test_projects_only_the_id_column(self, db):
        """The whole-row form is what timed out; keep the projection narrow.

        Records the statements the helper actually issues rather than a
        hand-written replica of them.
        """
        from sqlalchemy import event

        _add(db, SLUG)
        _add(db, INSTANCE_A)
        statements = []
        engine = db.get_bind()

        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            repository._newest_evaluation_ids(
                db, limit=5, lab_code=SLUG, lab_codes=ALIASES)
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

        assert statements, "the helper issued no query"
        for statement in statements:
            assert "evaluations.id" in statement
            assert "evaluations.message" not in statement
            assert "evaluations.criteria_results" not in statement

    def test_issues_one_query_per_identity_not_one_in_list(self, db):
        """An IN list of every identity is what made the plan unbounded."""
        from sqlalchemy import event

        _add(db, SLUG)
        _add(db, INSTANCE_A)
        statements = []
        engine = db.get_bind()

        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            repository._newest_evaluation_ids(
                db, limit=5, lab_code=SLUG, lab_codes=ALIASES)
        finally:
            event.remove(engine, "before_cursor_execute", _capture)

        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        assert len(selects) == len(ALIASES)
        for statement in selects:
            assert " IN (" not in statement.upper()


class TestHistory:
    def test_returns_newest_first_when_merging_identities(self, db):
        _add(db, INSTANCE_A, minutes_ago=120)
        newest = _add(db, AAP_TITLE, minutes_ago=3)

        history = repository.get_evaluation_history(
            db, lab_code=SLUG, limit=50, lab_codes=ALIASES)

        assert history[0]["run_id"] == newest.run_id
        assert [h["evaluated_at"] for h in history] == sorted(
            (h["evaluated_at"] for h in history), reverse=True)

    def test_hydrates_every_field_the_page_renders(self, db):
        _add(db, INSTANCE_B, failure_class="teardown_stuck")

        (row,) = repository.get_evaluation_history(
            db, lab_code=SLUG, limit=50, lab_codes=ALIASES)

        assert row["failure_class"] == "teardown_stuck"
        assert row["stage_id"] == "provisioning"
        assert row["outcome"] == "fail"
        assert row["cluster_name"] == "ocpv06"
        assert row["message"]
        assert row["evaluated_at"]

    def test_empty_alias_list_falls_back_to_the_slug(self, db):
        _add(db, SLUG)

        history = repository.get_evaluation_history(db, lab_code=SLUG, limit=5)

        assert len(history) == 1


class TestFailureFrequency:
    def test_counts_only_the_newest_window(self, db):
        for i in range(4):
            _add(db, ALIASES[i % len(ALIASES)], failure_class="new_class")

        counts = repository.get_failure_class_frequency(
            db, lab_code=SLUG, lab_codes=ALIASES, limit=2)

        assert counts == {"new_class": 2}

    def test_unclassified_failures_are_bucketed(self, db):
        _add(db, SLUG, failure_class=None)

        counts = repository.get_failure_class_frequency(
            db, lab_code=SLUG, lab_codes=ALIASES)

        assert counts == {"unclassified": 1}

    def test_passing_rows_are_never_counted_as_failures(self, db):
        _add(db, SLUG, outcome="pass", failure_class="stale_class")

        counts = repository.get_failure_class_frequency(
            db, lab_code=SLUG, lab_codes=ALIASES)

        assert counts == {}


class TestLastPassingRun:
    def test_picks_the_newest_pass_across_identities(self, db):
        _add(db, INSTANCE_A, outcome="pass", failure_class=None, minutes_ago=60)
        newest = _add(db, INSTANCE_B, outcome="pass", failure_class=None,
                      minutes_ago=2)
        _add(db, SLUG, outcome="fail", minutes_ago=1)

        last_pass = repository.get_last_passing_run(
            db, lab_code=SLUG, lab_codes=ALIASES)

        assert last_pass["run_id"] == newest.run_id

    def test_no_pass_yet_returns_none(self, db):
        _add(db, SLUG, outcome="fail")

        assert repository.get_last_passing_run(
            db, lab_code=SLUG, lab_codes=ALIASES) is None


class TestCount:
    def test_sums_across_identities(self, db):
        _add(db, SLUG)
        _add(db, INSTANCE_A)
        _add(db, INSTANCE_B)

        assert repository.count_evaluations(
            db, lab_code=SLUG, lab_codes=ALIASES) == 3

    def test_duplicate_identities_do_not_double_count(self, db):
        _add(db, SLUG)

        assert repository.count_evaluations(
            db, lab_code=SLUG, lab_codes=[SLUG, SLUG]) == 1

    def test_cluster_filter_applies(self, db):
        _add(db, SLUG, cluster="ocpv06")
        _add(db, SLUG, cluster="ocpv07")

        assert repository.count_evaluations(
            db, lab_code=SLUG, lab_codes=ALIASES, cluster_name="ocpv07") == 1
