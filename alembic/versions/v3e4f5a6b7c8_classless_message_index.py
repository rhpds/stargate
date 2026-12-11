"""Index the classless-failure lookup behind the approval blast-radius guard.

Approving a proposed classification is a statement about a message: it writes
the class to every classless failure at that stage whose message starts with
the same 100 characters. To show that reach before the click, the proposal
list runs

    SELECT stage_id, substr(coalesce(message, ''), 1, 100), count(*)
      FROM evaluations
     WHERE outcome = 'fail'
       AND (failure_class IS NULL OR failure_class = 'unclassified')
     GROUP BY 1, 2

Measured on production 2026-12-11 at 8.7M rows: 8.4 s, a full scan of every
failure. The approve path runs the same filter narrowed to one key, so even a
single click paid seconds before it could say how wide it was — a guard that
expensive is one reviewers work around.

The classless rows are a small tail (70,416 of 8.7M). A partial index on
(stage_id, message prefix) restricted to them turns both shapes into an
index-only scan.

Built without CONCURRENTLY, for the reason recorded in s0b1c2d3e4f5: the build
is short (it visits the table once to evaluate the predicate, then sorts 70k
entries), and init_db() swallows migration errors and falls back to
create_all(), so a failed CONCURRENTLY build would leave an INVALID index that
every later startup silently ignored rather than repaired.

Revision ID: v3e4f5a6b7c8
Revises: u2d3e4f5a6b7
Create Date: 2026-12-11
"""

from alembic import op
import sqlalchemy as sa

revision = "v3e4f5a6b7c8"
down_revision = "u2d3e4f5a6b7"
branch_labels = None
depends_on = None

_INDEX = "idx_eval_classless_stage_msg"
_PREDICATE = "outcome = 'fail' AND (failure_class IS NULL OR failure_class = 'unclassified')"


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
        # below what the predicate scan can take on a cold cache. Scoped to
        # this migration's transaction.
        op.execute("SET LOCAL statement_timeout = 0")
    if _has_index(bind, "evaluations", _INDEX):
        return
    op.create_index(
        _INDEX,
        "evaluations",
        ["stage_id", sa.text("substr(coalesce(message, ''), 1, 100)")],
        postgresql_where=sa.text(_PREDICATE),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_index(bind, "evaluations", _INDEX):
        op.drop_index(_INDEX, table_name="evaluations")
