"""Guards the read-only role's table allowlist.

``scripts/postgres/readonly_role.sql`` grants SELECT table by table on purpose:
the failure mode of a blocklist is that the next migration quietly publishes
whatever it writes. That only holds if every new model table has to be decided
on, which is what these tests enforce.
"""

import re
from pathlib import Path

from db.models import Base

SQL_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "postgres" / "readonly_role.sql"
)

# Tables that must never be readable through the review role. Each has a reason
# in the SQL; this is the regression guard on the sensitive ones.
MUST_BE_EXCLUDED = {
    "audit_log",
    "evidence",
    "lab_remediation_config",
    "mcp_calls",
    "notification_deliveries",
    "pending_actions",
    "rotation_credentials",
    "rotation_snapshots",
    "rotation_tickets",
}


def _block(insert_target: str) -> str:
    text = SQL_PATH.read_text()
    start = text.index(f"INSERT INTO {insert_target}")
    end = text.index(";", start)
    return text[start:end]


def _granted() -> set[str]:
    return set(re.findall(r"\('([a-z0-9_]+)'\)", _block("_ro_grant")))


def _excluded() -> set[str]:
    return set(re.findall(r"\('([a-z0-9_]+)',\s*'", _block("_ro_exclude")))


def test_the_lists_parse():
    # A parse failure would make the coverage test below vacuously pass.
    assert len(_granted()) > 20
    assert len(_excluded()) > 5


def test_every_model_table_is_decided_on():
    model_tables = set(Base.metadata.tables)
    undecided = model_tables - _granted() - _excluded()

    assert not undecided, (
        "these tables are in db/models.py but in neither the readonly grant nor "
        f"the exclusion list: {sorted(undecided)}. Add each one to "
        "scripts/postgres/readonly_role.sql with a reason."
    )


def test_no_table_is_both_granted_and_excluded():
    assert not (_granted() & _excluded())


def test_sensitive_tables_are_not_granted():
    granted = _granted()
    leaked = MUST_BE_EXCLUDED & granted

    assert not leaked, f"read-only role must not read: {sorted(leaked)}"


def test_every_exclusion_has_a_reason():
    text = _block("_ro_exclude")
    rows = re.findall(r"\('([a-z0-9_]+)',\s*'([^']*)'\)", text)

    empty = [name for name, reason in rows if not reason.strip()]
    assert not empty, f"exclusions with no reason: {empty}"
