"""The lab detail identity lookup must not scan the evaluations ledger.

`/dashboard/lab/ocp-virt-roadshow-2026` resolves its slug to 74 identity names
before it can query anything. That resolution was

    SELECT DISTINCT lab_code FROM evaluations WHERE lab_code ILIKE '%slug%'

which matches on a substring, so no index applies and it reads all 9.4M rows.
Measured 2026-12-14: 12-22 s per request, on every request, and it stayed the
dominant cost of the page after the ledger queries themselves were bounded.

`lab_identities` holds the same set, maintained incrementally from the tail of
the ledger, so the lookup scans tens of thousands of rows. These tests pin the
three properties that make that safe:

- the dictionary answers the page, and the ledger is not consulted;
- it excludes the ephemeral `sandbox-*` / `guid:*` codes at write time, because
  they are instance lifecycles with no upper bound on how many appear;
- it accumulates — a refresh merges into what is there and never deletes an
  identity that the re-read window happens not to mention.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from api.routers.dashboard import views
from db import repository
from db import summary_refresh
from db.models import EvaluationRecord, LabIdentity

SLUG = "ocp-field-asset-aws"
AAP_TITLE = "RHPDS agd-v2.ocp-field-asset-aws"
INSTANCE = "agd-v2.ocp-field-asset-aws.prod-wxjcg-1"


def _eval(db, lab_code, minutes_ago=0, stage="pods"):
    record = EvaluationRecord(
        run_id=f"run-{lab_code}-{stage}",
        stage_id=stage,
        outcome="fail",
        failure_class="showroom_not_ready",
        message="",
        criteria_results=[],
        evaluated_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        lab_code=lab_code,
        cluster_name="ocpv06",
    )
    db.add(record)
    db.commit()
    return record


def _identity(db, lab_code, first_minutes=60, last_minutes=5):
    db.add(LabIdentity(
        lab_code=lab_code,
        first_seen_at=datetime.now(timezone.utc) - timedelta(minutes=first_minutes),
        last_seen_at=datetime.now(timezone.utc) - timedelta(minutes=last_minutes),
        updated_at=datetime.now(timezone.utc),
    ))
    db.commit()


def _statements(db, fn):
    """Run ``fn`` and return the SQL statements it emitted."""
    from sqlalchemy import event

    captured = []
    engine = db.get_bind()

    def _capture(conn, cursor, statement, parameters, context, executemany):
        captured.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    return result, captured


# ---------------------------------------------------------------------------
# Reader — the page asks the dictionary, not the ledger
# ---------------------------------------------------------------------------

class TestReaderUsesTheDictionary:
    def test_resolves_the_workloads_identities(self, db):
        for code in (SLUG, AAP_TITLE, INSTANCE):
            _identity(db, code)

        codes = views._evaluation_lab_codes(db, SLUG)

        assert codes[0] == SLUG
        assert set(codes) == {SLUG, AAP_TITLE, INSTANCE}

    def test_the_ledger_is_not_scanned_when_the_dictionary_is_populated(self, db):
        _identity(db, SLUG)
        _eval(db, SLUG)

        _, statements = _statements(
            db, lambda: views._evaluation_lab_codes(db, SLUG))

        assert any("lab_identities" in s for s in statements)
        assert not any("evaluations" in s for s in statements)

    def test_a_populated_dictionary_with_no_match_returns_the_slug(self, db):
        _identity(db, "some-other-workload")

        assert views._evaluation_lab_codes(db, SLUG) == [SLUG]

    def test_ephemeral_codes_are_never_merged_in(self, db):
        # Defensive: the writer excludes these, but a row written before that
        # policy existed must not become a page identity either.
        for code in (SLUG, f"sandbox-abc123-{SLUG}", f"guid:0000-{SLUG}"):
            _identity(db, code)

        assert views._evaluation_lab_codes(db, SLUG) == [SLUG]

    def test_a_related_but_different_workload_is_not_merged(self, db):
        _identity(db, SLUG)
        _identity(db, "published.ocp-field-asset")

        assert views._evaluation_lab_codes(db, SLUG) == [SLUG]

    def test_an_empty_dictionary_falls_back_to_the_ledger(self, db):
        _eval(db, AAP_TITLE)
        assert db.query(LabIdentity).count() == 0

        codes = views._evaluation_lab_codes(db, SLUG)

        assert AAP_TITLE in codes

    def test_the_fallback_is_announced(self, db, caplog):
        _eval(db, AAP_TITLE)

        with caplog.at_level("WARNING"):
            views._evaluation_lab_codes(db, SLUG)

        assert any("lab_identities is empty" in r.getMessage() for r in caplog.records)

    def test_a_database_error_still_returns_the_slug(self, db):
        with patch.object(views, "_identity_dictionary", side_effect=RuntimeError("boom")):
            assert views._evaluation_lab_codes(db, SLUG) == [SLUG]

    def test_an_empty_slug_is_returned_untouched(self, db):
        assert views._evaluation_lab_codes(db, "") == [""]


# ---------------------------------------------------------------------------
# Writer — accumulate, exclude ephemerals, never delete
# ---------------------------------------------------------------------------

class TestRefresh:
    def test_records_the_identities_in_the_tail(self, db):
        _eval(db, AAP_TITLE, minutes_ago=30)
        _eval(db, INSTANCE, minutes_ago=10)

        assert summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc)) == 2

        assert {i.lab_code for i in db.query(LabIdentity).all()} == {AAP_TITLE, INSTANCE}

    def test_ephemeral_codes_are_skipped(self, db):
        for code in ("sandbox-abc123-lab", "guid:9f2c-lab", SLUG):
            _eval(db, code)

        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))

        assert [i.lab_code for i in db.query(LabIdentity).all()] == [SLUG]

    def test_a_second_refresh_does_not_duplicate(self, db):
        _eval(db, SLUG)

        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))
        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))

        assert db.query(LabIdentity).count() == 1

    def test_first_seen_moves_back_and_never_forward(self, db):
        """The window is re-read every cycle; that must not lose the true first
        sighting of an identity."""
        older = _eval(db, SLUG, minutes_ago=120)
        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))
        first = db.query(LabIdentity).one().first_seen_at

        _eval(db, SLUG, minutes_ago=0)
        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))
        refreshed = db.query(LabIdentity).one()

        assert refreshed.first_seen_at == first
        assert refreshed.first_seen_at <= older.evaluated_at

    def test_last_seen_moves_forward(self, db):
        _eval(db, SLUG, minutes_ago=120)
        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))
        before = db.query(LabIdentity).one().last_seen_at

        newest = _eval(db, SLUG, minutes_ago=0)
        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))

        assert db.query(LabIdentity).one().last_seen_at >= before
        assert db.query(LabIdentity).one().last_seen_at == newest.evaluated_at

    def test_identities_outside_the_window_are_kept(self, db):
        """Accumulating table: a quiet workload must not vanish because the
        tail does not mention it."""
        _identity(db, SLUG, first_minutes=600, last_minutes=300)
        _eval(db, AAP_TITLE)

        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))

        assert {i.lab_code for i in db.query(LabIdentity).all()} == {SLUG, AAP_TITLE}

    def test_only_the_tail_window_is_read(self, db):
        first = _eval(db, "ancient-workload")
        _eval(db, SLUG)
        # Park the head far enough ahead that the first row falls outside the
        # re-read window.
        parked = EvaluationRecord(
            run_id="run-parked", stage_id="pods", outcome="pass",
            failure_class=None, message="", criteria_results=[],
            evaluated_at=datetime.now(timezone.utc),
            lab_code=SLUG, cluster_name="ocpv06",
        )
        parked.id = first.id + summary_refresh._IDENTITY_RESCAN_IDS + 10
        db.add(parked)
        db.commit()

        summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc))

        codes = {i.lab_code for i in db.query(LabIdentity).all()}
        assert SLUG in codes
        assert "ancient-workload" not in codes

    def test_an_empty_ledger_is_a_no_op(self, db):
        assert summary_refresh.refresh_lab_identities(db, datetime.now(timezone.utc)) == 0
        assert db.query(LabIdentity).count() == 0

    def test_the_repository_wrapper_delegates(self, db):
        _eval(db, SLUG)

        repository.refresh_lab_identity_index(db)

        assert db.query(LabIdentity).count() == 1


# ---------------------------------------------------------------------------
# The two copies of the ephemeral-prefix policy must not drift
# ---------------------------------------------------------------------------

def _load_migration():
    """Load the revision file by path.

    ``alembic/versions/`` is a directory Alembic walks, not a package — there is
    no ``alembic/__init__.py`` and every revision would have to be imported by
    its module name. Loading it as a file is both honest about where the
    constant lives and independent of Alembic's own loader.
    """
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parent.parent
        / "alembic" / "versions" / "w4f5a6b7c8d9_lab_identities.py"
    )
    spec = importlib.util.spec_from_file_location("lab_identities_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestPolicyAgreement:
    def test_writer_and_migration_exclude_the_same_prefixes(self):
        EPHEMERAL_PREFIXES = _load_migration().EPHEMERAL_PREFIXES

        assert EPHEMERAL_PREFIXES == summary_refresh._EPHEMERAL_LAB_PREFIXES
        assert EPHEMERAL_PREFIXES == views._EPHEMERAL_LAB_PREFIXES


# ---------------------------------------------------------------------------
# The migration itself: populates the table, and survives being applied twice
# ---------------------------------------------------------------------------

class TestMigration:
    """Two API replicas run init_db() at the same time on a rollout, so the
    revision has to be safe to apply against a database where the table may
    already exist. Exercised on SQLite, which is the same code path minus the
    advisory lock (PostgreSQL-only, see the migration)."""

    def _engine(self):
        from sqlalchemy import create_engine, text

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE evaluations ("
                " id INTEGER PRIMARY KEY, lab_code VARCHAR(255), "
                " evaluated_at TIMESTAMP)"
            ))
            conn.execute(text(
                "INSERT INTO evaluations (lab_code, evaluated_at) VALUES"
                f" ('{SLUG}', '2026-12-01 00:00:00'),"
                f" ('{AAP_TITLE}', '2026-12-02 00:00:00'),"
                " ('sandbox-abc123-lab', '2026-12-03 00:00:00'),"
                " ('guid:9f2c-lab', '2026-12-03 00:00:00'),"
                " (NULL, '2026-12-03 00:00:00')"
            ))
        return engine

    def _upgrade(self, engine):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        module = _load_migration()
        with engine.begin() as conn:
            module.op = Operations(MigrationContext.configure(conn))
            module.upgrade()

    def _codes(self, engine):
        from sqlalchemy import text

        with engine.connect() as conn:
            return [row[0] for row in conn.execute(
                text("SELECT lab_code FROM lab_identities ORDER BY 1"))]

    def test_the_backfill_excludes_nulls_and_ephemerals(self):
        engine = self._engine()

        self._upgrade(engine)

        assert self._codes(engine) == sorted([SLUG, AAP_TITLE])

    def test_applying_it_twice_neither_fails_nor_duplicates(self):
        engine = self._engine()

        self._upgrade(engine)
        self._upgrade(engine)

        assert self._codes(engine) == sorted([SLUG, AAP_TITLE])

    def test_it_backfills_a_table_create_all_already_made(self):
        """The loser of the rollout race serves on an empty table built by
        create_all(). The retry must fill it rather than fail on CREATE TABLE."""
        engine = self._engine()
        self._upgrade(engine)
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM lab_identities"))

        self._upgrade(engine)

        assert self._codes(engine) == sorted([SLUG, AAP_TITLE])
