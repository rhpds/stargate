"""Tag lifecycle rows: `evaluations.lifecycle_state`.

Decision D1 (2026-12-09, docs/intelligence/classification-roadmap.md) made teardown a
lifecycle outcome rather than a failure: a lab reclaimed by its owner
evaluates `pass` with `lifecycle_state = 'reclaimed'` instead of failing
`namespace_missing`. The tag is what separates "the lab is gone on purpose"
from "the lab is gone and something is wrong" for every consumer that counts
readiness — without it, the reclassification alone would silently raise the
pass rate by up to ~1,251 labs/week.

Nullable with no default, which on PostgreSQL 11+ is metadata-only: the
column is added to the catalog and existing rows read back NULL without a
table rewrite. Measured on production 2026-12-09, `evaluations` holds ~8.0M
rows / 7.1 GB, and this table gains roughly 3 GB/day — an `ADD COLUMN ... NOT
NULL DEFAULT` would rewrite all of it under an ACCESS EXCLUSIVE lock, so it
is not an option, and NULL is also the correct default: NULL means "not a
lifecycle row", which is what every pre-existing row is.

Deliberately not indexed. Reads that care about the tag filter `lab_code` and
a short time window first (`db.repository.reclamation_state_for`), and the
tag is a rare positive: on the production data 24,480 of 35,804 resolutions
in 90 days are reclamations, but as a fraction of 8M evaluations it is a
handful of rows per lab per week. An index would be maintained on every
insert for a lookup that is already bounded by `lab_code`.

init_db() runs `alembic upgrade head` on API startup (db/database.py), so
this lands with the next API deploy rather than needing a manual step. If the
migration fails there, init_db() falls back to create_all() and hides it —
which is why the DDL is plain transactional ALTER TABLE and nothing that can
leave an invalid object behind.

Revision ID: t1c2d3e4f5a6
Revises: s0b1c2d3e4f5
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "t1c2d3e4f5a6"
down_revision = "s0b1c2d3e4f5"
branch_labels = None
depends_on = None

_TABLE = "evaluations"
_COLUMN = "lifecycle_state"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # Lock wait, not build time: the ALTER is metadata-only, but it still
        # needs the ACCESS EXCLUSIVE lock, and the server-wide
        # statement_timeout (30 s, postgresql.auto.conf) would abort the
        # migration if a long-running query held the table. Scoped to this
        # migration's transaction; alembic env.py disposes its engine after.
        op.execute("SET LOCAL statement_timeout = 0")
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.String(length=50), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL statement_timeout = 0")
    op.drop_column(_TABLE, _COLUMN)
