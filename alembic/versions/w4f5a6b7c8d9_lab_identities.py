"""lab_code → the identities that exist, maintained incrementally.

The lab detail page resolves a slug (`ocp-field-asset-aws`) to every name its
evaluations are stored under (`RHPDS agd-v2.ocp-field-asset-aws`,
`agd-v2.ocp-field-asset-aws.prod-wxjcg-1`) by substring. It used to ask
`evaluations` directly:

    SELECT DISTINCT lab_code FROM evaluations WHERE lab_code ILIKE '%slug%'

which cannot use an index and scans all 9.4M rows — measured 2026-12-14 at
12-22 s per request, on every request, and it dominated the page even after the
ledger queries themselves were fixed.

This table is the same set, kept up to date by `db.summary_refresh`
(refresh_lab_identities, once per refresh cycle), so the lookup is a scan of
tens of thousands of rows instead of millions.

Ephemeral per-instance codes are deliberately not stored: `sandbox-*` and
`guid:*` are excluded at write time, matching the exclusion the detail page
already applies at read time. They are not workload identities, they are
instance lifecycles, and there is no bound on how many appear — measured
2026-12-14, the newest 4,000 ledger rows introduced 924 distinct codes of
which only 27 were non-ephemeral. Storing them would grow the table by roughly
1,900 codes per 100,000 evaluations and undo the point of it.

The revision is safe to apply twice: it takes a DDL lock, looks at whether the
table already exists instead of assuming it does not, and backfills with
ON CONFLICT DO NOTHING. That matters because two API replicas call init_db()
concurrently on every rollout — see the lock comment in upgrade() for the
failure mode it removes.

Revision ID: w4f5a6b7c8d9
Revises: v3e4f5a6b7c8
Create Date: 2026-12-14
"""

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "w4f5a6b7c8d9"
down_revision = "v3e4f5a6b7c8"
branch_labels = None
depends_on = None

# Kept in step with db/summary_refresh._EPHEMERAL_LAB_PREFIXES.
EPHEMERAL_PREFIXES = ("sandbox-", "guid:")

# Same STGS advisory namespace as db/summary_refresh.py: keys 1-3 are the
# summary tables, 4 the gap detector, 5 this table's refresh, 6 this revision.
_DDL_LOCK = (0x53544753, 6)

BACKFILL = sa.text("""
    INSERT INTO lab_identities (lab_code, first_seen_at, last_seen_at, updated_at)
    SELECT lab_code, min(evaluated_at), max(evaluated_at), :now
      FROM evaluations
     WHERE lab_code IS NOT NULL
       AND lab_code NOT LIKE 'sandbox-%'
       AND lab_code NOT LIKE 'guid:%'
     GROUP BY lab_code
    ON CONFLICT (lab_code) DO NOTHING
""")


def upgrade() -> None:
    bind = op.get_bind()

    if bind.dialect.name == "postgresql":
        # Two API replicas run init_db() at the same time on a rollout, and
        # each runs `alembic upgrade head` independently. Without this lock
        # both would CREATE TABLE; one commits, the other fails, and the loser
        # is stuck — its alembic_version never advances, init_db() then creates
        # the table *empty* through create_all(), and every later start retries
        # a CREATE TABLE that can now only fail. That leaves the page on the
        # slow ledger scan forever, and blocks every later migration behind it.
        # Wait for whoever holds the lock, then look at what actually exists.
        bind.execute(
            sa.text("SELECT pg_advisory_xact_lock(:ns, :key)"),
            {"ns": _DDL_LOCK[0], "key": _DDL_LOCK[1]},
        )

        # The backfill is one pass over 9.4M rows and a hash aggregate of
        # 36,454 groups. Measured 2026-12-14 against production: 15.4 s,
        # producing a 2.2 MB table. That fits under the server-wide 30 s
        # statement_timeout today, but with less margin than the ledger grows
        # by in a week, and that margin is what made the index builds in
        # k1f2a3b4c5d6 cancel halfway. Lift it for this transaction only, and
        # keep the whole revision atomic: if the backfill fails, the CREATE
        # TABLE rolls back with it and init_db()'s create_all() fallback leaves
        # an *empty* table, which the detail page still detects and falls back
        # from. A half-filled table would be the silent-dangerous case, and this
        # shape cannot produce one.
        bind.execute(sa.text("SET LOCAL statement_timeout = 0"))

    if not sa.inspect(bind).has_table("lab_identities"):
        op.create_table(
            "lab_identities",
            sa.Column("lab_code", sa.String(255), primary_key=True),
            sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )

    bind.execute(BACKFILL, {"now": datetime.now(timezone.utc)})


def downgrade() -> None:
    op.drop_table("lab_identities")
