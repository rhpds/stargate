"""Observe namespace→lab-code pairs: `lab_placements`.

C1 (PR #247) reclassifies a reclaimed lab from `fail namespace_missing` to
`pass` with `lifecycle_state='reclaimed'`, but it consults
`resolution_records.lab_code` — and that column holds the lab code from the
AAP destroy job (`LB2144`) while evaluations hold the namespace
(`sandbox-8mpgx-ocp4-cluster`). Measured 2026-12-09: 4,785 absences in seven
days, 0 explained, because no stored table carried both identifiers.

The AnarchySubject carries both while the lab is alive — the namespace in
`job_vars.sandbox_openshift_namespace` and the code in the subject name
(`rh1-2027.lb1284-intro-ao-cnv.event-274sv-1`). This table persists that
observation so it survives the subject's deletion at teardown.

Small and self-limiting: one row per live placement (451 subjects carried a
namespace on the Babylon control plane when measured), so create + indexes are
cheap. `namespace` is the primary key because a placement's namespace is
unique; reusing a namespace for a different lab rewrites `lab_code` and resets
`first_seen_at` in `db.repository.upsert_lab_placements`.

Revision ID: u2d3e4f5a6b7
Revises: t1c2d3e4f5a6
Create Date: 2026-12-09
"""

import sqlalchemy as sa
from alembic import op

revision = "u2d3e4f5a6b7"
down_revision = "t1c2d3e4f5a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "lab_placements",
        sa.Column("namespace", sa.String(length=255), primary_key=True),
        sa.Column("lab_code", sa.String(length=100), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_lab_placements_lab_code", "lab_placements", ["lab_code"])
    op.create_index("ix_lab_placements_last_seen_at", "lab_placements", ["last_seen_at"])


def downgrade() -> None:
    op.drop_index("ix_lab_placements_last_seen_at", table_name="lab_placements")
    op.drop_index("ix_lab_placements_lab_code", table_name="lab_placements")
    op.drop_table("lab_placements")
