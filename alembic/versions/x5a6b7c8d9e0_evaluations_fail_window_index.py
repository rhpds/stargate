"""Index the failure window behind the overview panel and the concentration view.

Both surfaces answer the same question — "failures in the last N" — and both
used to do it by reading every matching row:

    SELECT coalesce(failure_class, 'unclassified'), count(*)
      FROM evaluations
     WHERE outcome = 'fail' AND evaluated_at >= now() - interval '90 days'
     GROUP BY 1

    SELECT lab_code, count(*) ... same predicate, GROUP BY lab_code

Measured on production 2026-12-16 at 10.0M evaluations / 8.9 GB: 2.9 s at
24 h, 11.7 s at 7 d, 12.1 s at 30 d, 13.8 s at 90 d — and past ~7 d the
planner abandons idx_eval_evaluated_at for a sequential scan, because that
index also matches passes and every candidate needs a heap recheck of
`outcome` (forcing it measured 43.8 s at 90 d, worse than the seq scan).

The dashboard polls this endpoint every 30 s, so the existing 7-day button
was already a 11.7 s query per poll. The 30-day and 90-day buttons added
alongside this migration would have been 12-14 s each.

The failures are a partial slice of the table. A partial covering index on
(evaluated_at) INCLUDE (failure_class, lab_code, cluster_name) restricted to
outcome = 'fail' turns both shapes — and their cluster-scoped variants, which
the dashboard's cluster picker sends — into an index-only scan: this table's
index-only scan runs at ~303k entries/s, so the 90-day window (251k rows)
costs roughly 0.8-1 s instead of 14 s.

Built without CONCURRENTLY, for the reason recorded in s0b1c2d3e4f5 and
v3e4f5a6b7c8: init_db() swallows migration errors and falls back to
create_all(), so a failed CONCURRENTLY build would leave an INVALID index
that every later startup silently ignored rather than repaired. Unlike the
classless-message index, this build sorts ~3.9M entries, so it holds an
ACCESS EXCLUSIVE lock on `evaluations` for its duration and scanner inserts
wait. Run it against a quiet scanner — the release-day sequence, not a
weekday hotfix — and expect a build in the tens of seconds, not the
sub-second one the tail-only index needed.

Revision ID: x5a6b7c8d9e0
Revises: w4f5a6b7c8d9
Create Date: 2026-12-16
"""

from alembic import op
import sqlalchemy as sa

revision = "x5a6b7c8d9e0"
down_revision = "w4f5a6b7c8d9"
branch_labels = None
depends_on = None

_INDEX = "idx_eval_fail_window"
_PREDICATE = "outcome = 'fail'"


def _has_index(bind, table: str, index: str) -> bool:
    if bind.dialect.name == "postgresql":
        # The catalog lookup is cheaper and does not choke on the expression
        # column the way the generic inspector can.
        return bool(bind.execute(
            sa.text("SELECT 1 FROM pg_class WHERE relname = :n AND relkind = 'i'"),
            {"n": index},
        ).scalar())
    from sqlalchemy import inspect
    return any(ix.get("name") == index for ix in inspect(bind).get_indexes(table))


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # The server-wide statement_timeout (30 s, postgresql.auto.conf) is
        # below what this build can take on a cold cache. Scoped to this
        # migration's transaction.
        op.execute("SET LOCAL statement_timeout = 0")
    if _has_index(bind, "evaluations", _INDEX):
        return
    op.create_index(
        _INDEX,
        "evaluations",
        ["evaluated_at"],
        postgresql_where=sa.text(_PREDICATE),
        postgresql_include=["failure_class", "lab_code", "cluster_name"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_index(bind, "evaluations", _INDEX):
        op.drop_index(_INDEX, table_name="evaluations")
